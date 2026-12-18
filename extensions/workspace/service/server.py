"""Admin-only workspace controller. Never execute a checkout with controller privileges."""

import asyncio
import base64
import json
import os
import re
import signal
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout, WSMsgType, web
from ptyprocess import PtyProcess

ROOT = Path("/projects")
AUTH = "http://frontend/api/auth/info"
CLIENT = os.getenv("WORKSPACE_GITHUB_CLIENT_ID", "")
ADMIN = int(os.getenv("WORKSPACE_ADMIN_ID", "1"))
API = "/api/workspaces/v1/"
ENV = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "LANG": "C.UTF-8",
    "GIT_TERMINAL_PROMPT": "0",
}


async def check(token):
    if not isinstance(token, str) or not re.fullmatch(r"Bearer [A-Za-z0-9._-]+", token):
        raise web.HTTPUnauthorized()
    async with (
        ClientSession(timeout=ClientTimeout(total=6)) as session,
        (
            session.get(AUTH, headers={"Authorization": token}, allow_redirects=False)
        ) as res,
    ):
        if res.status != 200:
            raise web.HTTPForbidden()
        result = await res.json()
    user = result.get("data") or {}
    if (
        result.get("code") != 1
        or user.get("id") != ADMIN
        or ADMIN <= 0
        or user.get("role", {}).get("id") != "admin"
        or user.get("must_change_initial_password") is not False
    ):
        raise web.HTTPForbidden()


def project(name, create=False):
    if not isinstance(name, str) or not re.fullmatch(
        r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}", name
    ):
        raise ValueError("invalid_name")
    owner = ROOT / str(ADMIN)
    owner.mkdir(exist_ok=True, mode=0o711)
    base = owner / name
    if create:
        ids = [p.stat().st_uid for p in ROOT.glob("*/*/repo")]
        uid = max([20000, *ids]) + 1
        if uid > 20512:
            raise ValueError("project_limit")
        if base.exists():
            raise ValueError("already_exists")
        base.mkdir(mode=0o711)
        for part in ("home", "repo"):
            (base / part).mkdir(mode=0o700)
            os.chown(base / part, uid, uid)
    if not (base / "repo").is_dir():
        raise ValueError("missing_project")
    uid = (base / "repo").stat().st_uid
    if not 20000 < uid <= 20512:
        raise ValueError("invalid_owner")
    return base, uid


