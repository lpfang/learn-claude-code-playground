"""Integration regression. Run inside the API image with Docker access.

LCC_API_SOURCE may point to a candidate app.py. The test starts a localhost-only
API with its own temporary database and users, and always closes its sandbox.
"""
import asyncio
import json
import os
import secrets
import subprocess
import tempfile
import time
from pathlib import Path

import docker
import httpx
import websockets

BASE = "http://127.0.0.1:8011"
SOCKET = "ws://127.0.0.1:8011"


async def read_until(ws, marker, timeout=30):
    output = ""
    async with asyncio.timeout(timeout):
        while marker not in output:
            chunk = await ws.recv()
            if isinstance(chunk, str):
                raise AssertionError(f"Unexpected terminal control message: {chunk}")
            output += chunk.decode(errors="replace")
    return output


async def shell_command(ws, command, number):
    marker = f"__SHELL_DONE_{number}__"
    suffix = f"; printf '\\n%s%s\\n' '__SHELL_' 'DONE_{number}__'"
    await ws.send(json.dumps({"t": "i", "d": command + suffix + chr(13)}))
    return await read_until(ws, marker)


async def expect_disconnected(ws):
    async with asyncio.timeout(20):
        try:
            while True:
                data = await ws.recv()
                if isinstance(data, str) and json.loads(data).get("t") in {"exit", "revoked"}:
                    return
        except websockets.ConnectionClosed:
            return


def shell_processes(container):
    code = """from pathlib import Path
count=0
for p in Path('/proc').iterdir():
 if not p.name.isdigit(): continue
 try:
  if any(v.startswith(b'LCC_SHELL_TOKEN=') for v in (p/'environ').read_bytes().split(bytes([0]))):
   count+=1
 except OSError: pass
print(count)
"""
    result = container.exec_run(["python", "-c", code])
    assert result.exit_code == 0, result.output
    return int(result.output.decode().strip())


async def wait_shell_count(container, count):
    for _ in range(40):
        if await asyncio.to_thread(shell_processes, container) == count:
            return
        await asyncio.sleep(0.25)
    raise AssertionError(f"Expected {count} shell processes")


async def exercise(password):
    sid = None
    client = docker.from_env()
    async with httpx.AsyncClient(base_url=BASE, timeout=60) as api:
        async def login(username="shell-test-owner"):
            r = await api.post("/api/login", json={"username": username, "password": password})
            r.raise_for_status()

        def connect(mode="shell", cookie=None, origin=BASE):
            if cookie is None:
                cookie = "; ".join(f"{k}={v}" for k, v in api.cookies.items())
            return websockets.connect(
                f"{SOCKET}/api/runs/{sid}/tty?mode={mode}",
                additional_headers={"Cookie": cookie, "Origin": origin},
            )

        async def refused(**options):
            try:
                async with connect(**options) as ws:
                    await ws.recv()
            except (websockets.ConnectionClosed, websockets.InvalidStatus):
                return
            raise AssertionError("Unauthorized terminal accepted")

        try:
            await login()
            r = await api.post("/api/runs", json={"chapter": "s01"})
            r.raise_for_status()
            sid = r.json()["sid"]
            container = client.containers.get("lcc-run-" + sid)
            await refused(cookie="")
            await refused(origin="http://untrusted.invalid")
            await login("shell-test-other")
            await refused()
            await login()
            async with connect(mode="agent") as agent:
                await read_until(agent, "s01 >>")
                async with connect() as first:
                    await read_until(first, "shell:")
                    await asyncio.sleep(12)  # longer than the Docker REST timeout
                    assert "idle-ok" in await shell_command(first, "echo idle-ok", "idle")
                    await first.send(json.dumps({"t": "r", "r": 37, "c": 93}))
                    output = await shell_command(first, "pwd; id -u; stty size; echo shared > shell_probe.txt", 1)
                    assert "/workspace" in output and "1000" in output and "37 93" in output, output
                    async with connect() as second:
                        await read_until(second, "shell:")
                        assert "shared" in await shell_command(second, "cat shell_probe.txt", 2)
                        try:
                            data = await asyncio.wait_for(agent.recv(), 0.5)
                            raise AssertionError(f"Shell output leaked into Agent: {data!r}")
                        except asyncio.TimeoutError:
                            pass
                        await first.close()
                        await wait_shell_count(container, 1)
                        await second.send(json.dumps({"t": "i", "d": "exit" + chr(13)}))
                        await expect_disconnected(second)
                    await wait_shell_count(container, 0)
                runs = (await api.get("/api/runs")).json()
                assert next(r for r in runs if r["sid"] == sid)["status"] == "running"
                # Exercise the normal Agent path after closing both exec shells.
                await agent.send(json.dumps({"t": "i", "d": "只回复 READY，不调用工具。" + chr(13)}, ensure_ascii=False))
                assert "READY" in await read_until(agent, "s01 >>", timeout=180)
                async with connect() as old_shell:
                    await read_until(old_shell, "shell:")
                    r = await api.post(f"/api/runs/{sid}/restart")
                    r.raise_for_status()
                    await expect_disconnected(old_shell)
                    await expect_disconnected(agent)
            async with connect() as recalled:
                await read_until(recalled, "shell:")
                assert "shared" in await shell_command(recalled, "cat shell_probe.txt", 3)
                (await api.post("/api/logout")).raise_for_status()
                await expect_disconnected(recalled)
            await login()
            async with connect() as closing:
                await read_until(closing, "shell:")
                (await api.delete(f"/api/runs/{sid}")).raise_for_status()
                await expect_disconnected(closing)
            print("PASS: shell PTY, resize, shared files, independent Agent I/O, exit isolation, process cleanup, ownership/origin/auth, restart, logout, session close", flush=True)
        finally:
            if sid:
                await login()
                (await api.delete(f"/api/runs/{sid}")).raise_for_status()
            client.close()


def main():
    password = secrets.token_urlsafe(24)
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        source = Path(os.environ.get("LCC_API_SOURCE", "/app/app.py")).read_text()
        source += """
if __name__ == "__main__":
    import uvicorn
    init_db()
    with closing(db()) as c, c:
        for username in ("shell-test-owner", "shell-test-other"):
            c.execute("INSERT INTO users(username,pw_hash,created) VALUES(?,?,?)",
                      (username,ph.hash(os.environ["SHELL_TEST_PASSWORD"]),time.time()))
    uvicorn.run(app,host="127.0.0.1",port=8011,log_level="warning")
"""
        candidate = root / "app.py"
        candidate.write_text(source)
        env = {**os.environ, "DB_PATH": str(root / "api.db"),
               "SHELL_TEST_PASSWORD": password, "COOKIE_SECURE": "0",
               "MAX_RUNS_TOTAL": "1", "MAX_RUNS_PER_USER": "1",
               "REAP_INTERVAL": "3600", "IDLE_TIMEOUT": "3600"}
        with (root / "server.log").open("w+") as log:
            process = subprocess.Popen(["python", str(candidate)], env=env, stdout=log, stderr=log)
            try:
                for _ in range(100):
                    if process.poll() is not None:
                        raise RuntimeError("Test API exited")
                    try:
                        if httpx.get(BASE + "/api/me", timeout=1).status_code == 401:
                            break
                    except httpx.HTTPError:
                        pass
                    time.sleep(0.2)
                else:
                    raise TimeoutError("Test API did not start")
                asyncio.run(exercise(password))
            except Exception:
                log.seek(0)
                print(log.read())
                raise
            finally:
                process.terminate()
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


if __name__ == "__main__":
    main()
