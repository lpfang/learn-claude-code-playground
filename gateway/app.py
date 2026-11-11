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
# Hard wall-clock limit for one model call; the call is aborted after this.
REQUEST_DEADLINE = float(os.environ.get("REQUEST_DEADLINE", "300"))
# Largest request body accepted (bounds a single call's input budget).
SUBSCRIBER_QUEUE = 200          # events buffered per live inspector connection
MAX_REQUEST_BYTES = int(os.environ.get("MAX_REQUEST_BYTES", str(1024 * 1024)))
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
    (None, reason) when it doesn't fit under the caps. The billing user is
    pinned here, so a session closed mid-call still bills the right person."""
    global _next_res
    now = time.time()
    for k in [k for k, (deadline, _, _) in _inflight.items() if deadline < now]:
        del _inflight[k]                     # leak guard only; see REQUEST_DEADLINE
    u, user = _usage_today(), _owner.get(sid)
    held_total = sum(t for _, _, t in _inflight.values())
    held_user = sum(t for _, who, t in _inflight.values() if who == user)
    if DAILY_TOKENS_PER_USER and user and \
            u["users"].get(user, 0) + held_user + n > DAILY_TOKENS_PER_USER:
        return None, f"今天的用量已达上限（每人每天 {DAILY_TOKENS_PER_USER:,} tokens），明天再来"
    if DAILY_TOKENS_TOTAL and u["total"] + held_total + n > DAILY_TOKENS_TOTAL:
        return None, f"平台今天的总用量已达上限（{DAILY_TOKENS_TOTAL:,} tokens），明天再来"
    _next_res += 1
    # Every admitted call finishes (or is aborted) within REQUEST_DEADLINE, and
    # its handler settles the reservation in a finally; the expiry is only a
    # backstop and is set well past that, so it can't free a live call's budget.
    _inflight[_next_res] = (now + REQUEST_DEADLINE + 600, user, n)
    return _next_res, None


def _settle(res: int | None, tokens: int) -> None:
    """Replace a reservation with what was actually used (idempotent)."""
    if res is None:
        return
    entry = _inflight.pop(res, None)
    if entry is None or tokens <= 0:
        return
    _, user, _ = entry
    u = _usage_today()
    u["total"] += tokens
    if user:
        u["users"][user] = u["users"].get(user, 0) + tokens
    _write_json(DATA_DIR / "usage.json", u)


def _usage_tokens(usage: Any) -> int:
    if not isinstance(usage, dict):
        return 0
    return sum(v for k, v in usage.items() if k.endswith("_tokens") and isinstance(v, int))


def _budget(raw_len: int, body: dict[str, Any]) -> int:
    """Upper bound for one text-only call: byte-level tokenizers emit at most one
    token per input byte (real text averages 3-4 bytes per token), plus a little
    chat-template overhead per message, plus the clamped max_tokens."""
    msgs = body.get("messages")
    overhead = 64 + 16 * (len(msgs) if isinstance(msgs, list) else 0)
    return raw_len + overhead + int(body.get("max_tokens") or 0)


MEDIA_TYPES = {"image", "document", "image_url", "input_audio", "file", "video"}


def _has_media(obj: Any, depth: int = 0) -> bool:
    """Any non-text content block (anywhere, including inside tool results)?
    Their billing isn't proportional to bytes, so they'd break the bound."""
    if depth > 20:
        return True
    if isinstance(obj, dict):
        t = obj.get("type")
        if t is not None and not isinstance(t, str):
            return True                      # malformed block type: refuse, don't crash
        if t in MEDIA_TYPES:
            return True
        return any(_has_media(v, depth + 1) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_media(v, depth + 1) for v in obj)
    return False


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
        try:
            q.put_nowait(event)
        except asyncio.QueueFull:
            # Slow reader: stop feeding it. Its stream ends after draining what's
            # queued, and the browser reconnects with Last-Event-ID and replays
            # the rest from the log file, so nothing is lost and memory is bounded.
            _subscribers.get(sid, set()).discard(q)
            q.dropped = True  # type: ignore[attr-defined]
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
class _TooLarge(Exception):
    pass


async def _read_body(request: Request) -> bytes:
    """Read the body in chunks and stop as soon as it passes MAX_REQUEST_BYTES,
    so an oversized request never sits in memory in full."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_REQUEST_BYTES:
        raise _TooLarge
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > MAX_REQUEST_BYTES:
            raise _TooLarge
    return bytes(buf)


def _valid_usage(usage: Any) -> bool:
    """A usage object we can bill from: integer input and output counts."""
    return isinstance(usage, dict) and all(
        isinstance(usage.get(k), int) and usage[k] >= 0 for k in ("input_tokens", "output_tokens"))


def _err(status: int, etype: str, msg: str) -> JSONResponse:
    return JSONResponse({"type": "error", "error": {"type": etype, "message": f"gateway: {msg}"}},
                        status_code=status)


