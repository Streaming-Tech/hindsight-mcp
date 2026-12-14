"""Exercise the actual sidecar HTTP boundary with synthetic upstream memories."""

import asyncio
import json
import socket
import tempfile
import unittest
from pathlib import Path

import httpx
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from mirror import Hindsight, Mirror
from server import create_app
from test_mirror import BANKS, STAMP, FakeHindsight

TOKEN = "synthetic-local-client-token"


class HTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.fake = FakeHindsight()
        self.fake.online = False
        self.remote = Hindsight(
            "https://synthetic.invalid",
            "synthetic-upstream-key",
            httpx.MockTransport(self.fake.handle),
        )
        self.mirror = Mirror(Path(self.directory.name) / "state/mirror.sqlite", BANKS, self.remote)
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        self.url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        self.server = uvicorn.Server(
            uvicorn.Config(create_app(self.mirror, TOKEN, 1), log_config=None, access_log=False)
        )
        self.task = asyncio.create_task(self.server.serve(sockets=[listener]))
        for _ in range(100):
            if self.server.started:
                break
            if self.task.done():
                await self.task
                raise AssertionError("HTTP server stopped during startup")
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("HTTP server did not start")
        self.client = httpx.AsyncClient(base_url=self.url, trust_env=False)

    async def asyncTearDown(self):
        await self.client.aclose()
        self.server.should_exit = True
        await asyncio.wait_for(self.task, 5)
        self.directory.cleanup()

    async def test_health_authentication_limits_and_host(self):
        health = await self.client.get("/health")
        self.assertEqual(health.status_code, 200)
        self.assertTrue(health.json()["sync_worker_running"])
        rejected = await self.client.post(
            "/mcp", json={"jsonrpc": "2.0", "method": "tools/list", "id": 1}
        )
        self.assertEqual(rejected.status_code, 401)
        oversize = await self.client.post(
            "/mcp", headers={"Authorization": "Bearer " + TOKEN}, content=b"x" * (1024 * 1024 + 1)
        )
        self.assertEqual(oversize.status_code, 413)
        wrong_host = await self.client.post(
            "/mcp",
            headers={"Authorization": "Bearer " + TOKEN, "Host": "untrusted.invalid"},
            json={"jsonrpc": "2.0", "method": "tools/list", "id": 1},
        )
        self.assertEqual(wrong_host.status_code, 421)

    async def test_native_mcp_both_paths_offline_and_background_delivery(self):
        async with httpx.AsyncClient(
            headers={"Authorization": "Bearer " + TOKEN}, trust_env=False
        ) as client:
            for path in ("/mcp", "/mcp/"):
                async with (
                    streamable_http_client(self.url + path, http_client=client) as (read, write, _),
                    ClientSession(read, write) as session,
                ):
                    await session.initialize()
                    tools = await session.list_tools()
                    self.assertEqual(
                        {tool.name for tool in tools.tools},
                        {"list_banks", "retain", "recall", "status", "sync"},
                    )
                    result = await session.call_tool(
                        "retain",
                        {
                            "bank_id": "engineering",
                            "content": "Portable sidecar memory",
                            "timestamp": STAMP,
                            "operation_id": "http-event",
                        },
                    )
                    self.assertFalse(result.isError)
                    recalled = await session.call_tool(
                        "recall", {"bank_id": "engineering", "query": "portable"}
                    )
                    self.assertIn("Portable sidecar memory", recalled.content[0].text)
                    self.assertIn("local_keyword", recalled.content[0].text)
                    self.fake.online = True
                    for _ in range(100):
                        if self.mirror.status()["writes"] == {"delivered": 1}:
                            break
                        await asyncio.sleep(0.03)
                    else:
                        raise AssertionError("Background worker did not deliver")
                    self.assertEqual(len(self.fake.writes), 1)
                    self.fake.online = False

    async def test_framework_errors_redact_credentials(self):
        payload = {
            "jsonrpc": "2.0",
            "method": "tools/call",
            "id": 9,
            "params": {
                "name": "retain",
                "arguments": {"bank_id": "synthetic-upstream-key", "content": TOKEN},
            },
        }
        result = await self.client.post(
            "/mcp",
            headers={
                "Authorization": "Bearer " + TOKEN,
                "Accept": "application/json, text/event-stream",
            },
            json=payload,
        )
        self.assertNotIn("synthetic-upstream-key", result.text)
        self.assertNotIn(TOKEN, result.text)
        self.assertNotIn("synthetic-up", result.text)
        self.assertNotIn("local-client-token", result.text)
        self.assertIn("check arguments", result.text)
        self.assertTrue(json.loads(result.text)["result"]["isError"])

    async def test_disk_failure_does_not_kill_worker(self):
        original = self.mirror.sync
        failed = asyncio.Event()

        async def fail_once():
            failed.set()
            raise OSError("private error should not appear in logs")

        self.mirror.sync = fail_once
        await asyncio.wait_for(failed.wait(), 3)
        self.mirror.sync = original
        self.assertEqual((await self.client.get("/health")).status_code, 200)
