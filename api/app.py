"""lcc api: login, chapter content, run sessions (one sandbox container each),
terminal bridge (WebSocket <-> container TTY), event stream proxy, workspace
file browser, and the built web UI.

The api never holds the LLM key; it only talks to the gateway with
EVENTS_TOKEN (to register sessions and read their events).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import stat
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import docker
import httpx
import yaml
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import (Depends, FastAPI, HTTPException, Request, Response,
                     WebSocket, WebSocketDisconnect)
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel

# ------------------------------------------------------------------ config
GATEWAY_URL = os.environ.get("GATEWAY_URL", "http://gateway:8080").rstrip("/")
EVENTS_TOKEN = os.environ["EVENTS_TOKEN"]
SANDBOX_IMAGE = os.environ.get("SANDBOX_IMAGE", "lcc-sandbox")
SANDBOX_NETWORK = os.environ.get("SANDBOX_NETWORK", "lcc_sandbox-net")
COURSE_DIR = Path(os.environ.get("COURSE_DIR", "/srv/course"))          # inside api
HOST_COURSE_DIR = os.environ["HOST_COURSE_DIR"]                         # on docker host
WORKSPACES_DIR = Path(os.environ.get("WORKSPACES_DIR", "/srv/workspaces"))
HOST_WORKSPACES_DIR = os.environ["HOST_WORKSPACES_DIR"]
CHAPTERS_META = Path(os.environ.get("CHAPTERS_META", "/app/chapters.yaml"))
DB_PATH = Path(os.environ.get("DB_PATH", "/data/api.db"))
WEB_DIST = Path(os.environ.get("WEB_DIST", "/app/site"))
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "0") == "1"
MAX_RUNS_PER_USER = int(os.environ.get("MAX_RUNS_PER_USER", "2"))
MAX_RUNS_TOTAL = int(os.environ.get("MAX_RUNS_TOTAL", "6"))
IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT", "1800"))
REAP_INTERVAL = int(os.environ.get("REAP_INTERVAL", "60"))
# Closed sessions: delete workspace, event log and run record after this many
# days (0 = keep forever).
RETAIN_DAYS = float(os.environ.get("RETAIN_DAYS", "7"))
# Per-session workspace limits, enforced by polling (the hard host-level cap is a
# fixed-size filesystem under WORKSPACES_DIR, see deploy/DEPLOY.md).
WORKSPACE_MAX_MB = int(os.environ.get("WORKSPACE_MAX_MB", "200"))
WORKSPACE_MAX_FILES = int(os.environ.get("WORKSPACE_MAX_FILES", "20000"))
QUOTA_INTERVAL = float(os.environ.get("QUOTA_INTERVAL", "5"))
SANDBOX_MEM = os.environ.get("SANDBOX_MEM", "1g")
SANDBOX_CPUS = float(os.environ.get("SANDBOX_CPUS", "1"))
SANDBOX_PIDS = int(os.environ.get("SANDBOX_PIDS", "256"))
SANDBOX_UID = 1000
LOGIN_MAX_FAILS = int(os.environ.get("LOGIN_MAX_FAILS", "5"))     # per IP and per username
LOGIN_LOCK_SECONDS = int(os.environ.get("LOGIN_LOCK_SECONDS", "900"))
COOKIE = "lcc_session"
LOGIN_TTL = 30 * 86400
CHAPTER_RE = re.compile(r"^s\d{2}$")
SID_RE = re.compile(r"^r[0-9a-f]{16}$")

app = FastAPI(title="lcc-api", docs_url=None, redoc_url=None)
ph = PasswordHasher()
_docker: docker.DockerClient | None = None
_http: httpx.AsyncClient | None = None
_ws_count: dict[str, int] = {}
_stop_reason: dict[str, str] = {}     # sid -> why we killed it (shown in the terminal)
# Long-lived connections (terminals, event streams) per login, so logging out can
# cut them immediately; they also re-check the login every LOGIN_RECHECK seconds
# to catch expiry, password changes and deleted accounts.
_login_conns: dict[str, set[asyncio.Event]] = {}
LOGIN_RECHECK = 30
TTY_QUEUE = 64                        # chunks (<=64KB each) buffered per terminal
_tty_socks: dict[str, set[socket.socket]] = {}   # sid -> live Docker attach sockets


def _hard_close(sock: socket.socket) -> None:
    """socket.close() is deferred while docker-py's makefile() wrappers still
    reference the fd, which would leave Docker writing into a connection nobody
    reads (and block container removal). shutdown() acts on the fd itself."""
    for fn in (lambda: sock.shutdown(socket.SHUT_RDWR), sock.close):
        try:
            fn()
        except OSError:
            pass


def _detach_all(sid: str) -> None:
    """Cut every terminal's attach stream for a session (before removing or
    replacing its container), so a stalled browser can't hold Docker up."""
    for sock in list(_tty_socks.get(sid, ())):
        _hard_close(sock)


def _watch_login(token: str | None) -> tuple[asyncio.Event, str]:
    ev, key = asyncio.Event(), _hash_token(token or "")
    _login_conns.setdefault(key, set()).add(ev)
    return ev, key


def _unwatch_login(ev: asyncio.Event, key: str) -> None:
    conns = _login_conns.get(key)
    if conns is not None:
        conns.discard(ev)
        if not conns:
            _login_conns.pop(key, None)


