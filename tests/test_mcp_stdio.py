"""Exercise the actual stdio transport with an isolated SDK client and no credentials."""
from contextlib import asynccontextmanager
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest

SDK = importlib.util.find_spec("mcp") is not None
if SDK:
    import anyio
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

SERVER = Path(__file__).resolve().parents[1] / "bypy-enhanced/scripts/bdpan_mcp.py"
CAPABILITIES = "baidupan_capabilities"
CANARY = "private-fixture-do-not-reflect"


@unittest.skipUnless(SDK, "Optional MCP SDK. Install requirements.mcp.txt")
class StdioTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.local = self.home / "data"
        self.local.mkdir()

    @asynccontextmanager
    async def connect(self, *options, script=SERVER):
        params = StdioServerParameters(
            command=sys.executable,
            args=["-I", "-B", "-X", "utf8", str(script), *options],
            env=dict(HOME=str(self.home), USERPROFILE=str(self.home),
                     BYPY_TOKEN_FILE=str(self.home / "absent"), BDPAN_STATE_KEY_FILE=""),
            cwd=str(self.home))
        with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as errlog:
            with anyio.fail_after(45):
                async with stdio_client(params, errlog=errlog) as streams:
                    async with ClientSession(*streams) as session:
                        hello = await session.initialize()
                        self.assertEqual(hello.serverInfo.name, "baidupan")
                        self.assertEqual(hello.serverInfo.version,
                                         (SERVER.parents[2] / "VERSION").read_text("utf-8").strip())
                        self.assertIsNotNone(hello.capabilities.tools)
                        yield session
            errlog.seek(0)
            self.assertNotIn(CANARY, errlog.read())

    def check_response(self, reply, success):
        self.assertEqual(reply.isError, not success)
        self.assertEqual(len(reply.content), 1)
        self.assertEqual(reply.content[0].type, "text")
        self.assertNotIn(CANARY, reply.model_dump_json())
        self.assertEqual(json.loads(reply.content[0].text), reply.structuredContent)
        self.assertIs(reply.structuredContent["ok"], success)
        return reply.structuredContent

    def test_project_plan_over_stdio_without_account_or_state_key(self):
        async def run():
            source = self.local / "demo"
            (source / "nested" / "empty").mkdir(parents=True)
            (source / "nested" / "sample.txt").write_bytes(b"abc")
            jobs = self.home / "jobs"
            async with self.connect("--jobs-dir", str(jobs), "--local-root", str(self.local),
                                    "--cloud-root", "/scope", "--allow-projects",
                                    "--allow-upload", "--allow-download", "--queue-only") as client:
                tools = {t.name for t in (await client.list_tools()).tools}
                self.assertTrue({"baidupan_job_project_plan", "baidupan_job_project_start",
                                 "baidupan_job_project_readback"} <= tools)
                reply = await client.call_tool("baidupan_job_project_plan",
                                               dict(local=str(source), remote="/scope/demo"))
                data = self.check_response(reply, True)["data"]
                self.assertEqual((data["directories"], data["bytes"], data["files"]), (2, 3, 1))
                self.assertFalse(jobs.exists())
        anyio.run(run)

    def test_offline_discovery_invocation_redaction_and_session_reuse(self):
        async def run():
            async with self.connect() as client:
                catalog = await client.list_tools()
                self.assertEqual([tool.name for tool in catalog.tools], [CAPABILITIES])
                self.assertFalse(catalog.tools[0].inputSchema["additionalProperties"])
                for name, arguments, code in (
                    (CANARY, {}, "unknown_tool"),
                    (CAPABILITIES, {"schemas": CANARY}, "invalid_arguments"),
                    (CAPABILITIES, {CANARY: True}, "invalid_arguments"),
                    (CAPABILITIES, {CANARY: "x" * 65537}, "invalid_arguments"),
                    ("baidupan_job_start", {}, "unknown_tool"),
                ):
                    reply = self.check_response(await client.call_tool(name, arguments), False)
                    self.assertEqual(reply["code"], code)
                info = self.check_response(await client.call_tool(CAPABILITIES, {"schemas": True}), True)
                self.assertEqual(info["data"]["mcp_tools"], [CAPABILITIES])
                self.assertFalse(info["data"]["account_checked"])
        anyio.run(run)

    def test_scoped_catalog_and_call_outside_scope(self):
        async def run():
            async with self.connect("--cloud-root", "/samples", "--local-root", str(self.local)) as client:
                tools = {tool.name for tool in (await client.list_tools()).tools}
                self.assertIn("baidupan_search_text", tools)
                self.assertIn("baidupan_sync_plan", tools)
                self.assertNotIn("baidupan_job_start", tools)
                self.assertNotIn("baidupan_verify_readback", tools)
                self.check_response(await client.call_tool("baidupan_search_text", {
                    "remote_root": "/samples-other", "keyword": CANARY}), False)
                self.check_response(await client.call_tool(CAPABILITIES, {}), True)
        anyio.run(run)

    def test_worker_failure_cannot_print_or_reflect_sensitive_data(self):
        # Copy only the transport and inject a dispatcher that deliberately
        # emits both kinds of diagnostics and then aborts a single call.
        script = self.home / SERVER.name
        script.write_bytes(SERVER.read_bytes())
        version = (SERVER.parents[2] / "VERSION").read_text("utf-8").strip()
        (self.home / "bdpan_extensions.py").write_text(f"VERSION = {version!r}", encoding="utf-8")
        (self.home / "bdpan_tools.py").write_text("""
import sys
def add_arguments(parser):
    pass
class Gateway:
    def __init__(self, args):
        self.calls = 0
    def tools(self):
        return [dict(name="probe", description="fixture", inputSchema={"type": "object"})]
    def call(self, name, arguments):
        self.calls += 1
        if self.calls == 1:
            print(arguments, flush=True)
            print(arguments, file=sys.stderr, flush=True)
            raise RuntimeError(str(arguments))
        return dict(ok=True, status="complete")
""", encoding="utf-8")

        async def run():
            async with self.connect(script=script) as client:
                reply = await client.call_tool("probe", {"value": CANARY})
                self.assertEqual(self.check_response(reply, False)["code"], "tool_failed")
                self.check_response(await client.call_tool("probe", {}), True)
        anyio.run(run)
