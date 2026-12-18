"""Exercise actual platform encryption with disposable local data and no network."""
import base64
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

SCRIPTS = Path(__file__).resolve().parents[1] / "bypy-enhanced" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import bdpan_extensions as extensions
import bdpan_protection as protection
import bdpan_receive as receive
import bdpan_resume_upload as upload
from bdpan_download import DownloadError

LINUX = sys.platform == "linux"


@unittest.skipUnless(LINUX or os.name == "nt", "No supported state provider")
class ProtectedState(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()
        self.path = self.base / "journal.json"
        self.key = self.base / "private" / "state.key"
        self.key.parent.mkdir(mode=0o700)
        self.key.write_bytes(secrets.token_bytes(32))
        if LINUX:
            self.key.chmod(0o600)
        env = patch.dict(os.environ, {protection.KEY_ENV: str(self.key)})
        env.start()
        self.addCleanup(env.stop)
        guard = patch.object(requests.Session, "request", side_effect=AssertionError("network"))
        network = guard.start()
        self.addCleanup(guard.stop)
        self.addCleanup(network.assert_not_called)

    def test_local_report_and_cross_purpose_rejection(self):
        report = extensions.report()
        self.assertEqual(report["state_backend"], "linux-aesgcm" if LINUX else "windows-dpapi")
        self.assertTrue(report["state_ready"], report["state_reason"])
        self.assertTrue(report["resume_upload_ready_local"] and report["receive_ready_local"])
        self.assertEqual(report["windows_dpapi"], not LINUX)
        self.assertFalse(report["account_checked"])
        self.assertNotIn(str(self.key), json.dumps(report))
        scope = protection.StateProtector(receive.LABEL, self.path)
        marker = secrets.token_bytes(32)
        first = scope.seal(marker)
        self.assertNotEqual(first, scope.seal(marker))
        self.assertEqual(scope.open(first), marker)
        other = protection.StateProtector(upload.LABEL, self.path)
        with self.assertRaisesRegex(protection.StateError, "state_authentication_failed"):
            other.open(first)
        damaged = bytearray(base64.b64decode(first))
        damaged[-1] ^= 1
        with self.assertRaisesRegex(protection.StateError, "state_authentication_failed"):
            scope.open(base64.b64encode(damaged))

    def test_receive_lock_encrypted_restart_and_no_replay(self):
        marker = secrets.token_hex(20)
        with receive.journal(self.path) as (job, save):
            save("planned", mode=receive.MODE, shorturl=marker)
            self.assertNotIn(marker, self.path.read_text("utf-8"))
            with self.assertRaises(DownloadError):
                with receive.journal(self.path):
                    self.fail("concurrent reader entered journal")
        # Reopen the same journal in a fresh process, like a crash recovery.
        child = subprocess.run([sys.executable, "-I", "-B", str(Path(__file__).resolve()),
                                "--reopen", str(self.path)], capture_output=True, timeout=30)
        self.assertEqual(child.returncode, 0)
        self.assertEqual(child.stdout, hashlib.sha256(marker.encode()).hexdigest().encode())
        with receive.journal(self.path) as (job, save):
            self.assertEqual(job["phase"], "submitting")
            auth = Mock()
            with self.assertRaisesRegex(receive.Problem, "do_not_resubmit"):
                receive.submit(job, save, auth, "unused")
            auth.assert_not_called()

    def test_receive_cli_roundtrip_and_replay_guard(self):
        marker = secrets.token_hex(20)
        persisted = []
        cloud = Mock(shorturl=marker, owner="2", share_id="3")
        cloud.identity.return_value = "1"
        cloud.entries.return_value = [
            dict(path="/note", server_filename="note", fs_id="4", size=12, isdir=0)]
        cloud.list_files.side_effect = lambda directory: (
            [dict(path="/sandbox", server_filename="sandbox", fs_id=5, size=0, isdir=1)]
            if directory == "/" else persisted)

        def submit(target, keys):
            self.assertEqual((target, keys), ("/sandbox", ["4"]))
            self.assertEqual(json.loads(self.path.read_bytes())["phase"], "submitting")
            persisted.append(dict(path="/sandbox/note", server_filename="note",
                                  fs_id=6, size=12, isdir=0))
            return {"errno": 0, "extra": {"list": [
                {"to": "/sandbox/note", "from_fs_id": "4", "to_fs_id": "6"}]}}

        def invoke(action, *options, expected=0):
            out, err = io.StringIO(), io.StringIO()
            argv = ["receive", action, "--state", str(self.path), *options]
            with redirect_stdout(out), redirect_stderr(err):
                rc = receive.cli(argv, None, lambda: "x")
            self.assertEqual(rc, expected)
            self.assertNotIn(marker, out.getvalue() + err.getvalue() + self.path.read_text("utf-8"))
            return json.loads(err.getvalue() if expected else out.getvalue())

        cloud.submit.side_effect = submit
        with patch.object(receive, "Client", return_value=cloud), \
                patch.object(receive, "read_link", return_value=(marker, "")):
            result = invoke("plan", "--target", "/sandbox", "--all")
            self.assertEqual(result["writes"], 0)
            approval = result["approval"]
            self.assertEqual(invoke("submit", "--approve", approval)["status"], "submitted")
            self.assertEqual(invoke("submit", "--approve", approval, expected=1)["error"],
                             "do_not_resubmit")
            checked = invoke("check")
            self.assertTrue(checked["accepted"])
            self.assertFalse(checked["sha256_verified"])
            self.assertEqual(invoke("status"), checked)
        cloud.submit.assert_called_once()

    def test_interrupted_upload_reuses_protected_session_and_skips_acknowledged_part(self):
        source = self.base / "sample"
        source.write_bytes(b"abcdef")
        destination = "/sandbox/sample"
        marker = secrets.token_hex(20)
        calls = []
        rows = []

        def post(client, method, token, body, chunk=None):
            calls.append((method, body.get("partseq")))
            if method == "precreate":
                return {"uploadid": marker}
            self.assertEqual(body["uploadid"], marker)
            if method == "upload":
                if len(calls) == 3:
                    raise InterruptedError
                return {"md5": hashlib.md5(chunk).hexdigest()}
            self.assertEqual(method, "create")
            rows.append(dict(path=body["path"], fs_id=7, size=6, isdir=0))
            return rows[0]

        def move(stage, dest, token):
            self.assertEqual(rows[0]["path"], stage)
            rows[0]["path"] = dest
            return {"status": "moved"}

        def send():
            return upload.send(source, destination, lambda _: list(rows), lambda: "x", self.path)

        with patch.object(upload, "PART", 3), patch.object(upload, "_post", post), \
                patch.object(upload, "_move", move), redirect_stderr(io.StringIO()):
            with self.assertRaises(InterruptedError):
                send()
            data = self.path.read_text("utf-8")
            self.assertNotIn(marker, data)
            self.assertEqual(json.loads(data)["committed"], 3)
            result = send()
            self.assertEqual((result["resumed_from"], result["transferred"]), (3, 3))
            self.assertFalse(result["content_verified"])
            self.assertEqual(send()["transferred"], 0)
        self.assertEqual(calls, [("precreate", None), ("upload", "0"), ("upload", "1"),
                                 ("upload", "1"), ("create", None)])

    @unittest.skipUnless(os.name == "nt", "Legacy Windows DPAPI format")
    def test_windows_existing_dpapi_records_both_directions(self):
        import win32crypt
        for label in (upload.LABEL, receive.LABEL):
            old = win32crypt.CryptProtectData(b"legacy", label, None, None, None, 1)
            scope = protection.StateProtector(label, self.path)
            self.assertEqual(scope.open(base64.b64encode(old)), b"legacy")
            fresh = base64.b64decode(scope.seal(b"fresh"))
            self.assertEqual(win32crypt.CryptUnprotectData(fresh, None, None, None, 1),
                             (label, b"fresh"))

    @unittest.skipUnless(LINUX, "Linux key policy")
    def test_missing_key_fails_before_any_lock_source_token_or_network(self):
        del os.environ[protection.KEY_ENV]
        self.assertEqual(extensions.report()["state_reason"], "key_not_configured")
        forbidden = Mock(side_effect=AssertionError("unexpected credential or listing request"))
        with self.assertRaisesRegex(protection.StateError, "key_not_configured"):
            upload.send(self.base / "unused", "/sandbox/sample", forbidden, forbidden, self.path)
        with redirect_stderr(io.StringIO()) as errors:
            code = receive.cli(["receive", "plan", "--state", str(self.path), "--all",
                                "--target", "/sandbox"], forbidden, forbidden)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(errors.getvalue())["error"], "key_not_configured")
        forbidden.assert_not_called()
        self.assertEqual(list(self.base.iterdir()), [self.key.parent])

    @unittest.skipUnless(LINUX, "Linux key policy")
    def test_linux_rejects_unsafe_key_paths_modes_and_lengths(self):
        def rejected(path, reason="key_file_unsafe"):
            with patch.dict(os.environ, {protection.KEY_ENV: str(path)}):
                report = extensions.report()
                self.assertEqual(report["state_reason"], reason)
                self.assertFalse(report["receive_ready_local"] or report["resume_upload_ready_local"])
                self.assertNotIn(str(self.base), json.dumps(report))

        rejected("state.key")
        with patch.object(os, "geteuid", return_value=os.geteuid() + 1):
            rejected(self.key)
        alias = self.base / "alias"
        alias.symlink_to(self.key.parent, target_is_directory=True)
        rejected(alias / self.key.name)
        symlink = self.key.with_name("symlink")
        symlink.symlink_to(self.key)
        rejected(symlink)
        link = self.key.with_name("linked")
        os.link(self.key, link)
        rejected(self.key)
        link.unlink()
        self.key.chmod(0o640)
        rejected(self.key)
        self.key.chmod(0o600)
        self.key.parent.chmod(0o755)
        rejected(self.key)
        self.key.parent.chmod(0o700)
        git = self.base / ".git"
        git.touch()
        rejected(self.key)
        git.unlink()
        self.key.write_bytes(secrets.token_bytes(31))
        rejected(self.key, "key_size_invalid")
        self.key.write_bytes(secrets.token_bytes(33))
        rejected(self.key, "key_size_invalid")
        self.key.write_bytes(secrets.token_bytes(32))
        self.key.chmod(0o400)
        self.assertTrue(extensions.report()["state_ready"])
        with self.assertRaisesRegex(protection.StateError, "key_file_unsafe"):
            upload.send(self.key, "/sandbox/sample", Mock(), Mock(), self.path)

    @unittest.skipUnless(LINUX, "Linux key policy")
    def test_linux_wrong_key_or_changed_absolute_path_fails_closed(self):
        with receive.journal(self.path) as (_, save):
            save("planned", shorturl=secrets.token_hex(20))
        data = self.path.read_bytes()
        copied = self.base / "copy.json"
        copied.write_bytes(data)
        for path in (copied, self.path):
            if path == self.path:
                self.key.write_bytes(secrets.token_bytes(32))
            with self.assertRaisesRegex(protection.StateError, "state_authentication_failed"):
                with receive.journal(path):
                    self.fail("untrusted state accepted")
            self.assertEqual(path.read_bytes(), data)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--reopen":
        with receive.journal(Path(sys.argv[2])) as (job, save):
            digest = hashlib.sha256(job["shorturl"].encode()).hexdigest()
            save("submitting", shorturl=None)
            sys.stdout.write(digest)
    else:
        unittest.main()
