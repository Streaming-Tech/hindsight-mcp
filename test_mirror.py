"""Synthetic acceptance tests. The fake server is deliberately not Hindsight."""

import asyncio
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import httpx
from jsonschema import Draft202012Validator
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from mirror import Hindsight, Mirror

BANKS = {"engineering": "Reusable development knowledge", "example-org": "Organisation findings"}
STAMP = "2026-11-01T09:15:00+00:00"


class FakeHindsight:
    def __init__(self):
        self.online = True
        self.memories = {bank: [] for bank in BANKS}
        self.writes = []
        self.timeout_after_accept = False
        self.fail_page = False
        self.auth_failure = False
        self.operations = {}
        self.processing = False

    def handle(self, request):
        if not self.online:
            raise httpx.ConnectError("offline", request=request)
        if self.auth_failure:
            return httpx.Response(401, json={"error": "sensitive-server-payload"})
        parts = request.url.path.split("/")
        bank = parts[4]
        if "operations" in parts:
            identifier = parts[-1]
            return httpx.Response(
                200,
                json={
                    "operation_id": identifier,
                    "status": self.operations.get(identifier, "not_found"),
                },
            )
        if request.method == "POST" and parts[-1] == "memories":
            body = json.loads(request.content)
            identifier = body["operation_id"]
            if identifier in self.operations:
                return httpx.Response(
                    200, json={"success": True, "async": True, "operation_id": identifier}
                )
            self.operations[identifier] = "processing" if self.processing else "completed"
            item = body["items"][0]
            self.writes.append((bank, body))
            self.memories[bank].append(
                {
                    "id": f"fact-{len(self.writes)}",
                    "text": item["content"],
                    "mentioned_at": item["timestamp"],
                    "document_id": item["document_id"],
                    "metadata": item["metadata"],
                    "occurred_start": "2026-10-01T00:00:00Z",
                }
            )
            if self.timeout_after_accept:
                raise httpx.ReadTimeout("accepted but reply lost", request=request)
            return httpx.Response(
                200, json={"success": True, "async": True, "operation_id": identifier}
            )
        if parts[-1] == "recall":
            query = json.loads(request.content)["query"].casefold()
            return httpx.Response(
                200,
                json={
                    "results": [
                        row for row in self.memories[bank] if query in row["text"].casefold()
                    ]
                },
            )
        offset = int(parse_qs(request.url.query.decode()).get("offset", [0])[0])
        if self.fail_page and offset:
            return httpx.Response(503, json={"error": "upstream unavailable"})
        return httpx.Response(
            200,
            json={
                "items": self.memories[bank][offset : offset + 100],
                "total": len(self.memories[bank]),
            },
        )


class MirrorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.fake = FakeHindsight()
        self.remote = Hindsight(
            "https://synthetic.invalid", "synthetic-key", httpx.MockTransport(self.fake.handle)
        )
        self.addAsyncCleanup(self.remote.client.aclose)
        self.path = Path(self.directory.name) / "state/mirror.sqlite"
        self.mirror = Mirror(self.path, BANKS, self.remote)

    async def test_offline_banks_time_and_reconnection(self):
        self.fake.online = False
        self.mirror.retain("engineering", "Cache survives a restart", STAMP, "one")
        self.mirror.retain("example-org", "Cache belongs to this organisation", STAMP, "two")
        result = await self.mirror.recall("engineering", "cache")
        self.assertEqual([r["text"] for r in result["results"]], ["Cache survives a restart"])
        self.assertEqual(result["mode"], "offline_or_unavailable")
        await self.mirror.sync()
        self.assertEqual(self.mirror.status()["writes"], {"pending": 2})
        self.fake.online = True
        result = await self.mirror.sync()
        self.assertEqual(result["delivered"], 2)
        self.assertEqual([bank for bank, _ in self.fake.writes], ["engineering", "example-org"])
        self.assertEqual(self.fake.writes[0][1]["items"][0]["timestamp"], STAMP)
        await self.mirror.sync()
        self.assertEqual(len(self.fake.writes), 2)
        self.fake.online = False
        result = await self.mirror.recall("engineering", "cache")
        self.assertEqual(len(result["results"]), 1)
        self.assertEqual(result["results"][0]["mentioned_at"], STAMP)
        self.assertEqual(result["results"][0]["source"], "mirror")

    async def test_restart_and_local_retry_identity(self):
        self.mirror.retain("engineering", "Persistence check", STAMP, "stable")
        restarted = Mirror(self.path, BANKS, self.remote)
        restarted.retain("engineering", "Persistence check", STAMP, "stable")
        self.assertEqual(restarted.status()["writes"], {"pending": 1})
        await restarted.sync()
        self.assertEqual(len(self.fake.writes), 1)
        with self.assertRaises(ValueError):
            restarted.retain("example-org", "Changed payload", STAMP, "stable")

    async def test_timeout_after_accept_is_not_blindly_replayed(self):
        self.mirror.retain("engineering", "Delivery outcome is uncertain", STAMP, "uncertain")
        self.fake.timeout_after_accept = True
        result = await self.mirror.sync()
        self.assertEqual(result["writes"], {"uncertain": 1})
        self.assertEqual(len(self.fake.writes), 1)
        restarted = Mirror(self.path, BANKS, self.remote)
        await restarted.sync()
        self.assertEqual(len(self.fake.writes), 1)
        self.assertEqual(restarted.status()["writes"], {"delivered": 1})

    async def test_partial_scan_preserves_previous_snapshot(self):
        self.fake.memories["engineering"] = [{"id": "old", "text": "Old baseline"}]
        await self.mirror.sync()
        self.fake.memories["engineering"] = [
            {"id": str(i), "text": "Replacement"} for i in range(101)
        ]
        self.fake.fail_page = True
        result = await self.mirror.sync()
        self.assertEqual(result["snapshots"]["engineering"]["status"], "preserved")
        self.assertEqual(self.mirror.local_recall("engineering", "baseline", 5)[0]["id"], "old")

    async def test_full_snapshot_updates_deletes_and_bank_id_collisions(self):
        self.fake.memories["engineering"] = [{"id": "shared-id", "text": "Old correction"}]
        self.fake.memories["example-org"] = [{"id": "shared-id", "text": "Organisation correction"}]
        await self.mirror.sync()
        self.fake.memories["engineering"] = [{"id": "shared-id", "text": "New correction"}]
        await self.mirror.sync()
        self.assertEqual(
            self.mirror.local_recall("engineering", "correction", 5)[0]["text"], "New correction"
        )
        self.assertEqual(
            self.mirror.local_recall("example-org", "correction", 5)[0]["text"],
            "Organisation correction",
        )
        self.fake.memories["engineering"] = []
        await self.mirror.sync()
        self.assertEqual(self.mirror.local_recall("engineering", "correction", 5), [])

    async def test_downloaded_other_agent_memory_available_offline(self):
        self.fake.memories["engineering"] = [
            {
                "id": "other-agent",
                "text": "Graph indexing lesson",
                "mentioned_at": STAMP,
                "document_id": "another-workspace",
                "occurred_start": "2026-09-01T10:00:00Z",
            }
        ]
        await self.mirror.sync()
        self.fake.online = False
        results = (await self.mirror.recall("engineering", "indexing"))["results"]
        self.assertEqual(results[0]["id"], "other-agent")
        self.assertEqual(results[0]["occurred_start"], "2026-09-01T10:00:00Z")

    async def test_reviewed_migration_keeps_bank_source_and_original_date(self):
        source = {
            "source_id": 42,
            "bank_id": "example-org",
            "content": "Reviewed migration finding",
            "created_at": STAMP,
            "updated_at": "2026-11-02T00:00:00Z",
        }
        self.mirror.import_reviewed([source])
        self.mirror.import_reviewed([source])
        await self.mirror.sync()
        self.assertEqual(len(self.fake.writes), 1)
        bank, body = self.fake.writes[0]
        self.assertEqual(bank, "example-org")
        self.assertEqual(body["items"][0]["timestamp"], STAMP)
        self.assertEqual(body["items"][0]["metadata"]["source_id"], "42")
        self.assertEqual(body["items"][0]["metadata"]["source_updated_at"], "2026-11-02T00:00:00Z")

    async def test_bad_snapshot_rolls_back(self):
        self.fake.memories["engineering"] = [{"id": "old", "text": "Known baseline"}]
        await self.mirror.sync()
        self.fake.memories["engineering"] = [
            {"id": "bad", "text": "Bad", "mentioned_at": "not-a-date"}
        ]
        result = await self.mirror.sync()
        self.assertEqual(result["snapshots"]["engineering"]["status"], "preserved")
        self.assertEqual(self.mirror.local_recall("engineering", "baseline", 5)[0]["id"], "old")

    async def test_auth_failure_is_reported_without_sensitive_body(self):
        self.mirror.retain("engineering", "Pending authentication", STAMP)
        self.fake.auth_failure = True
        result = await self.mirror.sync()
        self.assertEqual(result["delivery_error"], "http_401")
        self.assertNotIn("sensitive-server-payload", json.dumps(result))
        self.assertNotIn("synthetic-key", json.dumps(result))
        self.assertEqual(result["writes"], {"pending": 1})

    async def test_bounds_unknown_bank_and_offset_time(self):
        with self.assertRaises(ValueError):
            self.mirror.retain("unknown", "Data", STAMP)
        with self.assertRaises(ValueError):
            self.mirror.retain("engineering", "Data", "2026-11-01T09:15:00")
        result = self.mirror.retain("engineering", "Timezone", "2026-11-01T11:15:00+02:00")
        self.assertEqual(result["mentioned_at"], STAMP)
        with self.assertRaises(ValueError):
            await self.mirror.recall("engineering", "x", 500)
        with self.assertRaises(ValueError):
            self.mirror.retain("engineering", "x" * 50001, STAMP)

    async def test_remote_rebinding_rejected(self):
        other = Hindsight("https://different.invalid", "synthetic-key")
        self.addAsyncCleanup(other.client.aclose)
        with self.assertRaises(ValueError):
            Mirror(self.path, BANKS, other)

    async def test_state_permissions(self):
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o700)

    async def test_interrupted_sender_recovers_after_restart(self):
        self.mirror.retain("engineering", "Interrupted sender", STAMP, "stopped")
        with self.mirror.connect() as db:
            db.execute("UPDATE writes SET state='sending'")
        restarted = Mirror(self.path, BANKS, self.remote)
        await restarted.sync()
        self.assertEqual(len(self.fake.writes), 1)
        self.assertEqual(restarted.status()["writes"], {"delivered": 1})

    async def test_accepted_does_not_claim_processing_complete(self):
        self.fake.processing = True
        self.mirror.retain("engineering", "Background processing", STAMP, "processing")
        await self.mirror.sync()
        self.assertEqual(self.mirror.status()["writes"], {"accepted": 1})
        self.assertEqual(len(self.fake.writes), 1)
        for identifier in self.fake.operations:
            self.fake.operations[identifier] = "completed"
        await self.mirror.sync()
        self.assertEqual(self.mirror.status()["writes"], {"delivered": 1})
        self.assertEqual(len(self.fake.writes), 1)

    async def test_concurrent_sync_delivers_once(self):
        self.mirror.retain("engineering", "Concurrent delivery", STAMP)
        entered, release = asyncio.Event(), asyncio.Event()

        async def blocking_send(request):
            if request.method == "POST" and request.url.path.endswith("/memories"):
                entered.set()
                await release.wait()
            return self.fake.handle(request)

        await self.remote.client.aclose()
        self.remote = Hindsight(
            "https://synthetic.invalid", "synthetic-key", httpx.MockTransport(blocking_send)
        )
        self.addAsyncCleanup(self.remote.client.aclose)
        self.mirror.remote = self.remote
        second = Mirror(self.path, BANKS, self.remote)
        first = asyncio.create_task(self.mirror.sync())
        try:
            await asyncio.wait_for(entered.wait(), 3)
            self.assertEqual(await second.sync(), {"status": "busy"})
        finally:
            release.set()
            await first
        self.assertEqual(len(self.fake.writes), 1)

    async def test_requests_match_deployed_132_openapi(self):
        specification = json.loads(Path(__file__).with_name("server-openapi.json").read_text())
        self.assertEqual(specification["info"]["version"], "1.3.2")
        self.mirror.import_reviewed(
            [
                {
                    "source_id": 99,
                    "bank_id": "engineering",
                    "content": "Schema contract example",
                    "created_at": STAMP,
                }
            ]
        )
        await self.mirror.sync()
        validator = Draft202012Validator(
            {
                "$ref": "#/components/schemas/RetainRequest",
                "components": specification["components"],
            }
        )
        validator.validate(self.fake.writes[0][1])
        self.assertTrue(self.fake.writes[0][1]["async"])
        self.assertIn("operation_id", self.fake.writes[0][1])
        Draft202012Validator(
            {
                "$ref": "#/components/schemas/RecallRequest",
                "components": specification["components"],
            }
        ).validate({"query": "example", "budget": "low", "max_tokens": 1000})


class MCPTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_stdio_protocol_and_http_reconnect(self):
        fake = FakeHindsight()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.dispatch()

            def do_POST(self):
                self.dispatch()

            def dispatch(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                request = httpx.Request(self.command, "http://localhost" + self.path, content=body)
                try:
                    response = fake.handle(request)
                except httpx.ConnectError:
                    self.send_response(503)
                    self.end_headers()
                    self.wfile.write(b"{}")
                    return
                self.send_response(response.status_code)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(response.content)

        web = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=web.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as directory:
                parameters = StdioServerParameters(
                    command=sys.executable,
                    args=[str(Path(__file__).with_name("server.py"))],
                    env={
                        **os.environ,
                        "HINDSIGHT_SERVER_URL": f"http://127.0.0.1:{web.server_port}",
                        "HINDSIGHT_API_KEY": "synthetic-key",
                        "MIRROR_BANKS_JSON": json.dumps(BANKS),
                        "MIRROR_STATE_DIR": directory + "/state",
                        "MCP_TRANSPORT": "stdio",
                    },
                )
                async with (
                    stdio_client(parameters) as (read, write),
                    ClientSession(read, write) as client,
                ):
                    await asyncio.wait_for(client.initialize(), 10)
                    tools = await client.list_tools()
                    self.assertEqual(
                        {tool.name for tool in tools.tools},
                        {"list_banks", "retain", "recall", "status", "sync"},
                    )
                    fake.online = False
                    retained = await client.call_tool(
                        "retain",
                        {
                            "bank_id": "engineering",
                            "content": "Portable library memory",
                            "timestamp": STAMP,
                            "operation_id": "mcp-test",
                        },
                    )
                    self.assertFalse(retained.isError)
                    recalled = await client.call_tool(
                        "recall", {"bank_id": "engineering", "query": "portable"}
                    )
                    self.assertIn("Portable library memory", recalled.content[0].text)
                    self.assertIn("local_keyword", recalled.content[0].text)
                    fake.online = True
                    synced = await client.call_tool("sync", {})
                    self.assertFalse(synced.isError)
                    self.assertEqual(len(fake.writes), 1)
                    self.assertEqual(fake.writes[0][1]["items"][0]["timestamp"], STAMP)
                    invalid = await client.call_tool(
                        "retain",
                        {"bank_id": "unknown", "content": "No permission", "timestamp": STAMP},
                    )
                    self.assertTrue(invalid.isError)
        finally:
            web.shutdown()
            web.server_close()
            thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
