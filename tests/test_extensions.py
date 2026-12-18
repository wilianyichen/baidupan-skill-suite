"""Offline regression tests for the portable XPAN command set.

Network, private journals and token sources are replaced by local doubles.
"""
import hashlib
import io
import json
import os
import secrets
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import requests

SCRIPTS = Path(__file__).resolve().parents[1] / "bypy-enhanced" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import bdpan_download as download
import bdpan_extensions as extensions
from bdpan_protection import StateError
import bdpan_receive as receive
import bdpan_resume_download as resume
import bdpan_resume_upload as upload
from bdpan_arrival import ArrivalError
from bdpan_target import Problem, Target, validate_destination
from bdpan_xpan_share import Client


def row(path, fid=7, size=6, directory=False):
    return dict(path=path, server_filename=path.split("/")[-1],
                fs_id=fid, size=0 if directory else size, isdir=int(directory))


class OfflineCase(unittest.TestCase):
    def setUp(self):
        guard = patch.object(requests.Session, "request", side_effect=AssertionError("network"))
        self.network = guard.start()
        self.addCleanup(guard.stop)
        self.addCleanup(self.network.assert_not_called)
        self.listing = Mock(side_effect=AssertionError("unexpected listing"))
        self.credential = Mock(side_effect=AssertionError("unexpected credential request"))

    def invoke(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = extensions.main(list(argv), self.listing, self.credential)
        return code, out.getvalue(), err.getvalue()

    def temp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Path(directory.name).resolve()


class CommandTests(OfflineCase):
    def test_no_checkpoint_protection_stops_before_any_access(self):
        folder = self.temp()
        with patch.object(upload, "StateProtector", side_effect=StateError("backend_unavailable")):
            code, _, err = self.invoke("resume-upload", str(folder / "unused"), "/test/file",
                                       "--state", str(folder / "state.json"))
        self.assertEqual(code, 1)
        self.assertIn("DPAPI", err)
        self.assertNotIn("synthetic", err)
        self.credential.assert_not_called()
        self.listing.assert_not_called()
        self.assertFalse(list(folder.iterdir()))

    def test_every_extension_has_offline_help(self):
        expected = {"version", "doctor", "auth-status", "receive", "resume-upload",
                    "resume-download", "verify-readback", "forest", "read-text",
                    "server-search", "share-plan", "download-verified",
                    "batch-download-verified", "agent"}
        self.assertEqual(extensions.COMMANDS, expected)
        for command in sorted(expected):
            with self.subTest(command=command):
                with self.assertRaises(SystemExit) as exit_:
                    self.invoke(command, "--help")
                self.assertEqual(exit_.exception.code, 0)
        self.assertEqual(self.invoke("unknown")[0], 2)
        self.credential.assert_not_called()
        self.listing.assert_not_called()

    def test_version_and_diagnostics_do_not_read_account(self):
        self.assertEqual(self.invoke("version"), (0, "0.2.0-rc.1\n", ""))
        with patch.dict(os.environ, {"BDPAN_STATE_KEY_FILE": ""}):
            result = json.loads(self.invoke("doctor")[1])
        self.assertTrue(result["offline"])
        self.assertFalse(result["account_checked"])
        self.assertEqual(result["state_ready"], result["receive_ready_local"])
        self.assertEqual(result["windows_dpapi"], os.name == "nt" and result["state_ready"])
        for ready in (True, False):
            with patch.object(extensions, "report", return_value={"receive_ready_local": ready}):
                code, out, err = self.invoke("receive", "doctor")
                self.assertEqual(code, 0 if ready else 1)
                if ready:
                    self.assertFalse(json.loads(out)["cloud_verified"])
                else:
                    self.assertEqual(json.loads(err)["error"], "local_setup")
        self.credential.assert_not_called()
        self.listing.assert_not_called()

    def test_metadata_probe_requires_same_identity_and_never_reports_secrets(self):
        marker = secrets.token_hex(12)
        args = ("auth-status", "/sandbox/sample", "--fs-id", "7", "--size", "6")

        def get():
            print(marker, file=sys.stderr)
            return marker

        self.credential = get
        for status, fields, expected in (
            (200, {}, 0), (302, {}, 1), (200, {"fs_id": 8}, 1),
            (200, {"size": 7}, 1), (200, {"path": "/elsewhere/sample"}, 1),
            (200, {"errno": -6}, 1), (200, {"error_code": 111}, 1),
        ):
            client = MagicMock()
            response = client.get.return_value.__enter__.return_value
            response.status_code = status
            obj = dict(row("/sandbox/sample"), dlink=marker, **fields)
            response.json.return_value = {"list": [obj], "errno": 0}
            with patch.object(requests, "Session") as session:
                session.return_value.__enter__.return_value = client
                code, out, err = self.invoke(*args)
            client.get.assert_called_once()
            self.assertFalse(client.get.call_args.kwargs["allow_redirects"])
            self.assertNotIn("dlink", client.get.call_args.kwargs["params"])
            self.assertNotIn(marker, out + err)
            self.assertEqual(code, expected)
            self.assertEqual(json.loads(out), dict(metadata_verified=not expected,
                                                   content_verified=False, writes=0))
        self.credential = Mock(side_effect=SystemExit(marker))
        code, out, err = self.invoke(*args)
        self.assertEqual(code, 1)
        self.assertNotIn(marker, out + err)

    def test_forest_and_plan_drop_private_provider_fields(self):
        marker = secrets.token_hex(12)
        data = {"/": [row("/alpha", 1, directory=True), row("/beta", 2, directory=True)],
                "/alpha": [row("/alpha/sub", 3, directory=True)], "/beta": [],
                "/alpha/sub": [dict(row("/alpha/sub/样本 A"), dlink=marker)]}
        self.listing = data.__getitem__
        code, text, err = self.invoke("forest", "/alpha", "/beta", "--json")
        self.assertEqual(code, 0, err)
        self.assertNotIn(marker, text)
        result = json.loads(text)
        self.assertTrue(result["complete"])
        self.assertEqual((result["root_count"], result["files"], result["bytes"]), (2, 1, 6))
        dest = self.temp() / "fresh"
        code, out, err = self.invoke("batch-download-verified", "/alpha", str(dest), "--plan")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["entries"], {"sub/样本 A": 6})
        self.assertFalse(dest.exists())
        self.credential.assert_not_called()

    def test_share_plan_never_submits_a_share(self):
        code, out, err = self.invoke("share-plan", "create", "/sandbox/样本.pdf")
        self.assertEqual(code, 0, err)
        self.assertFalse(json.loads(out)["executed"])
        self.credential.assert_not_called()
        self.listing.assert_not_called()

    def test_unexpected_search_result_fails_without_output_or_fallback(self):
        marker = secrets.token_hex(12)
        self.credential = lambda: marker
        with patch.object(requests, "Session") as session:
            client = session.return_value.__enter__.return_value
            response = client.get.return_value.__enter__.return_value
            response.status_code = 200
            response.json.return_value = {"errno": 0, "list": [row("/other/" + marker)]}
            code, out, err = self.invoke("server-search", "/sandbox", "sample")
        self.assertEqual(code, 1)
        self.assertNotIn(marker, out + err)
        self.assertFalse(out)
        client.get.assert_called_once()
        self.listing.assert_not_called()

    def test_readback_checks_inventory_twice_and_preview_checks_sha256(self):
        data = b"sample"
        digest = hashlib.sha256(data).hexdigest()

        def stream(session, link, token, handle, length):
            handle.write(data)
            return digest

        folder = self.temp()
        manifest = folder / "manifest.json"
        manifest.write_text(json.dumps({"sample.txt": digest}), encoding="utf-8")
        path = "/sandbox/sample.txt"
        self.credential = lambda: "x"
        self.listing = Mock(return_value=[row(path)])
        with patch.object(download, "_meta"), patch.object(download, "_stream", stream):
            code, out, err = self.invoke("verify-readback", "/sandbox", str(folder / "result"),
                                         "--sha256-manifest", str(manifest))
            self.assertEqual(code, 0, err)
            self.assertTrue(json.loads(out)["sha256_verified"])
            self.assertEqual(self.listing.call_count, 2)
            self.assertEqual((folder / "result" / "sample.txt").read_bytes(), data)
            code, out, err = self.invoke("read-text", path, "--sha256", digest)
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["text"], data.decode())
            code, out, err = self.invoke("read-text", path, "--sha256", "0" * 64)
            self.assertEqual(code, 1)
            self.assertEqual(out, "")
            self.listing.side_effect = [[row(path)], [row(path, fid=8)]]
            code, out, err = self.invoke("verify-readback", "/sandbox", str(folder / "other"),
                                         "--sha256-manifest", str(manifest))
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(err)["error"], "remote_inventory_changed")

    def test_download_redirect_does_not_forward_credentials(self):
        marker = secrets.token_hex(12)
        start = "https://pan.baidu.com/test"
        cdn = "https://static.baidupcs.com/archive"
        first, second = MagicMock(), MagicMock()
        first.__enter__.return_value.status_code = 302
        first.__enter__.return_value.headers = {"Location": cdn}
        second.__enter__.return_value.status_code = 200
        second.__enter__.return_value.headers = {"Content-Length": "6"}
        second.__enter__.return_value.iter_content.return_value = [b"sample"]
        client = MagicMock()
        client.get.side_effect = [first, second]
        data = io.BytesIO()
        download._stream(client, start, marker, data, 6)
        self.assertEqual(data.getvalue(), b"sample")
        self.assertEqual(client.get.call_count, 2)
        self.assertIsNone(client.get.call_args.kwargs["params"])
        self.assertNotIn(marker, str(client.get.call_args))
        for target in ("https://example.org/archive", "https://x.baidupcs.com/?data=" + marker):
            with self.assertRaises(download.DownloadError):
                download._validate_link(target, marker, False)

    def test_verified_download_rejects_wrong_digest_and_overwrite(self):
        dest = self.temp() / "out"
        self.listing = lambda path: [row("/sample")]
        self.credential = lambda: "x"
        data = b"sample"
        digest = hashlib.sha256(data).hexdigest()

        def stream(session, link, token, handle, length):
            handle.write(data)
            return digest

        with patch.object(download, "_meta"), patch.object(download, "_stream", stream):
            args = ("download-verified", "/sample", str(dest), "--sha256")
            self.assertEqual(self.invoke(*args, "0" * 64)[0], 1)
            self.assertEqual(list(dest.parent.iterdir()), [])
            code, out, err = self.invoke(*args, digest)
            self.assertEqual(code, 0, err)
            self.assertTrue(json.loads(out)["sha256_verified"])
            self.assertEqual(self.invoke(*args, digest)[0], 1)
            self.assertEqual(dest.read_bytes(), data)

    def test_cannot_append_restarted_or_misaligned_range(self):
        for status, value in ((200, ""), (206, "bytes 2-5/6"), (206, "bytes 3-5/7")):
            response = Mock(status_code=status, headers={"Content-Range": value})
            with self.assertRaises(download.DownloadError):
                resume._validate_response(response, 3, 6)

    def test_interrupted_download_only_reads_the_missing_suffix(self):
        folder = self.temp()
        data = b"sample"
        destination, state = folder / "result", folder / "state.json"
        self.listing = lambda path: [row("/sample")]
        self.credential = lambda: "x"
        args = ("resume-download", "/sample", str(destination), "--state", str(state),
                "--sha256", hashlib.sha256(data).hexdigest())
        starts = []

        def blocks():
            yield data[:3]
            raise requests.ConnectionError

        def fetch(session, token, identity, start, consume):
            starts.append(start)
            consume(blocks() if start == 0 else [data[start:]])
            return 206, "bytes 3-5/6"

        with patch.object(resume, "_INTERVAL", 3), patch.object(resume, "_fetch", fetch):
            self.assertEqual(self.invoke(*args)[0], 1)
            self.assertFalse(destination.exists())
            self.assertEqual(json.loads(state.read_text("utf-8"))["committed"], 3)
            code, out, err = self.invoke(*args)
        self.assertEqual(code, 0, err)
        self.assertEqual(starts, [0, 3])
        self.assertEqual(json.loads(out)["transferred"], 3)
        self.assertEqual(destination.read_bytes(), data)