async def _until_logged_out(token: str | None, ev: asyncio.Event) -> None:
    """Returns once the login behind a connection is revoked or expired."""
    while True:
        try:
            await asyncio.wait_for(ev.wait(), LOGIN_RECHECK)
            return
        except asyncio.TimeoutError:
            if not _user_from_cookie(token):
                return
# One lifecycle operation per session at a time (launch, close, quota stop), so a
# close can't land in the middle of a restart and be overwritten by it.
_sid_locks: dict[str, asyncio.Lock] = {}
STARTING_TIMEOUT = 300                 # a 'starting' run older than this is stuck


def _lock_for(sid: str) -> asyncio.Lock:
    return _sid_locks.setdefault(sid, asyncio.Lock())


# ------------------------------------------------------------------ db
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with closing(db()) as c, c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL,
            pw_hash TEXT NOT NULL, created REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS logins(
            token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS runs(
            sid TEXT PRIMARY KEY, user_id INTEGER NOT NULL, chapter TEXT NOT NULL,
            container_id TEXT, status TEXT NOT NULL,
            created REAL NOT NULL, last_active REAL NOT NULL);
        """)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ------------------------------------------------------------------ auth
class User(BaseModel):
    id: int
    username: str


def _user_from_cookie(token: str | None) -> User | None:
    if not token:
        return None
    with closing(db()) as c:
        row = c.execute(
            "SELECT u.id, u.username FROM logins l JOIN users u ON u.id=l.user_id "
            "WHERE l.token_hash=? AND l.expires>?", (_hash_token(token), time.time())).fetchone()
    return User(id=row["id"], username=row["username"]) if row else None


def current_user(request: Request) -> User:
    user = _user_from_cookie(request.cookies.get(COOKIE))
    if not user:
        raise HTTPException(401, "login required")
    return user


class LoginBody(BaseModel):
    username: str
    password: str


# Failed-login throttle, in memory (one api process). Keys are "ip:<addr>" and
# "user:<name>"; each holds timestamps of recent failures. Check-and-record has no
# await in between, so a burst of parallel requests can't slip past the limit.
_login_fails: dict[str, list[float]] = {}
_DUMMY_HASH = ph.hash(secrets.token_urlsafe(16))


def _locked_for(keys: list[str], now: float) -> int:
    """Seconds until every key is below the limit again (0 = allowed)."""
    wait = 0
    for k in keys:
        recent = [t for t in _login_fails.get(k, []) if now - t < LOGIN_LOCK_SECONDS]
        _login_fails[k] = recent
        if len(recent) >= LOGIN_MAX_FAILS:
            wait = max(wait, int(recent[-LOGIN_MAX_FAILS] + LOGIN_LOCK_SECONDS - now) + 1)
    return wait


@app.post("/api/login")
async def login(body: LoginBody, request: Request, response: Response):
    now = time.time()
    ip = request.client.host if request.client else "?"
    keys = [f"ip:{ip}", f"user:{body.username.strip().lower()}"]
    wait = _locked_for(keys, now)
    if wait:
        raise HTTPException(429, f"尝试次数过多，请 {max(1, (wait + 59) // 60)} 分钟后再试")
    for k in keys:                      # count this attempt now; undone on success
        _login_fails.setdefault(k, []).append(now)

    with closing(db()) as c:
        row = c.execute("SELECT id, pw_hash FROM users WHERE username=?",
                        (body.username,)).fetchone()
    ok = False
    try:
        # verify against a dummy hash for unknown users so timing doesn't reveal names
        ok = await asyncio.to_thread(ph.verify, row["pw_hash"] if row else _DUMMY_HASH,
                                     body.password) and row is not None
    except VerifyMismatchError:
        ok = False
    if not ok:
        await asyncio.sleep(0.8)
        raise HTTPException(401, "用户名或密码错误")
    for k in keys:
        _login_fails.pop(k, None)
    token = secrets.token_urlsafe(32)
    with closing(db()) as c, c:
        c.execute("INSERT INTO logins VALUES(?,?,?)",
                  (_hash_token(token), row["id"], time.time() + LOGIN_TTL))
    response.set_cookie(COOKIE, token, max_age=LOGIN_TTL, httponly=True,
                        samesite="lax", secure=COOKIE_SECURE)
    return {"username": body.username}


@app.post("/api/logout")
async def logout(request: Request, response: Response):
    token = request.cookies.get(COOKIE)
    if token:
        with closing(db()) as c, c:
            c.execute("DELETE FROM logins WHERE token_hash=?", (_hash_token(token),))
        for ev in _login_conns.pop(_hash_token(token), set()):
            ev.set()                         # close this login's terminals and streams
    response.delete_cookie(COOKIE)
    return {"ok": True}


@app.get("/api/me")
async def me(user: User = Depends(current_user)):
    return user


# ------------------------------------------------------------------ chapters
def _chapter_meta() -> dict[str, Any]:
    if CHAPTERS_META.exists():
        return yaml.safe_load(CHAPTERS_META.read_text()) or {}
    return {}


def _chapter_dir(chapter: str) -> Path:
    if not CHAPTER_RE.match(chapter):
        raise HTTPException(404, "no such chapter")
    for d in COURSE_DIR.glob(f"{chapter}_*"):
        if (d / "code.py").exists():
            return d
    raise HTTPException(404, "no such chapter")


def _readme(d: Path, lang: str) -> Path:
    p = d / ("README.md" if lang == "en" else f"README.{lang}.md")
    return p if p.exists() else d / "README.md"


@app.get("/api/chapters")
async def chapters(user: User = Depends(current_user)):
    meta = _chapter_meta()
    out = []
    for d in sorted(COURSE_DIR.glob("s[0-9][0-9]_*")):
        if not (d / "code.py").exists():
            continue
        cid = d.name[:3]
        title = d.name[4:].replace("_", " ").title()
        rd = _readme(d, "zh")
        for line in rd.read_text(errors="replace").splitlines():
            if line.startswith("# "):
                title = line[2:].strip()
                break
        m = meta.get(cid, {}) or {}
        out.append({"id": cid, "dir": d.name, "title": title,
                    "verified": bool(m.get("verified")),
                    "prompts": m.get("prompts", []),
                    "observe": m.get("observe", [])})
    return out


@app.get("/api/chapters/{chapter}/readme")
async def chapter_readme(chapter: str, lang: str = "zh", user: User = Depends(current_user)):
    if lang not in ("zh", "en", "ja"):
        lang = "zh"
    return Response(_readme(_chapter_dir(chapter), lang).read_text(errors="replace"),
                    media_type="text/markdown; charset=utf-8")


@app.get("/api/chapters/{chapter}/code")
async def chapter_code(chapter: str, user: User = Depends(current_user)):
    return Response((_chapter_dir(chapter) / "code.py").read_text(errors="replace"),
                    media_type="text/plain; charset=utf-8")


@app.get("/api/chapters/{chapter}/assets/{path:path}")
async def chapter_asset(chapter: str, path: str, user: User = Depends(current_user)):
    root = _chapter_dir(chapter).resolve()
    target = (root / path).resolve()
    if root not in target.parents or not target.is_file() or target.suffix not in (
            ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp"):
        raise HTTPException(404)
    return FileResponse(target, headers={"Cache-Control": "no-cache"})


# ------------------------------------------------------------------ runs
def _run(sid: str, user: User) -> sqlite3.Row:
    if not SID_RE.match(sid):
        raise HTTPException(404)
    with closing(db()) as c:
        row = c.execute("SELECT * FROM runs WHERE sid=? AND user_id=?", (sid, user.id)).fetchone()
    if not row:
        raise HTTPException(404, "no such run")
    return row


def _touch(sid: str) -> None:
    with closing(db()) as c, c:
        c.execute("UPDATE runs SET last_active=? WHERE sid=?", (time.time(), sid))


def _set_status(sid: str, status: str, container_id: str | None = None) -> None:
    with closing(db()) as c, c:
        if container_id is None:
            c.execute("UPDATE runs SET status=? WHERE sid=?", (status, sid))
        else:
            c.execute("UPDATE runs SET status=?, container_id=? WHERE sid=?",
                      (status, container_id, sid))


def _mark_stopped(sid: str, container_id: str | None = None) -> None:
    """running -> stopped, but only if the run still belongs to that container:
    a restart replaces the container, and the old terminal must not clobber it."""
    with closing(db()) as c, c:
        if container_id:
            c.execute("UPDATE runs SET status='stopped' WHERE sid=? AND status='running' "
                      "AND container_id=?", (sid, container_id))
        else:
            c.execute("UPDATE runs SET status='stopped' WHERE sid=? AND status='running'", (sid,))


def _container_name(sid: str) -> str:
    return f"lcc-run-{sid}"


def _remove_container(sid: str) -> None:
    try:
        _docker.containers.get(_container_name(sid)).remove(force=True)
    except docker.errors.NotFound:
        pass


def _start_container(sid: str, chapter: str, token: str) -> str:
    _remove_container(sid)
    c = _docker.containers.run(
        SANDBOX_IMAGE, command=[chapter], name=_container_name(sid), detach=True,
        tty=True, stdin_open=True, network=SANDBOX_NETWORK, working_dir="/workspace",
        environment={
            "ANTHROPIC_BASE_URL": f"{GATEWAY_URL}/s/{sid}",
            # per-session key: the gateway only serves this sid to this sandbox
            "ANTHROPIC_API_KEY": token,
            "MODEL_ID": "sandbox-model",
            "TERM": "xterm-256color",
            "LANG": "C.UTF-8",
        },
        volumes={
            HOST_COURSE_DIR: {"bind": "/course", "mode": "ro"},
            f"{HOST_WORKSPACES_DIR}/{sid}": {"bind": "/workspace", "mode": "rw"},
        },
        read_only=True, tmpfs={"/tmp": "size=64m", "/home/learner": "size=32m"},
        # terminal output goes to the json-file log; keep it from growing forever
        log_config=docker.types.LogConfig(type="json-file",
                                          config={"max-size": "5m", "max-file": "1"}),
        cap_drop=["ALL"], security_opt=["no-new-privileges:true"],
        pids_limit=SANDBOX_PIDS, mem_limit=SANDBOX_MEM, memswap_limit=SANDBOX_MEM,
        nano_cpus=int(SANDBOX_CPUS * 1_000_000_000),
        labels={"lcc.sid": sid, "lcc.chapter": chapter},
    )
    return c.id


async def _gateway(method: str, path: str, **kw) -> httpx.Response:
    r = await _http.request(method, f"{GATEWAY_URL}{path}",
                            headers={"Authorization": f"Bearer {EVENTS_TOKEN}"}, **kw)
    r.raise_for_status()
    return r


class RunBody(BaseModel):
    chapter: str


def _run_public(row: sqlite3.Row) -> dict:
    return {"sid": row["sid"], "chapter": row["chapter"], "status": row["status"],
            "created": row["created"], "last_active": row["last_active"]}


@app.get("/api/runs")
async def list_runs(user: User = Depends(current_user)):
    with closing(db()) as c:
        rows = c.execute("SELECT * FROM runs WHERE user_id=? ORDER BY created DESC LIMIT 50",
                         (user.id,)).fetchall()
    return [_run_public(r) for r in rows]


# Capacity accounting: a run holds a slot while it is 'starting' or 'running'.
# Checking the limits and claiming the slot happen in one synchronous block (no
# await in between, single api process), so parallel requests can't both pass.
ACTIVE = ("starting", "running")


def _claim_slot(user: User, sid: str | None = None, chapter: str | None = None) -> str:
    """Check limits and mark a run 'starting'. New run if sid is None, else restart."""
    with closing(db()) as c, c:
        c.execute("BEGIN IMMEDIATE")
        q = "SELECT COUNT(*) FROM runs WHERE status IN (?,?)"
        mine = c.execute(q + " AND user_id=?", (*ACTIVE, user.id)).fetchone()[0]
        total = c.execute(q, ACTIVE).fetchone()[0]
        if sid is not None:
            row = c.execute("SELECT status FROM runs WHERE sid=?", (sid,)).fetchone()
            if row["status"] == "closed":
                raise HTTPException(409, "会话已关闭")
            if row["status"] == "starting":
                raise HTTPException(409, "会话正在启动，请稍候")
            if row["status"] == "running":      # restarting replaces its own slot
                mine, total = mine - 1, total - 1
        if mine >= MAX_RUNS_PER_USER:
            raise HTTPException(429, f"每人最多同时运行 {MAX_RUNS_PER_USER} 个会话，请先结束一个")
        if total >= MAX_RUNS_TOTAL:
            raise HTTPException(429, "服务器繁忙，请稍后再试")
        now = time.time()
        if sid is None:
            sid = "r" + secrets.token_hex(8)
            c.execute("INSERT INTO runs VALUES(?,?,?,?,?,?,?)",
                      (sid, user.id, chapter, None, "starting", now, now))
        else:
            c.execute("UPDATE runs SET status='starting', last_active=? WHERE sid=?", (now, sid))
    return sid


async def _launch(sid: str, chapter: str, user: User, event: dict, failed_status: str) -> None:
    """Register with the gateway and start the container (the run is already
    'starting'). On failure the slot is released first, then cleanup is
    best-effort, so a Docker error during cleanup can't pin the slot."""
    async with _lock_for(sid):
        with closing(db()) as c:
            st = c.execute("SELECT status FROM runs WHERE sid=?", (sid,)).fetchone()
        if not st or st["status"] != "starting":          # closed while we waited
            raise HTTPException(409, "会话已关闭")
        token = secrets.token_urlsafe(24)
        _detach_all(sid)                      # the old container is about to be replaced
        try:
            await _gateway("POST", f"/admin/sessions/{sid}",
                           json={"user": user.username, "token": token, "chapter": chapter})
            await _gateway("POST", f"/events/{sid}", json=event)
            cid = await asyncio.to_thread(_start_container, sid, chapter, token)
        except Exception as exc:
            print("launch:", sid, repr(exc), flush=True)
            with closing(db()) as c, c:
                c.execute("UPDATE runs SET status=? WHERE sid=? AND status='starting'",
                          (failed_status, sid))
            try:
                await asyncio.to_thread(_remove_container, sid)
            except Exception as exc2:
                print("launch cleanup:", sid, repr(exc2), flush=True)
            raise HTTPException(503, "沙箱启动失败，请稍后再试")
        _stop_reason.pop(sid, None)
        with closing(db()) as c, c:
            c.execute("UPDATE runs SET status='running', container_id=? "
                      "WHERE sid=? AND status='starting'", (cid, sid))


@app.post("/api/runs")
async def create_run(body: RunBody, user: User = Depends(current_user)):
    _chapter_dir(body.chapter)
    sid = _claim_slot(user, chapter=body.chapter)
    ws = WORKSPACES_DIR / sid
    ws.mkdir(parents=True)
    os.chown(ws, SANDBOX_UID, SANDBOX_UID)
    await _launch(sid, body.chapter, user,
                  {"type": "run_start", "chapter": body.chapter, "user": user.username},
                  failed_status="closed")
    return {"sid": sid, "chapter": body.chapter, "status": "running"}


@app.post("/api/runs/{sid}/restart")
async def restart_run(sid: str, user: User = Depends(current_user)):
    row = _run(sid, user)
    total, n, over = await asyncio.to_thread(_workspace_usage, sid)
    if over:
        raise HTTPException(409, _quota_message(total, n))
    _claim_slot(user, sid=sid)
    await _launch(sid, row["chapter"], user, {"type": "run_restart"}, failed_status="stopped")
    return {"sid": sid, "status": "running"}


async def _close(sid: str) -> None:
    """Remove the container, then mark closed. Waits for an in-flight launch of
    the same session; if Docker can't remove the container the run is left as
    it was (and the error raised) so the reaper or the user can retry."""
    async with _lock_for(sid):
        _detach_all(sid)
        await asyncio.to_thread(_remove_container, sid)
        _set_status(sid, "closed")
        _stop_reason.pop(sid, None)
        try:
            await _gateway("DELETE", f"/admin/sessions/{sid}")
            await _gateway("POST", f"/events/{sid}", json={"type": "run_end"})
        except httpx.HTTPError:
            pass


@app.delete("/api/runs/{sid}")
async def delete_run(sid: str, user: User = Depends(current_user)):
    _run(sid, user)
    try:
        await _close(sid)
    except docker.errors.APIError as exc:
        print("close:", sid, repr(exc), flush=True)
        raise HTTPException(503, "关闭失败，请稍后重试")
    return {"sid": sid, "status": "closed"}


# ------------------------------------------------------------------ terminal
def _stop_exec_shell(dcli, container_id: str, token: str) -> None:
    """Stop this shell and its children, identified by an inherited environment tag."""
    script = (
        "import os,signal; from pathlib import Path; "
        f"tag={('LCC_SHELL_TOKEN=' + token).encode()!r}; "
        "pids=[]\n"
        "for p in Path('/proc').iterdir():\n"
        " if not p.name.isdigit(): continue\n"
        " try:\n"
        "  if tag in (p/'environ').read_bytes().split(b'\\0'): pids.append(int(p.name))\n"
        " except (OSError,PermissionError): pass\n"
        "for pid in pids:\n"
        " try: os.kill(pid,signal.SIGHUP)\n"
        " except ProcessLookupError: pass\n"
    )
    try:
        cleanup = dcli.exec_create(container_id, ["python", "-c", script])
        dcli.exec_start(cleanup["Id"])
    except docker.errors.APIError:
        pass  # the container may already have been removed


def _open_exec_shell(dcli, container_id: str):
    token = secrets.token_hex(16)
    execution = dcli.exec_create(
        container_id, ["/bin/bash", "--noprofile", "--norc", "-i"],
        stdin=True, stdout=True, stderr=True, tty=True, workdir="/workspace",
        environment={"TERM": "xterm-256color", "LCC_SHELL_TOKEN": token,
                     "PS1": "shell:\\w\\$ "},
    )
    try:
        sock = dcli.exec_start(execution["Id"], tty=True, socket=True)
    except Exception:
        _stop_exec_shell(dcli, container_id, token)
        raise
    return sock, execution["Id"], token


@app.websocket("/api/runs/{sid}/tty")
async def tty(ws: WebSocket, sid: str, mode: str = "agent"):
    if mode not in {"agent", "shell"}:
        await ws.close(code=4400)
        return
    origin = ws.headers.get("origin", "")
    host = ws.headers.get("host", "")
    if origin and origin.split("://", 1)[-1] != host:
        await ws.close(code=4403)
        return
    token = ws.cookies.get(COOKIE)
    user = _user_from_cookie(token)
    if not user:
        await ws.close(code=4401)
        return
    try:
        row = _run(sid, user)
    except HTTPException:
        await ws.close(code=4404)
        return
    await ws.accept()
    if row["status"] != "running":
        await ws.send_text(json.dumps({"t": "exit", "code": None, "status": row["status"]}))
        await ws.close()
        return

    try:
        container = await asyncio.to_thread(_docker.containers.get, _container_name(sid))
    except docker.errors.NotFound:
        _mark_stopped(sid)
        await ws.send_text(json.dumps({"t": "exit", "code": None, "status": "stopped"}))
        await ws.close()
        return
    if container.status != "running":
        # died while nobody was attached (OOM, killed): attaching would just hang
        _mark_stopped(sid, container.id)
        code = (container.attrs.get("State") or {}).get("ExitCode")
        await ws.send_text(json.dumps({"t": "exit", "code": code, "status": "stopped",
                                       "reason": _stop_reason.get(sid)}))
        await ws.close()
        return

    # Opening/registering a stream is serialized with restart/close so no new
    # attach stream can slip past _detach_all while the container is replaced.
    exec_id = shell_token = None
    dcli = docker.from_env(timeout=10).api
    async with _lock_for(sid):
        try:
            if mode == "shell":
                sock, exec_id, shell_token = await asyncio.to_thread(
                    _open_exec_shell, dcli, container.id)
            else:
                sock = await asyncio.to_thread(
                    dcli.attach_socket, container.id,
                    {"stdin": 1, "stdout": 1, "stderr": 1, "stream": 1, "logs": 1})
        except docker.errors.APIError:
            dcli.close()
            await ws.send_text(json.dumps({"t": "exit", "code": None,
                                           "reason": "终端连接失败，请重新连接"}))
            await ws.close()
            return
        raw = sock._sock
        raw.settimeout(None)  # upgraded PTY streams must survive idle periods
        if not _user_from_cookie(token):
            _hard_close(raw)
            if shell_token:
                await asyncio.to_thread(_stop_exec_shell, dcli, container.id, shell_token)
            sock.close()
            dcli.close()
            await ws.close(code=4401)
            return
        _tty_socks.setdefault(sid, set()).add(raw)
    loop = asyncio.get_running_loop()
    # Bounded: when the browser can't keep up, the reader thread blocks on put,
    # stops reading the attach socket, and the backpressure reaches the sandbox
    # (its writes to the TTY block) instead of piling up in this process.
    out_q: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=TTY_QUEUE)
    stop = threading.Event()
    _ws_count[sid] = _ws_count.get(sid, 0) + 1
    _touch(sid)
    revoked, login_key = _watch_login(token)

    def put(item: bytes | None) -> bool:
        fut = asyncio.run_coroutine_threadsafe(out_q.put(item), loop)
        while not stop.is_set():
            try:
                fut.result(timeout=1)
                return True
            except TimeoutError:
                continue
        fut.cancel()
        return False

    def reader():
        try:
            while not stop.is_set():
                data = raw.recv(65536)
                if not data or not put(data):
                    break
        except OSError:
            pass
        put(None)

    threading.Thread(target=reader, daemon=True).start()

    async def pump_out():
        while True:
            data = await out_q.get()
            if data is None:
                break
            await ws.send_bytes(data)
        if exec_id:
            code = None
            try:
                state = await asyncio.to_thread(dcli.exec_inspect, exec_id)
                code = state.get("ExitCode")
            except docker.errors.APIError:
                pass
            await ws.send_text(json.dumps({"t": "exit", "code": code,
                                           "reason": "Shell 已退出或沙箱已重启、结束"}))
            return
        # stream closed: container exited (or detached)
        code = None
        try:
            res = await asyncio.to_thread(container.wait, timeout=3)
            code = res.get("StatusCode")
            _mark_stopped(sid, container.id)
        except docker.errors.NotFound:
            _mark_stopped(sid, container.id)
        except Exception:
            pass  # still running: we were merely detached
        await ws.send_text(json.dumps({"t": "exit", "code": code, "status": "stopped",
                                       "reason": _stop_reason.get(sid)}))

    async def pump_in():
        while True:
            msg = await ws.receive_text()
            if revoked.is_set() or not _user_from_cookie(token):
                revoked.set()
                return
            m = json.loads(msg)
            if m.get("t") == "i":
                await asyncio.to_thread(raw.sendall, m["d"].encode())
                _touch(sid)
            elif m.get("t") == "r":
                rows, cols = int(m["r"]), int(m["c"])
                if 0 < rows < 500 and 0 < cols < 1000:
                    if exec_id:
                        await asyncio.to_thread(dcli.exec_resize, exec_id, height=rows, width=cols)
                    else:
                        await asyncio.to_thread(dcli.resize, container.id, rows, cols)

    out_task = asyncio.create_task(pump_out())
    in_task = asyncio.create_task(pump_in())
    login_task = asyncio.create_task(_until_logged_out(token, revoked))
    try:
        done, _ = await asyncio.wait({out_task, in_task, login_task},
                                     return_when=asyncio.FIRST_COMPLETED)
        if login_task in done or revoked.is_set():
            await ws.send_text(json.dumps({"t": "revoked",
                                           "reason": "已退出登录或登录已过期，终端已断开"}))
            await ws.close(code=4401)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        stop.set()
        _unwatch_login(revoked, login_key)
        for t in (out_task, in_task, login_task):
            t.cancel()
            if t.done() and not t.cancelled():
                t.exception()  # mark retrieved (disconnects are expected)
        _hard_close(raw)
        _tty_socks.get(sid, set()).discard(raw)
        try:
            sock.close()
        except OSError:
            pass
        if shell_token:
            await asyncio.to_thread(_stop_exec_shell, dcli, container.id, shell_token)
        dcli.close()
        _ws_count[sid] -= 1
        try:
            await ws.close()
        except RuntimeError:
            pass