def environment(base):
    return {
        **ENV,
        "HOME": str(base / "home"),
        "TERM": "xterm-256color",
        "USER": "developer",
        "UV_PYTHON_DOWNLOADS": "never",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


async def command(uid, cwd, env, *args, payload=None):
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=cwd,
        env=env,
        user=uid,
        group=uid,
        extra_groups=(),
        start_new_session=True,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        output, _ = await asyncio.wait_for(proc.communicate(payload), 180)
    finally:
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()
    if proc.returncode:
        raise ValueError("command_failed")
    return output


class GitHub:
    def __init__(self):
        self.clear()

    def clear(self):
        self.login = self.device = self.token = ""
        self.deadline = self.poll_at = 0

    @property
    def access(self):
        if time.monotonic() >= self.deadline:
            self.clear()
        return self.token

    async def post(self, path, **data):
        async with (
            ClientSession(timeout=ClientTimeout(total=15)) as session,
            (
                session.post(
                    "https://github.com/login/" + path,
                    allow_redirects=False,
                    headers={"Accept": "application/json"},
                    data=dict(data, client_id=CLIENT),
                )
            ) as r,
        ):
            if r.status != 200:
                raise ValueError("github_failed")
            return await r.json()

    async def identity(self, token):
        async with ClientSession(timeout=ClientTimeout(total=10)) as session:
            async with session.get("https://api.github.com/user", allow_redirects=False,
                                   headers={"Authorization": "Bearer " + token}) as res:
                if res.status == 200:
                    login = (await res.json()).get("login")
                    if isinstance(login, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", login):
                        return login
        raise ValueError("github_failed")

    def status(self):
        connected = bool(self.access)
        return {"connected": connected, "login": self.login,
                "expires": max(0, int(self.deadline - time.monotonic())) if connected else 0}

    async def authorize(self, action):
        if action == "disconnect":
            self.clear()
            return {}
        if not CLIENT:
            raise ValueError("github_unconfigured")
        if action == "authorize":
            self.clear()
            res = await self.post("device/code")
            self.device = res["device_code"]
            self.deadline = time.monotonic() + res["expires_in"]
            self.interval = max(5, res["interval"])
            self.poll_at = time.monotonic() + self.interval
            return {"code": res["user_code"], "interval": self.interval, "expires": res["expires_in"]}
        if self.access:
            return self.status()
        if not self.device:
            raise ValueError("expired")
        if time.monotonic() >= self.poll_at:
            res = await self.post(
                "oauth/access_token",
                device_code=self.device,
                grant_type="urn:ietf:params:oauth:grant-type:device_code",
            )
            if res.get("access_token"):
                self.device = ""
                self.login = await self.identity(res["access_token"])
                self.token = res["access_token"]
                self.deadline = time.monotonic() + min(
                    3600, res.get("expires_in", 3600)
                )
                return self.status()
            if res.get("error") == "slow_down":
                self.interval += 5
            elif res.get("error") != "authorization_pending":
                self.clear()
                raise ValueError("expired" if res.get("error") == "expired_token" else "github_denied")
            self.poll_at = time.monotonic() + self.interval
        return {"interval": self.interval}

    async def bundle(self, slug, folder, uid):
        # No project config, hooks, environment or checkout is consulted by authenticated Git.
        if not isinstance(slug, str) or not re.fullmatch(
            r"[\w-]{1,100}/[\w-][\w.-]{0,99}", slug, re.ASCII
        ):
            raise ValueError("invalid_repository")
        url = f"https://github.com/{slug}.git"
        env = dict(ENV, HOME=str(folder), GIT_CONFIG_NOSYSTEM="1")
        if self.access:
            encoded = base64.b64encode(
                f"x-access-token:{self.access}".encode()
            ).decode()
            env.update(
                GIT_CONFIG_COUNT="1",
                GIT_CONFIG_KEY_0="http.extraHeader",
                GIT_CONFIG_VALUE_0=f"Authorization: Basic {encoded}",
            )
        os.chown(folder, 19999, 19999)
        await command(
            19999,
            folder,
            env,
            "git",
            "-c",
            "http.followRedirects=false",
            "clone",
            "--bare",
            url,
            "objects",
        )
        repo = folder / "objects"
        branch = (
            (await command(19999, repo, ENV, "git", "symbolic-ref", "--short", "HEAD"))
            .decode()
            .strip()
        )
        pack = folder / "transfer.bundle"
        await command(
            19999, repo, ENV, "git", "bundle", "create", str(pack), "--branches"
        )
        os.chmod(pack, 0o400)
        os.chown(pack, uid, uid)
        os.chmod(folder, 0o711)
        return {"bundle": str(pack), "default": branch, "url": url}


async def operate(base, uid, data):
    raw = await command(
        uid,
        base / "repo",
        environment(base),
        sys.executable,
        "-IB",
        str(Path(__file__).with_name("project.py")),
        payload=json.dumps(data).encode(),
    )
    return json.loads(raw)


class Workspace:
    def __init__(self):
        self.github = GitHub()
        self.lock = asyncio.Lock()
        self.terminals = set()

    async def handle(self, request):
        await check(request.headers.get("Authorization"))
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        data = await request.json()
        if not isinstance(data, dict) or not all(
            isinstance(v, str) for v in data.values()
        ):
            raise ValueError("invalid_request")
        action = data["action"]
        name = data.get("name")
        if action == "list":
            return {
                "projects": sorted(
                    p.name for p in (ROOT / str(ADMIN)).glob("*") if p.is_dir()
                ),
                **self.github.status(),
                "configured": bool(CLIENT),
            }
        if self.lock.locked():
            raise ValueError("busy")
        async with self.lock:
            if action in ("authorize", "poll", "disconnect"):
                return await self.github.authorize(action)
            if action in ("clone", "pull"):
                with tempfile.TemporaryDirectory() as tmp:
                    # An authenticated checkout can only be requested by the designated admin.
                    if action == "clone":
                        if not isinstance(name, str) or not re.fullmatch(
                            r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}", name
                        ):
                            raise ValueError("invalid_name")
                        uid = 19999
                    else:
                        base, uid = project(name)
                    transfer = await self.github.bundle(
                        data["repository"], Path(tmp), uid
                    )
                    if action == "clone":
                        base, uid = project(name, True)
                        os.chown(transfer["bundle"], uid, uid)
                    return await operate(base, uid, {**data, **transfer})
            base, uid = project(name, action == "init")
            return await operate(base, uid, data)

    async def terminal(self, request):
        origin = urlsplit(request.headers.get("Origin", ""))
        if origin.scheme not in ("http", "https") or origin.netloc != request.host:
            raise web.HTTPForbidden()
        ws = web.WebSocketResponse(max_msg_size=65536, heartbeat=25)
        await ws.prepare(request)
        proc = None
        tasks = []
        name = request.match_info["name"]
        try:
            token = await ws.receive_str(timeout=6)
            await check(token)
            base, uid = project(name)
            if name in self.terminals or len(self.terminals) >= 6:
                await ws.close(code=1013)
                return ws

            def drop():
                os.setgroups([])
                os.setgid(uid)
                os.setuid(uid)
                os.umask(0o077)

            proc = PtyProcess.spawn(
                ["/bin/bash", "--norc", "-i"],
                cwd=str(base / "repo"),
                env=environment(base),
                preexec_fn=drop,
            )
            self.terminals.add(name)
            loop = asyncio.get_running_loop()
            ready = asyncio.Event()
            os.set_blocking(proc.fd, False)

            async def transmit():
                while True:
                    loop.add_reader(proc.fd, ready.set)
                    try:
                        await ready.wait()
                    finally:
                        loop.remove_reader(proc.fd)
                        ready.clear()
                    chunk = os.read(proc.fd, 16384)
                    if not chunk:
                        return
                    await ws.send_bytes(chunk)

            async def receive():
                async for msg in ws:
                    if msg.type == WSMsgType.BINARY:
                        view = memoryview(msg.data)
                        while view:
                            try:
                                view = view[os.write(proc.fd, view) :]
                            except BlockingIOError:
                                await asyncio.sleep(0.01)
                    elif msg.type == WSMsgType.TEXT:
                        rows, cols = json.loads(msg.data)
                        proc.setwinsize(
                            max(2, min(300, int(rows))), max(2, min(500, int(cols)))
                        )

            async def refresh():
                while True:
                    await asyncio.sleep(30)
                    await check(token)

            tasks = [asyncio.create_task(fn()) for fn in (transmit, receive, refresh)]
            await asyncio.wait(tasks, timeout=3600, return_when=asyncio.FIRST_COMPLETED)
        except (web.HTTPException, ValueError, TypeError, TimeoutError, ClientError):
            await ws.close(code=1008)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if proc:
                self.terminals.discard(name)
                proc.close(force=True)
            await ws.close()
        return ws


def application():
    service = Workspace()

    async def api(request):
        try:
            res = await service.handle(request)
        except (ValueError, KeyError, ClientError, TimeoutError) as exc:
            # Do not include upstream response bodies, URLs or credentials in errors.
            reason = str(exc)
            res = {"error": reason if reason in {"expired", "github_denied", "github_failed", "busy"} else "operation_failed"}
        return web.json_response(res, headers={"Cache-Control": "no-store"})

    app = web.Application(client_max_size=2 * 1024 * 1024)
    app.router.add_post(API, api)
    app.router.add_get(API + "terminal/{name}", service.terminal)
    return app


if __name__ == "__main__":
    web.run_app(application(), port=8091, access_log=None)