class DirectShareTests(OfflineCase):
    def test_explicit_destination_verbatim_and_unlisted_id_rejected(self):
        client = Client("x")
        client.owner, client.share_id, client._listed = "1", "2", {"7"}
        with patch.object(client, "_request") as send:
            for target in ("/", "/sandbox/项目 A"):
                client.submit(target, ["7"])
                self.assertEqual(send.call_args.args[0], "transfer")
                self.assertEqual(send.call_args.args[2]["path"], target)
            with self.assertRaises(Problem):
                client.submit("/sandbox", ["8"])
            self.assertEqual(send.call_count, 2)
        for unsafe in ("", "relative", "/../folder", "/one//two", "/%2f"):
            with self.assertRaises(ArrivalError):
                validate_destination(unsafe)

    def test_no_submit_on_same_name_or_case_collision(self):
        target = Target(lambda name: [row("/Sample.TXT")])
        with self.assertRaisesRegex(ArrivalError, "destination_occupied"):
            target.probe("/", {"sample.txt": 6})

    def test_unconfirmed_write_cannot_be_replayed(self):
        plan = dict(target="/sandbox", source="", selected=["/a"], keys=["7"])
        approval = receive.fingerprint([receive.MODE, plan])
        job = dict(mode=receive.MODE, phase="planned", protected=False,
                   plan=plan, approval=approval, shorturl="example")
        phases = []

        def save(phase, **fields):
            phases.append(phase)
            job.update(phase=phase, **fields)

        with patch.object(receive, "Client") as client, patch.object(receive, "prepare", return_value=plan):
            client.return_value.submit.side_effect = requests.Timeout
            with self.assertRaises(requests.Timeout):
                receive.submit(job, save, lambda: "x", approval)
            with self.assertRaisesRegex(Problem, "do_not_resubmit"):
                receive.submit(job, save, lambda: "x", approval)
        self.assertEqual(phases, ["submitting", "unconfirmed"])
        client.return_value.submit.assert_called_once()