# ------------------------------------------------------------------ events
@app.get("/api/runs/{sid}/events")
async def run_events(sid: str, request: Request, user: User = Depends(current_user)):
    _run(sid, user)
    after = request.headers.get("last-event-id") or request.query_params.get("after") or "0"
    if not after.isdigit() or len(after) > 12:
        raise HTTPException(400, "bad event cursor")
    url = f"{GATEWAY_URL}/events/{sid}?after={int(after)}"
    token = request.cookies.get(COOKIE)

    async def relay():
        revoked, key = _watch_login(token)
        checked = time.time()
        try:
            async with _http.stream("GET", url,
                                    headers={"Authorization": f"Bearer {EVENTS_TOKEN}"},
                                    timeout=httpx.Timeout(None, connect=10)) as r:
                # the gateway sends a keepalive every 15s, so this loop wakes often
                async for chunk in r.aiter_raw():
                    if await request.is_disconnected() or revoked.is_set():
                        break
                    if time.time() - checked > LOGIN_RECHECK:
                        if not _user_from_cookie(token):
                            break
                        checked = time.time()
                    yield chunk
        finally:
            _unwatch_login(revoked, key)

    return StreamingResponse(relay(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ------------------------------------------------------------------ files
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv"}
MAX_ENTRIES = 2000
MAX_FILE = 256 * 1024


def _ws_root(sid: str) -> Path:
    return (WORKSPACES_DIR / sid).resolve()


@app.get("/api/runs/{sid}/files")
async def run_files(sid: str, user: User = Depends(current_user)):
    _run(sid, user)
    root = _ws_root(sid)
    entries: list[dict] = []

    def walk(d: Path, rel: str, depth: int):
        if depth > 8 or len(entries) >= MAX_ENTRIES:
            return
        try:
            items = sorted(os.scandir(d), key=lambda e: (not e.is_dir(follow_symlinks=False), e.name))
        except OSError:
            return
        for e in items:
            if len(entries) >= MAX_ENTRIES:
                return
            p = f"{rel}{e.name}"
            if e.is_symlink():
                entries.append({"path": p, "type": "link", "target": os.readlink(e.path)})
            elif e.is_dir(follow_symlinks=False):
                entries.append({"path": p, "type": "dir"})
                if e.name not in SKIP_DIRS:
                    walk(Path(e.path), p + "/", depth + 1)
            else:
                st = e.stat(follow_symlinks=False)
                entries.append({"path": p, "type": "file", "size": st.st_size, "mtime": st.st_mtime})

    await asyncio.to_thread(walk, root, "", 0)
    return {"entries": entries, "truncated": len(entries) >= MAX_ENTRIES}


def _read_workspace_file(root: Path, rel: str) -> tuple[int, bytes]:
    """Open root/rel without ever following a symlink, one component at a time
    relative to the parent's fd. The sandbox writes this tree concurrently, so
    a check-then-open (realpath, then open) could be raced by swapping in a
    symlink to e.g. the api's own database; with O_NOFOLLOW at every step there
    is no window. O_NONBLOCK keeps a planted FIFO from hanging the thread."""
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise HTTPException(400, "bad path")
    flags_dir = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(root, flags_dir)
    try:
        for part in parts[:-1]:
            nfd = os.open(part, flags_dir, dir_fd=fd)
            os.close(fd)
            fd = nfd
        ffd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                      dir_fd=fd)
    except OSError:
        raise HTTPException(404)   # missing, a symlink (ELOOP), or not a directory
    finally:
        os.close(fd)
    try:
        st = os.fstat(ffd)
        if not stat.S_ISREG(st.st_mode):
            raise HTTPException(404)
        return st.st_size, os.read(ffd, MAX_FILE)
    finally:
        os.close(ffd)


@app.get("/api/runs/{sid}/file")
async def run_file(sid: str, path: str, user: User = Depends(current_user)):
    _run(sid, user)
    size, data = await asyncio.to_thread(_read_workspace_file, _ws_root(sid), path)
    if b"\0" in data[:8192]:
        return {"path": path, "size": size, "binary": True, "content": None}
    return {"path": path, "size": size, "binary": False, "truncated": size > MAX_FILE,
            "content": data.decode("utf-8", errors="replace")}


# ------------------------------------------------------------------ lifecycle
def _workspace_usage(sid: str) -> tuple[int, int, bool]:
    """(bytes on disk, entries, over_limit) for a workspace; stops counting
    once over a limit. Never follows symlinks."""
    max_bytes, total, n = WORKSPACE_MAX_MB * 1024 * 1024, 0, 0
    stack = [str(WORKSPACES_DIR / sid)]
    while stack:
        try:
            it = os.scandir(stack.pop())
        except OSError:
            continue
        with it:
            for e in it:
                n += 1
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                total += st.st_blocks * 512
                if e.is_dir(follow_symlinks=False):
                    stack.append(e.path)
                if total > max_bytes or n > WORKSPACE_MAX_FILES:
                    return total, n, True
    return total, n, False


def _quota_message(total: int, n: int) -> str:
    return (f"工作区超出限制（{WORKSPACE_MAX_MB} MB / {WORKSPACE_MAX_FILES} 个文件），"
            f"沙箱已停止。当前约 {total // 1048576} MB、{n} 个文件以上。请新建会话")


async def _quota_watch():
    """Stop sandboxes whose workspace outgrows the per-session limit."""
    while True:
        await asyncio.sleep(QUOTA_INTERVAL)
        try:
            with closing(db()) as c:
                sids = [r["sid"] for r in c.execute(
                    "SELECT sid FROM runs WHERE status='running'").fetchall()]
            for sid in sids:
                total, n, over = await asyncio.to_thread(_workspace_usage, sid)
                if not over:
                    continue
                msg = _quota_message(total, n)
                async with _lock_for(sid):
                    with closing(db()) as c:
                        row = c.execute("SELECT status, container_id FROM runs WHERE sid=?",
                                        (sid,)).fetchone()
                    if not row or row["status"] != "running":
                        continue                     # closed/restarted meanwhile
                    _stop_reason[sid] = msg
                    try:
                        await asyncio.to_thread(
                            lambda: _docker.containers.get(_container_name(sid)).kill())
                    except docker.errors.APIError:
                        pass
                    _mark_stopped(sid, row["container_id"])
                try:
                    await _gateway("POST", f"/events/{sid}",
                                   json={"type": "quota_exceeded", "message": msg})
                except httpx.HTTPError:
                    pass
                print("quota:", sid, msg, flush=True)
        except Exception as exc:
            print("quota:", repr(exc), flush=True)


def _remove_workspace(sid: str) -> bool:
    path = WORKSPACES_DIR / sid
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        print("purge:", sid, repr(exc), flush=True)
    return not os.path.lexists(path)


async def _purge_old() -> None:
    """Retention: drop closed sessions older than RETAIN_DAYS entirely (workspace,
    gateway event log, run row), and expired login tokens."""
    now = time.time()
    with closing(db()) as c, c:
        c.execute("DELETE FROM logins WHERE expires<?", (now,))
    if RETAIN_DAYS <= 0:
        return
    with closing(db()) as c:
        rows = c.execute("SELECT sid FROM runs WHERE status='closed' AND last_active<?",
                         (now - RETAIN_DAYS * 86400,)).fetchall()
    for r in rows:
        sid = r["sid"]
        if not SID_RE.match(sid):
            continue
        # rmtree uses the fd-based, symlink-safe variant on Linux. Keep the record
        # (and retry next round) unless the workspace is really gone.
        if not await asyncio.to_thread(_remove_workspace, sid):
            print("purge: could not remove workspace of", sid, flush=True)
            continue
        try:
            await _gateway("DELETE", f"/admin/sessions/{sid}/events")
        except httpx.HTTPError as exc:
            print("purge:", sid, repr(exc), flush=True)
            continue                         # retry next round
        with closing(db()) as c, c:
            c.execute("DELETE FROM runs WHERE sid=? AND status='closed'", (sid,))
        _sid_locks.pop(sid, None)
    if rows:
        print(f"purge: removed {len(rows)} closed session(s) older than {RETAIN_DAYS:g} days",
              flush=True)


async def _reaper():
    """Close sessions nobody is watching once they've been idle IDLE_TIMEOUT.
    Covers both live sandboxes and ones whose program already exited
    ('stopped'), whose containers would otherwise linger until a manual close.
    About once an hour also applies the retention policy."""
    last_purge = 0.0
    while True:
        await asyncio.sleep(REAP_INTERVAL)
        if time.time() - last_purge > 3600:
            last_purge = time.time()
            try:
                await _purge_old()
            except Exception as exc:
                print("purge:", repr(exc), flush=True)
        try:
            with closing(db()) as c:
                rows = c.execute("SELECT sid, status, last_active FROM runs "
                                 "WHERE status IN ('starting', 'running', 'stopped')").fetchall()
        except Exception as exc:
            print("reaper:", repr(exc), flush=True)
            continue
        now = time.time()
        for r in rows:
            sid = r["sid"]
            try:
                if r["status"] == "starting":
                    # a launch that died without cleaning up (api crash, hung
                    # Docker call): release the slot so it doesn't stay pinned
                    if now - r["last_active"] > STARTING_TIMEOUT and not _lock_for(sid).locked():
                        with closing(db()) as c, c:
                            c.execute("UPDATE runs SET status='stopped' "
                                      "WHERE sid=? AND status='starting'", (sid,))
                        print("reaper: released stuck start", sid, flush=True)
                elif _ws_count.get(sid, 0) == 0 and now - r["last_active"] > IDLE_TIMEOUT:
                    await _close(sid)
            except Exception as exc:  # one bad run must not stop the others
                print("reaper:", sid, repr(exc), flush=True)


@app.on_event("startup")
async def startup():
    global _docker, _http
    init_db()
    WORKSPACES_DIR.mkdir(parents=True, exist_ok=True)
    _docker = docker.from_env()
    _http = httpx.AsyncClient(timeout=30)
    # containers that died while we were down
    with closing(db()) as c:
        rows = c.execute("SELECT sid FROM runs WHERE status IN ('running','starting')").fetchall()
    for r in rows:
        try:
            st = _docker.containers.get(_container_name(r["sid"])).status
            if st != "running":
                _set_status(r["sid"], "stopped")
        except docker.errors.NotFound:
            _set_status(r["sid"], "stopped")
    asyncio.create_task(_reaper())
    asyncio.create_task(_quota_watch())


@app.on_event("shutdown")
async def shutdown():
    if _http:
        await _http.aclose()


# ------------------------------------------------------------------ web UI
# The site is the upstream Next.js static export (+ our Run tab overlay).
# Next fingerprints everything under /_next/static -> cache forever; HTML and
# the rest must revalidate so a redeploy is picked up without a hard refresh.
DEFAULT_LOCALE = os.environ.get("DEFAULT_LOCALE", "zh")


def _static(target: Path, rel: str, status: int = 200) -> FileResponse:
    cache = ("public, max-age=31536000, immutable" if rel.startswith("_next/static/")
             else "no-cache")
    return FileResponse(target, status_code=status, headers={"Cache-Control": cache})


@app.api_route("/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
async def web(path: str, request: Request):
    if path.startswith("api/"):
        raise HTTPException(404)
    if path in ("", "index.html"):
        return RedirectResponse(f"/{DEFAULT_LOCALE}/", status_code=302)
    root = WEB_DIST.resolve()
    target = (root / path).resolve()
    if root != target and root not in target.parents:
        raise HTTPException(404)
    if target.is_file():
        return _static(target, path)
    if target.is_dir() and (target / "index.html").is_file():
        if not path.endswith("/"):   # export uses trailingSlash: true
            q = f"?{request.url.query}" if request.url.query else ""
            return RedirectResponse(f"/{path}/{q}", status_code=308)
        return _static(target / "index.html", path)
    not_found = root / "404.html"
    if not_found.is_file():
        return _static(not_found, "404.html", status=404)
    return JSONResponse({"error": "site not built"}, status_code=503)
