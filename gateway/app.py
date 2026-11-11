"""LLM gateway: holds the real API key, records every model call as a
teaching event, and streams those events to the inspector.

Sandboxes are started with
    ANTHROPIC_BASE_URL=http://gateway:8080/s/<session_id>
    ANTHROPIC_API_KEY=dummy
so the unmodified lesson code talks to us; we inject the real key, pin the
model, forward upstream, and append a JSONL event per call.

Two surfaces on one port:
  /s/{sid}/v1/...         proxy, reachable from sandboxes
  /events/{sid}, /admin/  require EVENTS_TOKEN (sandboxes never get it)
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import time
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

UPSTREAM_BASE_URL = os.environ.get(
    "UPSTREAM_BASE_URL", "https://api.anthropic.com"
).rstrip("/")
UPSTREAM_API_KEY = os.environ.get("UPSTREAM_API_KEY", "")
MODEL_OVERRIDE = os.environ.get("MODEL_OVERRIDE", "").strip()
EVENTS_TOKEN = os.environ.get("EVENTS_TOKEN", "")
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
# dev: accept any session id; prod: only ids registered via /admin/sessions
ALLOW_ANY_SESSION = os.environ.get("ALLOW_ANY_SESSION", "0") == "1"
UPSTREAM_TIMEOUT = float(os.environ.get("UPSTREAM_TIMEOUT", "300"))
# Daily token caps (input+output, reset at 00:00 UTC+8). 0 = no cap. They bound
# what a leaked/guessed account can spend; the per-user cap needs the api to
# register sessions with {"user": ...}.
DAILY_TOKENS_PER_USER = int(os.environ.get("DAILY_TOKENS_PER_USER", "2000000"))
DAILY_TOKENS_TOTAL = int(os.environ.get("DAILY_TOKENS_TOTAL", "6000000"))
# Caps are checked before each call, so one call can overshoot by at most its
# own size; clamp max_tokens to keep that bounded. 0 = don't clamp.
MAX_OUTPUT_TOKENS = int(os.environ.get("MAX_OUTPUT_TOKENS", "16384"))
# The only non-/messages endpoint sandboxes may reach with the platform key.
PASSTHROUGH_ALLOW = {("POST", "messages/count_tokens")}

SID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
# Hop-by-hop / auth headers we never forward from the sandbox.
DROP_HEADERS = {
    "host", "content-length", "connection", "x-api-key", "authorization",
    "accept-encoding", "transfer-encoding",
}

app = FastAPI(title="lcc-gateway", docs_url=None, redoc_url=None)
_client: httpx.AsyncClient | None = None
_registered: set[str] = set()
_owner: dict[str, str] = {}          # sid -> username (for the per-user cap)
_tokens: dict[str, str] = {}         # sid -> per-session key the sandbox must present
# Tokens reserved by calls in flight. A call is admitted only if used + reserved +
# its own worst case fits under the caps; check and reserve run without an await
# in between, so concurrent calls can't all slip under the same remaining budget.
# Entries: id -> (deadline, user, tokens); released by id (idempotent) or
# dropped once past the deadline (e.g. a stream the client never read).
_inflight: dict[int, tuple[float, str | None, int]] = {}
_next_res = 0
_usage: dict[str, Any] = {"day": "", "total": 0, "users": {}}
_subscribers: dict[str, set[asyncio.Queue]] = {}
_seq: dict[str, int] = {}
_lock = asyncio.Lock()


# ---------------------------------------------------------------- helpers
def _registry_file() -> Path:
    return DATA_DIR / "registered.json"


def _write_json(path: Path, obj: Any) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False))
    tmp.replace(path)


def _save_registry() -> None:
    _write_json(_registry_file(), {"sessions": sorted(_registered), "owners": _owner,
                                   "tokens": _tokens})


# ---------------------------------------------------------------- daily caps
def _today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + 8 * 3600))


def _usage_today() -> dict[str, Any]:
    if _usage["day"] != _today():
        _usage.update(day=_today(), total=0, users={})
    return _usage


def _reserve(sid: str, n: int) -> tuple[int | None, str | None]:
    """Admit a call that may use up to n tokens: (reservation id, None), or
    (None, reason) when it doesn't fit under the caps."""
    global _next_res
    now = time.time()
    for k in [k for k, (deadline, _, _) in _inflight.items() if deadline < now]:
        del _inflight[k]
    u, user = _usage_today(), _owner.get(sid)
    held_total = sum(t for _, _, t in _inflight.values())
    held_user = sum(t for _, who, t in _inflight.values() if who == user)
    if DAILY_TOKENS_PER_USER and user and \
            u["users"].get(user, 0) + held_user + n > DAILY_TOKENS_PER_USER:
        return None, f"今天的用量已达上限（每人每天 {DAILY_TOKENS_PER_USER:,} tokens），明天再来"
    if DAILY_TOKENS_TOTAL and u["total"] + held_total + n > DAILY_TOKENS_TOTAL:
        return None, f"平台今天的总用量已达上限（{DAILY_TOKENS_TOTAL:,} tokens），明天再来"
    _next_res += 1
    _inflight[_next_res] = (now + UPSTREAM_TIMEOUT + 120, user, n)
    return _next_res, None


