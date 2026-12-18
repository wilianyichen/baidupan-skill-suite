"""Integration contract: no cloud requests and no personal credential resolution."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bypy-enhanced/scripts"))
sys.path.insert(0, str(ROOT / "baidupan-sync/scripts"))
import bdpan_agent as agent
import bdpan_extensions as ext
import bdpan_receive as receive
import bdpan_sync as sync


class AgentContract(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.credential = Mock(return_value="synthetic")
        guard = patch.object(requests.Session, "request", side_effect=AssertionError)
        network = guard.start()
        self.addCleanup(guard.stop)
        self.addCleanup(network.assert_not_called)
        cli = patch.object(sync, "Client")
        self.client = cli.start().return_value
        self.addCleanup(cli.stop)
        self.client.list_files.return_value = []
        self.local = self.root / "示例.txt"
        self.local.write_bytes(b"left")
        self.row = dict(path="/scope/示例.txt", fs_id=13, isdir=0, size=4,
                        server_mtime=int(self.local.stat().st_mtime))

    def call(self, *argv, expected=0):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stderr(stderr), redirect_stdout(stdout):
            rc = ext.main(["agent", *map(str, argv)], None, self.credential)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(len(stdout.getvalue().splitlines()), 1)
        self.assertNotIn("sensitive-example", stdout.getvalue())
        self.assertNotIn(self.root.name, stdout.getvalue())
        out = json.loads(stdout.getvalue())
        self.assertEqual(out["schema"], agent.SCHEMA)
        self.assertEqual(out["cloud_writes"], 0)
        self.assertEqual(out["ok"], expected == 0)
        self.assertEqual(rc, expected, out["code"])
        return out

    def plan(self, *extra, direction="up", expected=0):
        return self.call("sync-plan", direction, self.root, "/scope", *extra, expected=expected)

    def test_discovery_and_untrusted_cli_inputs(self):
        data = self.call("capabilities")["data"]
        self.assertEqual(set(data["operations"]), set(agent.OPERATIONS))
        self.assertFalse(data["account_checked"])
        self.assertFalse(data["publishes_links"])
        self.assertEqual(self.call("sensitive-example", expected=2)["operation"], None)
        self.call("sync-plan", "--sensitive-example", expected=2)
        self.call("sync-plan", "up", self.root, "/", expected=2)
        self.call("search-text", "/", "sensitive-example", expected=1)
        self.call("share-prepare", "/", expected=1)
        self.credential.assert_not_called()

    def request(self, raw, expected=0):
        with patch.object(sys, "stdin", Mock(buffer=io.BytesIO(raw))):
            return self.call("request", expected=expected)

    def test_tool_schema_and_stdin_use_same_rules(self):
        tools = self.call("capabilities", "--schemas")["data"]["operations"]
        for name, tool in tools.items():
            self.assertFalse(tool["inputSchema"]["additionalProperties"], name)
        schema = tools["sync-plan"]["inputSchema"]
        self.assertEqual(schema["required"], ["direction", "local_root", "remote_root"])
        self.assertEqual(schema["properties"]["max_verify_files"]["default"], 100)
        self.assertEqual(tools["share-prepare"]["inputSchema"]["properties"]["paths"]["type"], "array")
        def request(op, **args):
            return self.request(json.dumps(dict(schema=agent.SCHEMA, operation=op,
                                                arguments=args)).encode())
        self.client.list_files.return_value = [self.row]
        out = request("sync-plan", direction="up", local_root=str(self.root),
                      remote_root="/scope", metadata_only=True, include=["*.txt"])
        self.assertEqual(out, self.plan("--metadata-only", "--include", "*.txt"))
        with patch("bdpan_text_search.run", return_value={"complete": True}) as run:
            request("search-text", remote_root="/scope", keyword="--recursive")
            args = run.call_args.args[0]
            self.assertEqual(args.keyword, "--recursive")
            self.assertFalse(args.recursive)

    def test_reject_unknown_keys_duplicate_keys_wrong_types_and_oversize(self):
        header = b'{"schema":"baidupan.agent.v1","operation":"capabilities","arguments":'
        for raw in (header+b'{"schemas":1}}', header+b'{"schemas":true,"schemas":false}}',
                    header+b'{"sensitive-example":0}}', header+b'{}}{}', b'x'*65537, b'\xff',
                    header.replace(b"capabilities", b"request")+b'{}}',
                    header.replace(b"capabilities", b"upload")+b'{}}',
                    header.replace(b"v1", b"v9")+b'{}}',
                    header.replace(b"capabilities", b"sync-plan")+b'{}}'):
            self.assertEqual(self.request(raw, expected=2)["code"], "invalid_arguments")
        self.credential.assert_not_called()

    def test_sensitive_filenames_are_not_reflected(self):
        self.client.list_files.return_value = [dict(self.row, path="/scope/synthetic-sensitive-example")]
        self.assertEqual(self.plan(direction="down", expected=1)["code"], "sensitive_path")

    def test_errors_cannot_escape_from_legacy_helpers(self):
        def missing():
            print("sensitive-example")
            print("sensitive-example", file=sys.stderr)
            raise SystemExit(1)
        self.credential.side_effect = missing
        for cmd in (("sync-plan", "up", self.root, "/scope"), ("search-text", "/scope", "x"),
                    ("share-prepare", "/scope/item")):
            self.assertEqual(self.call(*cmd, expected=1)["code"], "authorization_required")

    def test_no_executable_transfer_and_source_direction(self):
        out = self.plan()
        self.assertEqual(out["next_action"], "review_new_files")
        self.assertTrue(out["requires_confirmation"])
        self.assertEqual(out["data"]["items"][0]["relative_path"], self.local.name)
        self.assertEqual(self.plan(direction="down")["code"], "no_source_files")
        self.client.list_files.return_value = [dict(self.row, path="/scope/other.txt")]
        self.assertEqual(self.plan(direction="down")["data"]["counts"]["download_new"], 1)

    def test_identical_timestamps_never_hide_different_content(self):
        self.client.list_files.return_value = [self.row]
        for body, code in ((b"left", "source_files_match"), (b"rift", "content_conflict")):
            with patch.object(sync, "remote_digest", return_value=hashlib.sha256(body).hexdigest()):
                for direction in ("up", "down"):
                    out = self.plan("--limit", 0, direction=direction)
                    self.assertEqual(out["code"], code)
                    self.assertEqual(out["requires_confirmation"], body != b"left")
                    self.assertEqual(out["data"]["items"], [])
                    self.assertTrue(out["data"]["items_truncated"])
        with patch.object(sync, "remote_digest", side_effect=OSError("sensitive-example")):
            for options, code in ((("--metadata-only",), "metadata_only"),
                                  (("--max-verify-files", 0), "readback_budget"), ((), "read_failed")):
                out = self.plan(*options)
                self.assertEqual((out["status"], out["code"]), ("partial", code))
                self.assertFalse(out["retryable"])

    def test_conflicts_before_additions_and_no_partial_inventory(self):
        self.client.list_files.return_value = [dict(self.row, size=3)]
        (self.root / "a").write_bytes(b"other")
        out = self.plan("--limit", 1)
        self.assertEqual(out["data"]["items"][0]["action"], "conflict_content")
        self.assertTrue(out["data"]["items_truncated"])
        self.assertEqual(self.plan("--max-entries", 1, expected=1)["code"], "inventory_budget")
        self.client.list_files.side_effect = [[], [self.row]]
        out = self.plan(expected=1)
        self.assertEqual(out["code"], "snapshot_changed")
        self.assertTrue(out["retryable"])

    def test_receipt_classification_never_calls_submit(self):
        path = self.root / "receipt.json"
        def query(**kwargs):
            return self.call("receive-status", "--state", path, **kwargs)
        self.assertTrue(query(expected=1)["data"]["no_resubmit"])
        self.assertFalse(path.exists())
        path.touch()
        with patch.object(receive, "journal") as journal, patch.object(receive, "submit") as submit:
            for phase in ("planned", "submitting", "submitted", "unconfirmed", "pending", "verified"):
                job = dict(phase=phase, mode=receive.MODE, approval="sensitive-example", protected=False,
                           plan=dict(target="/sensitive-example", tops=["x"], expected={"x": 4}))
                journal.return_value.__enter__.return_value = (job, None)
                result = query()
                self.assertEqual(result["data"]["no_resubmit"], phase != "planned")
                self.assertFalse(result["data"]["sha256_verified"])
                if phase == "verified":
                    self.assertEqual(result["code"], "recorded_metadata_only")
                elif phase != "planned":
                    self.assertEqual(result["next_action"], "receive_check")
                self.assertFalse(result["retryable"])
            submit.assert_not_called()
        self.credential.assert_not_called()

    def test_search_scope_and_handoff_do_not_grant_publish_permission(self):
        with patch("bdpan_text_search.run", return_value={"complete": False, "matches": []}):
            search = self.call("search-text", "/scope", "sensitive-example")
            self.assertEqual(search["status"], "partial")
        with patch("bdpan_share_prepare.run", return_value={"handoff_ready": True, "executed": False}):
            out = self.call("share-prepare", "/scope/item")
            self.assertTrue(out["requires_confirmation"])
            self.assertFalse(out["data"]["executed"])

    def test_readback_requires_new_output_and_summarizes_only(self):
        args = ("verify-readback", "/scope", self.root, "--sha256-manifest", self.root / "manifest")
        out = self.call(*args, expected=1)
        self.assertFalse(out["data"]["sha256_verified"])
        self.assertFalse(out["retryable"])
        receipt = dict(files=1, bytes=4, directories=0, sha256_verified=True, selected_only=True,
                       directory_manifest_verified=False, entries=["sensitive-example"])
        with patch("bdpan_verify_readback.verify", return_value=receipt):
            data = self.call(*args)["data"]
            self.assertTrue(data["sha256_verified"])
            self.assertTrue(data["selected_only"])
            self.assertNotIn("entries", data)