@app.post("/s/{sid}/v1/messages")
async def proxy_messages(sid: str, request: Request):
    """Budget rules that make the daily caps hard limits:
    - text only, non-streaming (the course needs nothing else), body size capped;
    - each call reserves an upper bound of its cost before it is sent;
    - the call is aborted after REQUEST_DEADLINE; if it fails after being sent
      (timeout, disconnect, unreadable reply) the whole reservation is charged,
      since the provider may have billed it."""
    _check_sid(sid, request)
    try:
        raw = await _read_body(request)
    except _TooLarge:
        return _err(413, "request_too_large", f"request body over {MAX_REQUEST_BYTES} bytes")
    try:
        body = json.loads(raw)
    except ValueError:
        return _err(400, "invalid_request_error", "body must be JSON")
    if not isinstance(body, dict):
        return _err(400, "invalid_request_error", "body must be a JSON object")
    if body.get("stream"):
        return _err(400, "invalid_request_error", "streaming is not supported on this platform")
    if _has_media(body.get("messages")) or _has_media(body.get("system")):
        return _err(400, "invalid_request_error", "only text content is supported on this platform")
    if MAX_OUTPUT_TOKENS:
        mt = body.get("max_tokens")
        body["max_tokens"] = min(mt, MAX_OUTPUT_TOKENS) if isinstance(mt, int) and mt > 0 \
            else MAX_OUTPUT_TOKENS
    requested_model = body.get("model")
    if MODEL_OVERRIDE:
        body["model"] = MODEL_OVERRIDE

    out = json.dumps(body, ensure_ascii=False).encode()
    budget = _budget(len(out), body)
    base_event = {
        "type": "llm_call", "ts": time.time(), "sid": sid,
        "requested_model": requested_model, "model": body.get("model"),
        "request": {"system": body.get("system"), "tools": body.get("tools"),
                    "messages": body.get("messages"), "max_tokens": body.get("max_tokens")},
    }
    res, capped = _reserve(sid, budget)
    if capped:
        await _emit(sid, {**base_event, "status": 429, "error": {"message": capped},
                          "latency_ms": 0})
        return _cap_response(capped)

    charged = budget                  # if anything goes wrong after sending, assume the worst
    started = time.time()
    try:
        headers = _upstream_headers(request)
        headers["content-type"] = "application/json"
        try:
            async with asyncio.timeout(REQUEST_DEADLINE):
                upstream = await _client.post(f"{UPSTREAM_BASE_URL}/v1/messages",
                                              headers=headers, content=out)
        except httpx.ConnectError as exc:     # never reached the provider: nothing billed
            charged = 0
            await _emit(sid, {**base_event, "status": 502, "error": repr(exc),
                              "latency_ms": int((time.time() - started) * 1000)})
            return _err(502, "api_error", f"upstream unreachable: {exc!r}")
        except (httpx.HTTPError, TimeoutError) as exc:
            await _emit(sid, {**base_event, "status": 504, "error": repr(exc),
                              "charged": budget,
                              "latency_ms": int((time.time() - started) * 1000)})
            return _err(504, "api_error", f"upstream call failed or timed out: {exc!r}")

        latency = int((time.time() - started) * 1000)
        try:
            payload = upstream.json()
        except ValueError:
            payload = {"raw": upstream.text[:4000]}
        usage = payload.get("usage") if isinstance(payload, dict) else None
        if upstream.status_code < 400 and _valid_usage(usage):
            charged = _usage_tokens(usage)
            if charged > budget:
                print(f"budget: {sid} used {charged} > reserved {budget}", flush=True)
        elif upstream.status_code >= 400 and upstream.status_code != 500:
            # provider rejected the call: bill what it reports (usually nothing)
            charged = _usage_tokens(usage) if _valid_usage(usage) else 0
        else:
            # a reply without usable usage data (or a 500): we can't know what
            # was billed, so the full reservation stays charged
            print(f"budget: {sid} status {upstream.status_code} without usable usage; "
                  f"charged {budget}", flush=True)
        await _emit(sid, {**base_event, "status": upstream.status_code, "latency_ms": latency,
                          "response": payload if upstream.status_code < 400 else None,
                          "error": payload if upstream.status_code >= 400 else None,
                          "usage": usage})
        return Response(content=upstream.content, status_code=upstream.status_code,
                        media_type=upstream.headers.get("content-type", "application/json"))
    finally:
        _settle(res, charged)


@app.api_route("/s/{sid}/v1/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy_other(sid: str, path: str, request: Request):
    """Pass-through for the few other endpoints lesson code may need. Anything
    else (files, batches, admin APIs...) is refused so the platform key can't
    be used beyond what the course requires."""
    _check_sid(sid, request)
    if (request.method, path.strip("/")) not in PASSTHROUGH_ALLOW:
        return _err(404, "not_found_error", f"/v1/{path} is not available here")
    try:
        raw = await _read_body(request)
    except _TooLarge:
        return _err(413, "request_too_large", f"request body over {MAX_REQUEST_BYTES} bytes")
    res, capped = _reserve(sid, 0)     # count_tokens is free; just honor the caps
    _settle(res, 0)
    if capped:
        return _cap_response(capped)
    try:
        async with asyncio.timeout(REQUEST_DEADLINE):
            upstream = await _client.request(request.method, f"{UPSTREAM_BASE_URL}/v1/{path}",
                                             headers=_upstream_headers(request), content=raw,
                                             params=request.query_params)
    except (httpx.HTTPError, TimeoutError) as exc:
        return _err(502, "api_error", f"upstream call failed: {exc!r}")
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
    q: asyncio.Queue = asyncio.Queue(maxsize=SUBSCRIBER_QUEUE)
    q.dropped = False  # type: ignore[attr-defined]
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
                if q.dropped and q.empty():
                    return                      # client reconnects and replays from file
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