def _release(res: int | None) -> None:
    if res is not None:
        _inflight.pop(res, None)


def _estimate(body: dict[str, Any]) -> int:
    """Worst case for one call: max output + a conservative input estimate
    (~2 bytes per token; real tokenizers average 3-4 bytes per token)."""
    raw = len(json.dumps(body, ensure_ascii=False).encode())
    return int(body.get("max_tokens") or 0) + raw // 2


def _add_usage(sid: str, usage: Any) -> None:
    if not isinstance(usage, dict):
        return
    n = sum(v for k, v in usage.items() if k.endswith("_tokens") and isinstance(v, int))
    if not n:
        return
    u = _usage_today()
    u["total"] += n
    user = _owner.get(sid)
    if user:
        u["users"][user] = u["users"].get(user, 0) + n
    _write_json(DATA_DIR / "usage.json", u)


def _stream_usage(line: bytes, usage: dict[str, Any]) -> None:
    """Fold one SSE line's usage numbers into `usage` (later values win:
    message_delta reports cumulative totals)."""
    line = line.strip()
    if not line.startswith(b"data:"):
        return
    try:
        ev = json.loads(line[5:])
    except ValueError:
        return
    if not isinstance(ev, dict):
        return
    u = (ev.get("message") or {}).get("usage") if ev.get("type") == "message_start" \
        else ev.get("usage")
    if isinstance(u, dict):
        usage.update({k: v for k, v in u.items() if isinstance(v, int)})


def _cap_response(msg: str) -> JSONResponse:
    # Anthropic error shape, so the lesson code shows a readable error.
    return JSONResponse({"type": "error", "error": {"type": "rate_limit_error",
                         "message": f"gateway: {msg}"}}, status_code=429)


def _session_file(sid: str) -> Path:
    return DATA_DIR / "sessions" / f"{sid}.jsonl"


def _check_sid(sid: str, request: Request) -> None:
    """The sid in the URL selects the session; the per-session key (sent by the
    SDK as x-api-key / Bearer) proves the caller is that session's sandbox."""
    if not SID_RE.match(sid):
        raise HTTPException(400, "bad session id")
    if ALLOW_ANY_SESSION:
        return
    expected = _tokens.get(sid)
    given = request.headers.get("x-api-key") or \
        request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    if sid not in _registered or not expected or \
            not hmac.compare_digest(given.encode(), expected.encode()):
        raise HTTPException(403, "unknown session")


def _check_token(request: Request) -> None:
    if not EVENTS_TOKEN:
        raise HTTPException(503, "EVENTS_TOKEN not configured")
    auth = request.headers.get("authorization", "")
    token = auth.removeprefix("Bearer ").strip() or request.query_params.get("token", "")
    if token != EVENTS_TOKEN:
        raise HTTPException(401, "bad token")


def _last_seq(sid: str) -> int:
    if sid not in _seq:
        n = 0
        f = _session_file(sid)
        if f.exists():
            with f.open() as fh:
                n = sum(1 for _ in fh)
        _seq[sid] = n
    return _seq[sid]


async def _emit(sid: str, event: dict[str, Any]) -> dict[str, Any]:
    async with _lock:
        event["seq"] = _last_seq(sid) + 1
        _seq[sid] = event["seq"]
        f = _session_file(sid)
        f.parent.mkdir(parents=True, exist_ok=True)
        with f.open("a") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
    for q in list(_subscribers.get(sid, ())):
        q.put_nowait(event)
    return event


def _upstream_headers(request: Request) -> dict[str, str]:
    headers = {k: v for k, v in request.headers.items() if k.lower() not in DROP_HEADERS}
    headers["x-api-key"] = UPSTREAM_API_KEY
    # Some Anthropic-compatible providers authenticate with Bearer instead.
    headers["authorization"] = f"Bearer {UPSTREAM_API_KEY}"
    headers.setdefault("anthropic-version", "2023-06-01")
    return headers


