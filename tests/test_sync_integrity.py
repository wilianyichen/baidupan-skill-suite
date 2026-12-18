"""Offline regression tests. No live identity or files outside a temp dir."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "baidupan-sync/scripts"))
import bdpan_sync as sync


def digest(data):
    return hashlib.sha256(data).hexdigest()


def row(name, size=4, ident=1, stamp=0, md5=None):
    return dict(path="/test/" + name, fs_id=ident, size=size, isdir=0,
                server_mtime=stamp, local_mtime=stamp, md5=md5)


class SyncTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.file = self.root / "data.txt"
        self.file.write_bytes(b"left")
        self.stamp = int(self.file.stat().st_mtime)
        self.client = Mock()
        self.client.list_files.return_value = [row("data.txt", stamp=self.stamp)]
        for name, val in (("load_access_token", Mock(return_value="dummy")),
                          ("Client", Mock(return_value=self.client)),
                          ("remote_digest", Mock(return_value=digest(b"left")))):
            p = patch.object(sync, name, val)
            p.start()
            self.addCleanup(p.stop)

    def plan(self, *flags, down=False):
        args = ["plan-down", "/test", str(self.root)] if down else ["plan-up", str(self.root), "/test"]
        return sync.collect_plan(sync.build_parser().parse_args([*args, *flags]))

    def test_equal_time_and_size_cannot_hide_change(self):
        sync.remote_digest.return_value = digest(b"rift")
        for down in (True, False):
            actions = self.plan(down=down)["actions"]
            self.assertEqual(actions["conflict_content"][0]["reason"], "different_sha256")
            self.assertFalse(actions["skip"])

    def test_identical_bytes_ignore_time_and_opaque_md5(self):
        for delta in (-86400, 0, 1, 2, 86400):
            for field, kind in ((None, "missing"), ("z"*32, "nonstandard"), ("a"*32, "hex_unverified")):
                with self.subTest(delta=delta, kind=kind):
                    self.client.list_files.return_value = [row("data.txt", stamp=self.stamp+delta, md5=field)]
                    a = self.plan()["actions"]["skip"][0]
                    self.assertEqual(a["remote_md5_kind"], kind)
                    self.assertEqual(a["local_sha256"], a["remote_sha256"])

    def test_hex_md5_matches_local_but_different_bytes(self):
        self.client.list_files.return_value[0]["md5"] = hashlib.md5(b"left").hexdigest()
        sync.remote_digest.return_value = digest(b"rift")
        self.assertEqual(len(self.plan()["actions"]["conflict_content"]), 1)

    def test_length_disagreement_requires_no_download(self):
        self.client.list_files.return_value[0]["size"] = 9
        self.assertEqual(self.plan()["actions"]["conflict_content"][0]["reason"], "different_size")
        sync.remote_digest.assert_not_called()

    def test_empty_file_still_needs_stream(self):
        self.file.write_bytes(b"")
        self.client.list_files.return_value[0]["size"] = 0
        sync.remote_digest.return_value = digest(b"")
        self.assertEqual(len(self.plan()["actions"]["skip"]), 1)
        sync.remote_digest.assert_called_once()

    def test_budget_never_marks_equal(self):
        for options in (("--metadata-only",), ("--max-verify-files", "0"), ("--max-verify-bytes", "3")):
            plan = self.plan(*options)
            self.assertEqual(len(plan["actions"]["unverified"]), 1)
            self.assertEqual(plan["verification"]["attempted_files"], 0)
        sync.remote_digest.assert_not_called()

    def test_total_budget_and_filter(self):
        (self.root / "extra.txt").write_bytes(b"left")
        self.client.list_files.return_value.append(row("extra.txt", ident=2))
        p = self.plan("--max-verify-bytes", "7")
        self.assertEqual(p["verification"]["verified_bytes"], 4)
        self.assertEqual(len(p["actions"]["unverified"]), 1)
        p = self.plan("--include", "*.txt", "--exclude", "data*")
        self.assertEqual(p["actions"]["skip"][0]["relative_path"], "extra.txt")

    def test_transport_failure_does_not_leak_or_retry_other_files(self):
        (self.root / "extra.txt").write_bytes(b"left")
        self.client.list_files.return_value.append(row("extra.txt", ident=2))
        sync.remote_digest.side_effect = sync.requests.Timeout("do-not-display")
        p = self.plan()
        self.assertEqual([x["reason"] for x in p["actions"]["unverified"]],
                         ["read_error", "previous_read_error"])
        self.assertNotIn("do-not-display", json.dumps(p))
        sync.remote_digest.assert_called_once()

    def test_remote_changed_invalidates_planning(self):
        self.client.list_files.side_effect = [[row("data.txt")], [row("data.txt", ident=5)]]
        with self.assertRaises(RuntimeError):
            self.plan()

    def test_local_changed_invalidates_planning(self):
        def change(*args):
            self.file.write_bytes(b"changed")
            return digest(b"left")
        sync.remote_digest.side_effect = change
        with self.assertRaises(RuntimeError):
            self.plan()

    def test_unsafe_entries_rejected(self):
        for bad in ("../local", "dir/other", "NUL.txt", "x:y", "name.", "DATA.txt", "x\nz"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.client.list_files.return_value = [row(bad)]
                self.plan()

    def test_file_directory_conflict_even_when_filtered(self):
        self.client.list_files.side_effect = [[dict(path="/test/data.txt", isdir=1)], []]
        with self.assertRaises(ValueError):
            self.plan("--exclude", "*.txt")

    def test_existing_manifest_survives(self):
        with self.assertRaises(FileExistsError):
            sync.maybe_write_manifest({}, str(self.file))
        self.assertEqual(self.file.read_bytes(), b"left")

    def test_command_suggestions_never_replace_or_delete(self):
        self.client.list_files.return_value.append(row("other", ident=2))
        (self.root / "fresh").write_bytes(b"new")
        sync.remote_digest.return_value = digest(b"rift")
        for down in (False, True):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                sync.print_commands(self.plan("--delete-extra", down=down))
            self.assertEqual(len(out.getvalue().splitlines()), 1)
            self.assertIn("other" if down else "fresh", out.getvalue())
            self.assertNotIn("data.txt", out.getvalue())
            self.assertNotIn("delete", out.getvalue())

    def test_cli_redacts_network_exception(self):
        err = io.StringIO()
        self.client.list_files.side_effect = sync.requests.Timeout("do-not-display")
        with patch.object(sys, "argv", ["sync", "plan-up", str(self.root), "/test"]), contextlib.redirect_stderr(err):
            self.assertEqual(sync.main(), 1)
        self.assertNotIn("do-not-display", err.getvalue())
