"""Synthetic XPAN metadata only. No OAuth files, live requests, or external tools."""
import argparse
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, Mock, patch

import requests

SCRIPTS = Path(__file__).resolve().parents[1] / "bypy-enhanced" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import bdpan_share_prepare as prepare
from bdpan_target import Problem
from bdpan_xpan_share import BASE


def row(path="/sample/报告.txt", fid=9007199254740993, **overrides):
    entry = dict(path=path, server_filename=path.rsplit("/", 1)[1], fs_id=fid,
                 size=4, isdir=0, server_mtime=321, md5="a" * 32)
    entry.update(overrides)
    return entry


class SharePrepareTests(unittest.TestCase):
    def setUp(self):
        self.parser = argparse.ArgumentParser(allow_abbrev=False)
        prepare.add_arguments(self.parser)
        self.account = "9384756201"
        self.target = row()
        self.path = self.target["path"]
        self.rows = {"/sample": [self.target], "/": [row("/other", "456789", size=0)]}
        self.grant = Mock(return_value="synthetic")
        guard = patch.object(requests.Session, "request", side_effect=self.respond)
        self.request = guard.start()
        self.addCleanup(guard.stop)

    def respond(self, method, url, *, params, data, allow_redirects, **kwargs):
        self.assertEqual(method, "GET")
        self.assertIsNone(data)
        self.assertFalse(allow_redirects)
        self.assertEqual(params["access_token"], self.grant.return_value)
        if params["method"] == "uinfo":
            self.assertEqual(url, BASE + "nas")
            data = dict(errno=0, uk=self.account)
        else:
            self.assertEqual((url, params["method"]), (BASE + "file", "list"))
            data = dict(errno=0, list=self.rows[params["dir"]], has_more=0)
        response = MagicMock(status_code=200, content=b"{}")
        response.json.return_value = data
        response.__enter__.return_value = response
        return response

    def invoke(self, *argv):
        return prepare.run(self.parser.parse_args(argv), self.grant)

    def test_two_pass_multiple_files_same_grant_no_share_call(self):
        self.rows["/sample"].extend([row("/sample/unselected", 8), row("/sample/文件", 9)])
        argv = [self.path, "/other", "/sample/文件"]
        preview = self.invoke(*argv)
        self.grant.assert_called_once_with()
        self.assertEqual(self.request.call_count, 3)
        self.assertTrue(preview["requires_confirmation"])
        self.assertFalse(preview["handoff_ready"])
        self.assertNotIn("handoff", preview)
        self.assertEqual([f["size"] for f in preview["files"]], [4, 0, 4])
        encoded = json.dumps(preview)
        for value in (self.account, str(self.target["fs_id"]), "456789", self.target["md5"],
                      "unselected", "synthetic", "fsid_list", "fs_id"):
            self.assertNotIn(value, encoded)
        digest = preview["plan_sha256"]
        result = self.invoke(*argv, "--approved-sha256", digest)
        self.assertEqual(self.grant.call_count, 2)
        self.assertEqual(self.request.call_count, 6)
        for obj in (preview, result):
            self.assertFalse(obj["executed"])
            self.assertFalse(obj["content_verified"])
        self.assertTrue(result["handoff_ready"])
        self.assertTrue(result["requires_confirmation"])
        self.assertNotIn(self.account, json.dumps(result))
        handoff = result["handoff"]
        self.assertEqual(handoff["tool"], "file_sharelink_set")
        self.assertFalse(handoff["callable"])
        self.assertTrue(handoff["requires_same_account_check"])
        self.assertTrue(handoff["requires_separate_random_pwd"])
        expected = f"baidupan-share-account-v1:{digest}:{self.account}".encode("ascii")
        self.assertEqual(handoff["account_check_sha256"], hashlib.sha256(expected).hexdigest())
        self.assertEqual(handoff["fields"],
                         dict(fsid_list_json='["9007199254740993","456789","9"]', period_days=7))
        self.assertTrue({"fsid_list", "pwd", "period"}.isdisjoint(handoff["fields"]))

    def test_invalid_selection_stops_before_credentials(self):
        for argv in (["/"], ["relative"], ["/a/"], ["/a/../b"], ["/a%2fb"], ["/a//b"],
                     ["/a", "/a"], ["/dir/a", "/DIR/b"], ["/abc", "/Ａbc"],
                     ["/abc", "/abc/b"], ["/a", "--approved-sha256", "0"],
                     [f"/f{i}" for i in range(21)]):
            with self.subTest(argv=argv), self.assertRaises(Problem):
                self.invoke(*argv)
        self.grant.assert_not_called()
        self.request.assert_not_called()

    def test_approval_covers_identity_order_target_and_metadata(self):
        digest = self.invoke(self.path)["plan_sha256"]
        flag = ["--approved-sha256", digest]
        for attr, value in (("fs_id", "22"), ("size", 5), ("server_mtime", 322),
                            ("md5", "b"*32), ("local_mtime", 888)):
            with self.subTest(attr=attr), patch.dict(self.target, {attr: value}):
                with self.assertRaisesRegex(Problem, "^share_changed$"):
                    self.invoke(self.path, *flag)
        for argv in ([self.path, "--days", "1"], ["/other"], [self.path, "/other"]):
            with self.assertRaisesRegex(Problem, "^share_changed$"):
                self.invoke(*argv, *flag)
        other = self.invoke(self.path, "/other")["plan_sha256"]
        with self.assertRaisesRegex(Problem, "^share_changed$"):
            self.invoke("/other", self.path, "--approved-sha256", other)
        self.account = "192837"
        with self.assertRaisesRegex(Problem, "^share_changed$"):
            self.invoke(self.path, *flag)

    def test_bad_or_ambiguous_metadata_never_yields_handoff(self):
        digest = self.invoke(self.path)["plan_sha256"]
        for rows in ([], [row(isdir=1)], [row(size=-1)], [row(fid=1.5)],
                     [row(fid="0007")], [row(server_filename="wrong")],
                     [row(server_mtime=None, md5=None)], [row(server_mtime="unknown")],
                     [row("/wrong/报告.txt")], [row(), row("/sample/报告.TXT", 2)],
                     [row(), row("/sample/alias")]):
            self.rows["/sample"] = rows
            with self.subTest(rows=rows), self.assertRaises(Problem):
                self.invoke(self.path, "--approved-sha256", digest)

    def test_auth_errors_do_not_echo_callback_output(self):
        def noisy():
            print("synthetic")
            raise SystemExit("synthetic")
        self.grant.side_effect = noisy
        stream = io.StringIO()
        with redirect_stdout(stream), redirect_stderr(stream):
            with self.assertRaisesRegex(Problem, "^share_authorization_required$"):
                self.invoke(self.path)
        self.assertEqual(stream.getvalue(), "")
        self.request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