# ---------------------------------------------------------------- lifecycle
@app.on_event("startup")
async def _startup() -> None:
    global _client
    _client = httpx.AsyncClient(timeout=httpx.Timeout(UPSTREAM_TIMEOUT, connect=15))
    (DATA_DIR / "sessions").mkdir(parents=True, exist_ok=True)
    if _registry_file().exists():
        reg = json.loads(_registry_file().read_text())
        if isinstance(reg, list):            # old format: just the sid list
            reg = {"sessions": reg, "owners": {}}
        _registered.update(reg.get("sessions", []))
        _owner.update(reg.get("owners", {}))
        _tokens.update(reg.get("tokens", {}))
    usage_file = DATA_DIR / "usage.json"
    if usage_file.exists():
        _usage.update(json.loads(usage_file.read_text()))


@app.on_event("shutdown")
async def _shutdown() -> None:
    if _client:
        await _client.aclose()


@app.get("/healthz")
async def healthz() -> dict:
    return {"ok": True, "upstream": UPSTREAM_BASE_URL, "model": MODEL_OVERRIDE or None,
            "key_configured": bool(UPSTREAM_API_KEY), "usage_today": _usage_today()["total"]}


# ---------------------------------------------------------------- proxy
@app.post("/s/{sid}/v1/messages")
async def proxy_messages(sid: str, request: Request):
    _check_sid(sid, request)
    try:
        body = await request.json()
    except json.JSONDecodeError:
        raise HTTPException(400, "body must be JSON")
    if not isinstance(body, dict):
        raise HTTPException(400, "body must be a JSON object")
    if MAX_OUTPUT_TOKENS:
        mt = body.get("max_tokens")
        body["max_tokens"] = min(mt, MAX_OUTPUT_TOKENS) if isinstance(mt, int) and mt > 0 \
            else MAX_OUTPUT_TOKENS

    reserved, capped = _reserve(sid, _estimate(body))
    if capped:
        await _emit(sid, {"type": "llm_call", "ts": time.time(), "sid": sid, "status": 429,
                          "requested_model": body.get("model"),
                          "model": MODEL_OVERRIDE or body.get("model"),
                          "error": {"message": capped}, "latency_ms": 0,
                          "request": {"system": body.get("system"), "tools": body.get("tools"),
                                      "messages": body.get("messages"),
                                      "max_tokens": body.get("max_tokens")}})
        return _cap_response(capped)

    try:
        return await _forward_messages(sid, request, body, reserved)
    except BaseException:
        _release(reserved)
        raise


async def _forward_messages(sid: str, request: Request, body: dict[str, Any],
                            reserved: int | None):
    """Forward one admitted call. Owns the reservation once it returns a
    response: streams release it when the stream ends."""
    requested_model = body.get("model")
    if MODEL_OVERRIDE:
        body["model"] = MODEL_OVERRIDE

    url = f"{UPSTREAM_BASE_URL}/v1/messages"
    headers = _upstream_headers(request)
    started = time.time()
    base_event = {
        "type": "llm_call",
        "ts": started,
        "sid": sid,
        "requested_model": requested_model,
        "model": body.get("model"),
        "request": {
            "system": body.get("system"),
            "tools": body.get("tools"),
            "messages": body.get("messages"),
            "max_tokens": body.get("max_tokens"),
        },
    }

    if body.get("stream"):
        # Lesson code is non-streaming, but streams must still count toward the
        # caps: read usage from the SSE events (message_start carries input
        # tokens, message_delta the running output total) as they pass through.
        req = _client.build_request("POST", url, headers=headers, json=body)
        try:
            upstream = await _client.send(req, stream=True)
        except httpx.HTTPError as exc:
            _release(reserved)
            return JSONResponse({"type": "error", "error": {"type": "api_error",
                                 "message": f"gateway: upstream unreachable: {exc!r}"}},
                                status_code=502)

        async def relay():
            usage: dict[str, Any] = {}
            buf = b""
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
                    buf += chunk
                    *lines, buf = buf.split(b"\n")
                    for line in lines:
                        _stream_usage(line, usage)
            finally:
                await upstream.aclose()
                _stream_usage(buf, usage)
                _release(reserved)
                _add_usage(sid, usage)
                await _emit(sid, {**base_event, "status": upstream.status_code,
                                  "streamed": True, "usage": usage or None,
                                  "latency_ms": int((time.time() - started) * 1000)})

        return StreamingResponse(relay(), status_code=upstream.status_code,
                                 media_type=upstream.headers.get("content-type"))

    try:
        upstream = await _client.post(url, headers=headers, json=body)
    except httpx.HTTPError as exc:
        _release(reserved)
        await _emit(sid, {**base_event, "status": 502, "error": repr(exc),
                          "latency_ms": int((time.time() - started) * 1000)})
        return JSONResponse({"type": "error", "error": {"type": "api_error",
                             "message": f"gateway: upstream unreachable: {exc!r}"}},
                            status_code=502)

    latency = int((time.time() - started) * 1000)
    try:
        payload = upstream.json()
    except json.JSONDecodeError:
        payload = {"raw": upstream.text[:4000]}
    await _emit(sid, {
        **base_event,
        "status": upstream.status_code,
        "latency_ms": latency,
        "response": payload if upstream.status_code < 400 else None,
        "error": payload if upstream.status_code >= 400 else None,
        "usage": payload.get("usage") if isinstance(payload, dict) else None,
    })
    _release(reserved)
    if isinstance(payload, dict):
        _add_usage(sid, payload.get("usage"))
    return Response(content=upstream.content, status_code=upstream.status_code,
                    media_type=upstream.headers.get("content-type", "application/json"))


