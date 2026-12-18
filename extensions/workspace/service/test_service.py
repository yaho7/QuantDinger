"""Run in the workspace image with a disposable /projects volume."""

import asyncio
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import server
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer


class Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir="/projects")
        self.addCleanup(self.tmp.cleanup)
        server.ROOT = Path(self.tmp.name)
        server.ROOT.chmod(0o711)
        self.user = {
            "id": 1,
            "role": {"id": "admin"},
            "must_change_initial_password": False,
        }

        async def info(request):
            self.assertEqual(request.headers.get("Authorization"), "Bearer test")
            return web.json_response({"code": 1, "data": self.user})

        auth = web.Application()
        auth.router.add_get("/", info)
        self.auth = TestServer(auth)
        await self.auth.start_server()
        self.addAsyncCleanup(self.auth.close)
        server.AUTH = str(self.auth.make_url("/"))
        self.client = TestClient(TestServer(server.application()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.headers = {"Authorization": "Bearer test"}

    async def call(self, action, name="alpha", **kwargs):
        r = await self.client.post(
            server.API,
            json=dict(action=action, name=name, **kwargs),
            headers=self.headers,
        )
        self.assertEqual(r.status, 200)
        return await r.json()

    async def test_access(self):
        self.assertEqual((await self.client.post(server.API, json={})).status, 401)
        for change in (
            {"id": 2},
            {"role": {"id": "user"}},
            {"must_change_initial_password": True},
        ):
            with patch.dict(self.user, change):
                self.assertEqual(
                    (
                        await self.client.post(
                            server.API, json={}, headers=self.headers
                        )
                    ).status,
                    403,
                )
        self.assertIn("error", await self.call("init", "../escape"))
        with self.assertRaises(Exception) as e:
            await self.client.ws_connect(
                server.API + "terminal/alpha", origin="https://invalid.example"
            )
        self.assertEqual(e.exception.status, 403)

    async def test_git(self):
        self.assertEqual((await self.call("init"))["branch"], "main")
        self.assertIn("error", await self.call("write", path="../bad.py", code="x"))
        v = await self.call("write", path="a.py", code="x=1")
        self.assertEqual((await self.call("read", path="a.py"))["code"], "x=1")
        self.assertIn("head", await self.call("commit", message="start"))
        self.assertEqual(
            (await self.call("branch", branch="feature"))["branch"], "feature"
        )
        self.assertEqual((await self.call("switch", branch="main"))["branch"], "main")
        self.assertIn("error", await self.call("write", path="a.py", code="invalid"))
        await self.call("write", path="a.py", code="x=2", version=v["version"])
        self.assertIn("+x=2", (await self.call("diff"))["output"])
        self.assertEqual((await self.call("revision", path="a.py"))["code"], "x=1")
        self.assertIn("error", await self.call("switch", branch="feature"))

    async def test_github(self):
        server.CLIENT = "test"
        device = {
            "device_code": "hidden",
            "user_code": "123",
            "expires_in": 900,
            "interval": 5,
        }
        with patch.object(server.GitHub, "identity", new=AsyncMock(return_value="demo")), patch.object(
            server.GitHub,
            "post",
            new=AsyncMock(side_effect=[device, {"access_token": "secret"}]),
        ):
            self.assertEqual(
                await self.call("authorize"), {"code": "123", "interval": 5, "expires": 900}
            )
            with patch.object(server, "time") as clock:
                import time

                clock.monotonic.return_value = time.monotonic() + 10
                result = await self.call("poll")
                self.assertTrue(result["connected"])
                self.assertEqual(result["login"], "demo")
                self.assertLessEqual(result["expires"], 3600)
                self.assertNotIn("secret", str(await self.call("list")))
        self.assertIn(
            "error", await self.call("clone", repository="https://evil.test/proj")
        )
        with tempfile.TemporaryDirectory() as path:

            def git(*args):
                subprocess.run(
                    ["git", "-C", path, *args], check=True, capture_output=True
                )

            git("init", "-b", "main")
            git("config", "user.name", "test")
            git("config", "user.email", "test@example.com")
            orig = server.command

            async def offline(uid, cwd, env, *args, **kwargs):
                if "clone" in args:
                    self.assertIn("GIT_CONFIG_VALUE_0", env)
                    self.assertNotIn("secret", str(args))
                    os.chown(Path(path, ".git"), uid, uid)
                    args = (*args[:-2], "file://" + path, "objects")
                else:
                    self.assertNotIn("GIT_CONFIG_VALUE_0", env)
                try:
                    return await orig(uid, cwd, env, *args, **kwargs)
                finally:
                    os.chown(Path(path, ".git"), 0, 0)

            os.chmod(path, 0o755)
            with patch.object(server, "command", offline):
                for index, action in enumerate(["clone", "pull"]):
                    Path(path, "a.py").write_text(str(index))
                    git("add", ".")
                    git("commit", "-m", str(index))
                    res = await self.call(action, repository="owner/repo")
                    self.assertEqual(res.get("branch"), "main", res)
                    self.assertEqual(
                        (await self.call("read", path="a.py"))["code"], str(index)
                    )
            await self.call("disconnect")
            self.assertFalse((await self.call("list"))["connected"])

    async def test_github_failures(self):
        with patch.object(server, "CLIENT", "fixture"), patch.object(server.GitHub, "post",
                  new=AsyncMock(side_effect=[{"device_code":"hidden", "user_code":"123",
                    "expires_in":900, "interval":5}, {"error":"slow_down"}, {"error":"access_denied"}])):
            await self.call("authorize")
            import time
            start = time.monotonic()
            with patch.object(server, "time") as clock:
                clock.monotonic.return_value = start + 6
                self.assertEqual((await self.call("poll"))["interval"], 10)
                clock.monotonic.return_value += 12
                self.assertEqual((await self.call("poll"))["error"], "github_denied")
                self.assertEqual((await self.call("poll"))["error"], "expired")
                self.assertFalse((await self.call("list"))["login"])

    async def test_terminal(self):
        await self.call("init")
        await self.call("init", "beta")
        url = server.API + "terminal/alpha"
        ws = await self.client.ws_connect(
            url, origin=str(self.client.make_url("/")).rstrip("/")
        )
        await ws.send_str("Bearer test")
        await ws.send_json([32, 90])
        other = server.ROOT / "1/beta/repo"
        await ws.send_bytes(
            f"id -u; stty size; test ! -r {other} && echo SAFE; uv init --bare; uv lock; exit\n".encode()
        )
        output = b""
        async with asyncio.timeout(15):
            async for msg in ws:
                output += msg.data
        self.assertIn(b"\r20001\r\n", output)
        self.assertIn(b"32 90\r\nSAFE\r\n", output)
        self.assertIn("output", await self.call("sync"))