class UploadTests(OfflineCase):
    def setUp(self):
        super().setUp()
        root = self.temp()
        self.source = root / "sample"
        self.source.write_bytes(b"sample")
        self.state = root / "job.json"
        self.dest = "/sandbox/sample"
        stamp = 1_700_000_000_912_000_000
        os.utime(self.source, ns=(stamp, stamp))
        self.seconds = self.source.stat().st_mtime_ns // 10**9
        self.rows = []
        self.calls = []
        self.pending = {}

    def post(self, client, method, token, body, chunk=None):
        self.calls.append((method, body))
        if method == "precreate":
            return dict(uploadid="stub")
        if method == "upload":
            return dict(md5=hashlib.md5(chunk).hexdigest())
        self.assertEqual(method, "create")
        self.rows = [row(body["path"])]
        return self.rows[0]

    def move(self, source, dest, token):
        self.assertEqual(self.rows[0]["path"], source)
        self.rows = [row(dest)]
        return dict(status="moved")

    def send(self, post=None):
        # The journal is synthetic. Exercise normal state persistence without DPAPI.
        def seal(data):
            self.pending = json.loads(data)
            return "stub"

        protector = Mock()
        protector.seal.side_effect = seal
        protector.open.side_effect = lambda data: json.dumps(self.pending)
        with patch.object(upload, "_post", post or self.post), patch.object(upload, "_move", self.move), \
                patch.object(upload, "StateProtector", return_value=protector), \
                redirect_stderr(io.StringIO()):
            return upload.send(self.source, self.dest, lambda _: list(self.rows), lambda: "x", self.state)

    def test_whole_seconds_sent_on_both_calls_not_on_part(self):
        result = self.send()
        self.assertEqual(result["status"], "uploaded")
        self.assertFalse(result["content_verified"])
        self.assertEqual(self.pending["local_mtime"], self.seconds)
        self.assertEqual([(name, body.get("local_mtime")) for name, body in self.calls], [
            ("precreate", str(self.seconds)), ("upload", None), ("create", str(self.seconds))])

    def test_resume_preserves_original_timestamp(self):
        def pause(client, method, token, body, chunk=None):
            if method == "upload":
                raise InterruptedError
            return self.post(client, method, token, body, chunk)

        with self.assertRaises(InterruptedError):
            self.send(pause)
        self.assertEqual(self.pending["local_mtime"], self.seconds)
        # A timestamp-only change between sessions does not change the original upload.
        newer = self.seconds + 86400
        os.utime(self.source, (newer, newer))
        self.send()
        self.assertEqual(self.calls[-1][1]["local_mtime"], str(self.seconds))
        self.assertEqual([name for name, _ in self.calls].count("precreate"), 1)

    def test_legacy_parts_resume_without_inventing_a_new_timestamp(self):
        self.pending = dict(identity=dict(source=str(self.source), dest=self.dest, size=6,
                            part_size=upload.PART, sha256=hashlib.sha256(b"sample").hexdigest()),
                            phase="parts", nonce="a" * 32, committed=0, session="stub")
        self.state.write_text(json.dumps(dict(version=2, phase="parts", committed=0,
                                               sealed="stub")), encoding="utf-8")
        self.send()
        self.assertEqual([name for name, _ in self.calls], ["upload", "create"])
        self.assertNotIn("local_mtime", self.calls[-1][1])

    def test_existing_destination_blocks_precreate(self):
        self.rows = [row(self.dest)]
        with self.assertRaises(download.DownloadError) as err:
            self.send()
        self.assertEqual(err.exception.code, "exists")
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