@app.api_route("/s/{sid}/v1/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy_other(sid: str, path: str, request: Request):
    """Pass-through for the few other endpoints lesson code may need. Anything
    else (files, batches, admin APIs...) is refused so the platform key can't
    be used beyond what the course requires."""
    _check_sid(sid, request)
    if (request.method, path.strip("/")) not in PASSTHROUGH_ALLOW:
        return JSONResponse({"type": "error", "error": {"type": "not_found_error",
                             "message": f"gateway: /v1/{path} is not available here"}},
                            status_code=404)
    res, capped = _reserve(sid, 0)     # count_tokens is free; just honor the caps
    _release(res)
    if capped:
        return _cap_response(capped)
    url = f"{UPSTREAM_BASE_URL}/v1/{path}"
    upstream = await _client.request(request.method, url, headers=_upstream_headers(request),
                                     content=await request.body(),
                                     params=request.query_params)
    return Response(content=upstream.content, status_code=upstream.status_code,
                    media_type=upstream.headers.get("content-type"))


# ---------------------------------------------------------------- events
@app.post("/admin/sessions/{sid}")
async def register_session(sid: str, request: Request):
    _check_token(request)
    if not SID_RE.match(sid):
        raise HTTPException(400, "bad session id")
    _registered.add(sid)
    try:
        reg = await request.json()
    except json.JSONDecodeError:
        reg = {}
    reg = reg if isinstance(reg, dict) else {}
    user, token = reg.get("user"), reg.get("token")
    if isinstance(user, str) and user:
        _owner[sid] = user
    if isinstance(token, str) and len(token) >= 16:
        _tokens[sid] = token
    _save_registry()
    return {"registered": sid}


@app.delete("/admin/sessions/{sid}")
async def unregister_session(sid: str, request: Request):
    _check_token(request)
    _registered.discard(sid)
    _owner.pop(sid, None)
    _tokens.pop(sid, None)
    _save_registry()
    return {"unregistered": sid}


@app.delete("/admin/sessions/{sid}/events")
async def delete_session_events(sid: str, request: Request):
    """Retention: the api deletes a closed session's event log."""
    _check_token(request)
    if not SID_RE.match(sid):
        raise HTTPException(400, "bad session id")
    if sid in _registered:
        raise HTTPException(409, "session still registered")
    async with _lock:
        _session_file(sid).unlink(missing_ok=True)
        _seq.pop(sid, None)
    return {"deleted": sid}


@app.post("/events/{sid}")
async def post_event(sid: str, request: Request):
    """Lets the api service add non-LLM events (session start/stop, fs changes)."""
    _check_token(request)
    event = await request.json()
    event.setdefault("ts", time.time())
    event["sid"] = sid
    return await _emit(sid, event)


@app.get("/events/{sid}")
async def stream_events(sid: str, request: Request, after: int = 0):
    """Server-Sent Events: replay history after `after`, then follow live."""
    _check_token(request)
    if not SID_RE.match(sid):
        raise HTTPException(400, "bad session id")
    q: asyncio.Queue = asyncio.Queue()
    _subscribers.setdefault(sid, set()).add(q)

    async def gen():
        try:
            last = after
            f = _session_file(sid)
            if f.exists():
                with f.open() as fh:
                    for line in fh:
                        ev = json.loads(line)
                        if ev["seq"] > last:
                            last = ev["seq"]
                            yield f"id: {ev['seq']}\ndata: {line.strip()}\n\n"
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if ev["seq"] > last:
                    last = ev["seq"]
                    yield f"id: {ev['seq']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
        finally:
            _subscribers.get(sid, set()).discard(q)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
