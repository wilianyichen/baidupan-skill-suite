"""Durable, cooperative transfer checkpoints. No live credentials or network."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import requests

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[1] / "bypy-enhanced/scripts"))
import bdpan_resume_download as download
import bdpan_resume_upload as upload
from bdpan_download import DownloadError


class Paused(Exception):
    pass


REMOTE = "/sandbox/sample.bin"


def _download(folder, payload, progress=None):
    row = dict(path=REMOTE, server_filename="sample.bin", size=len(payload), isdir=0, fs_id=19)
    return download.resume(REMOTE, folder / "output", folder / "journal.json",
                           hashlib.sha256(payload).hexdigest(), lambda _: [row], lambda: "dummy",
                           progress=progress)


def _large_payload():
    return b"x" * download._INTERVAL + b"y" * (download._INTERVAL // 2) + b"final"


def _blocked_worker():
    root = Path.cwd()
    payload = _large_payload()

    def chunks():
        yield payload[:-5]  # one complete interval plus an uncommitted tail
        (root / "blocked").touch(exist_ok=False)
        time.sleep(60)
        raise AssertionError("test harness failed to interrupt worker")

    def fetch(session, token, identity, start, consume):
        consume(chunks())

    with patch.object(requests.Session, "request", side_effect=AssertionError("network")), \
            patch.object(download, "_fetch", fetch):
        _download(root, payload)


class OfflineTransfer(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.state = self.root / "journal.json"
        self.data = b"sample"
        self.pause = Paused()
        self.events = []
        self.stop_at = None
        guard = patch.object(requests.Session, "request", side_effect=AssertionError("network"))
        network = guard.start()
        self.addCleanup(guard.stop)
        self.addCleanup(network.assert_not_called)

    def record(self):
        return json.loads(self.state.read_text("utf-8"))

    def progress(self, phase, committed, total):
        record = self.record()
        self.assertEqual(record["committed"], committed)
        self.assertEqual(record.get("phase", record.get("status")), phase)
        self.assertEqual(len(self.data), total)
        self.events.append((phase, committed))
        if committed == self.stop_at:
            raise self.pause


class DownloadProgress(OfflineTransfer):
    def setUp(self):
        super().setUp()
        self.dest = self.root / "output"
        self.starts = []

    def fetch(self, session, token, identity, start, consume):
        self.starts.append(start)
        consume([self.data[start:]])
        if start:
            return 206, f"bytes {start}-{len(self.data)-1}/{len(self.data)}"
        return 200, None

    def run_download(self):
        with patch.object(download, "_fetch", self.fetch), patch.object(download, "_INTERVAL", 3):
            return _download(self.root, self.data, self.progress)

    def test_pause_exceptions_preserve_checkpoint_even_before_publication(self):
        for self.stop_at in (3, 6):
            with self.assertRaises(Paused) as caught:
                self.run_download()
            self.assertIs(caught.exception, self.pause)
            self.assertFalse(self.dest.exists())
        self.stop_at = None
        result = self.run_download()
        self.assertEqual(self.starts, [0, 3])
        self.assertEqual(self.events, [("partial", n) for n in (0, 3, 3, 6, 6)])
        self.assertEqual((result["resumed_from"], result["transferred"]), (6, 0))
        self.assertTrue(result["sha256_verified"])
        self.assertEqual(self.dest.read_bytes(), self.data)
        self.assertTrue(self.run_download()["rechecked"])
        self.assertEqual(self.starts, [0, 3])

    def test_missed_receipt_requires_original_file_id_and_verified_digest(self):
        save = download._save

        def crash(path, previous, record):
            if record["status"] == "verified":
                raise InterruptedError
            return save(path, previous, record)

        with patch.object(download, "_save", crash), self.assertRaises(InterruptedError):
            self.run_download()
        self.assertEqual(self.record()["status"], "partial")
        original = self.state.read_bytes()
        if download._file_id(self.dest.stat()) == self.record()["part_id"]:
            self.assertTrue(self.run_download()["rechecked"])
        else:
            # exFAT changed the ID during publication and the receipt was lost.
            # No trustworthy binding to the new file remains, so stop.
            with self.assertRaises(DownloadError):
                self.run_download()
        self.assertEqual(self.state.read_bytes(), original)
        self.assertEqual(self.starts, [0])
        self.assertEqual(self.dest.read_bytes(), self.data)

    def test_verified_file_rejects_a_mutation_or_a_copy(self):
        self.run_download()
        self.assertEqual(self.record()["published_id"], download._file_id(self.dest.stat()))
        self.dest.write_bytes(b"tamper")
        with self.assertRaises(DownloadError):
            self.run_download()
        self.assertEqual(self.dest.read_bytes(), b"tamper")
        self.dest.rename(self.root / "original")
        self.dest.write_bytes(self.data)
        with self.assertRaises(DownloadError):
            self.run_download()
        self.assertEqual(self.starts, [0])
        self.assertEqual(self.dest.read_bytes(), self.data)

    def test_unconfirmed_tail_survives_invalid_response_and_bad_prefix(self):
        self.stop_at = 3
        with self.assertRaises(Paused):
            self.run_download()
        self.stop_at = None
        part = Path(self.record()["part"])
        with part.open("ab") as f:
            f.write(b"zz")
        with patch.object(download, "_fetch", side_effect=DownloadError("range", "invalid")), \
                self.assertRaises(DownloadError):
            _download(self.root, self.data, self.progress)
        self.assertEqual(part.read_bytes(), b"samzz")
        part.write_bytes(b"badzz")
        with self.assertRaises(DownloadError):
            self.run_download()
        self.assertEqual(part.read_bytes(), b"badzz")
        self.assertEqual(self.starts, [0])

    def test_checkpoint_changed_during_request_preserves_uncommitted_tail(self):
        self.stop_at = 3
        with self.assertRaises(Paused):
            self.run_download()
        self.stop_at = None
        part = Path(self.record()["part"])
        with part.open("ab") as f:
            f.write(b"zz")

        def change_state(session, token, identity, start, consume):
            self.state.write_text("{}", encoding="utf-8")
            consume([self.data[start:]])

        with patch.object(download, "_fetch", change_state), self.assertRaises(DownloadError):
            _download(self.root, self.data, self.progress)
        self.assertEqual(part.read_bytes(), b"samzz")
        self.assertFalse(self.dest.exists())

    def test_worker_killed_between_checkpoints_replaces_only_uncommitted_suffix(self):
        env = {k: v for k, v in os.environ.items()
               if k.upper() in {"PATH", "WINDIR", "SYSTEMDRIVE", "SYSTEMROOT", "LANG"}}
        env.update(HOME=str(self.root), USERPROFILE=str(self.root),
                   BYPY_TOKEN_FILE=str(self.root / "absent"))
        command = [sys.executable, "-I", "-B", "-X", "utf8", str(HERE), "--blocked"]
        with subprocess.Popen(command, env=env, cwd=self.root, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as worker:
            try:
                deadline = time.monotonic() + 30
                while not (self.root / "blocked").exists():
                    self.assertIsNone(worker.poll(), "worker stopped before checkpoint")
                    self.assertLess(time.monotonic(), deadline, "worker not ready")
                    time.sleep(.03)
            finally:
                if worker.poll() is None:
                    worker.kill()
                worker.wait(timeout=10)
            self.assertNotEqual(worker.returncode, 0)
        self.data = _large_payload()
        checkpoint = self.record()
        committed = checkpoint["committed"]
        part = Path(checkpoint["part"])
        self.assertEqual(committed, download._INTERVAL)
        self.assertGreater(part.stat().st_size, committed)
        with part.open("r+b") as f:
            f.seek(committed)
            f.write(b"bad")
        with patch.object(download, "_fetch", self.fetch):
            result = _download(self.root, self.data, self.progress)
        self.assertEqual(self.starts, [committed])
        self.assertEqual(result["resumed_from"], committed)
        self.assertEqual(result["transferred"], len(self.data) - committed)
        self.assertEqual(self.dest.read_bytes(), self.data)


@unittest.skipUnless(sys.platform == "linux" or os.name == "nt", "No state provider")
class UploadProgress(OfflineTransfer):
    def setUp(self):
        super().setUp()
        self.src = self.root / "sample.bin"
        self.src.write_bytes(self.data)
        key = self.root / "private" / "state.key"
        key.parent.mkdir(mode=0o700)
        key.write_bytes(os.urandom(32))
        if sys.platform == "linux":
            key.chmod(0o600)
        self.rows = []
        self.requests = []
        self.uncertain = None
        for guard in (patch.dict(os.environ, {"BDPAN_STATE_KEY_FILE": str(key)}),
                      patch.object(upload, "PART", 3), patch.object(upload, "_post", self.post),
                      patch.object(upload, "_move", self.move)):
            guard.start()
            self.addCleanup(guard.stop)

    def send(self):
        return upload.send(self.src, REMOTE, lambda _: list(self.rows), lambda: "dummy",
                           self.state, progress=self.progress)

    def post(self, client, method, token, body, chunk=None):
        self.requests.append((method, body.get("partseq")))
        if method == "precreate":
            return dict(uploadid="fake")
        if method == "upload":
            return dict(md5=hashlib.md5(chunk).hexdigest())
        self.assertEqual(method, "create")
        if self.uncertain == "create":
            raise requests.Timeout
        self.rows.append(dict(path=body["path"], fs_id=7, size=len(self.data), isdir=0))
        return self.rows[0]

    def move(self, stage, dest, token):
        self.requests.append(("move", None))
        self.assertEqual(self.rows[0]["path"], stage)
        self.rows[0]["path"] = dest
        if self.uncertain == "move":
            raise requests.Timeout
        return dict(status="moved")

    def test_pause_does_not_publish_or_replay_confirmed_parts(self):
        for self.stop_at in (3, 6):
            with self.assertRaises(Paused) as caught:
                self.send()
            self.assertIs(caught.exception, self.pause)
            self.assertFalse(self.rows)
        self.stop_at = None
        result = self.send()
        self.assertEqual((result["resumed_from"], result["transferred"]), (6, 0))
        self.assertFalse(result["content_verified"])
        self.assertEqual(self.send()["transferred"], 0)
        self.assertEqual(self.events, [("parts", n) for n in (0, 3, 3, 6, 6)])
        self.assertEqual(self.requests, [("precreate", None), ("upload", "0"), ("upload", "1"),
                                         ("create", None), ("move", None)])

    def test_lost_create_receipt_does_not_replay_write(self):
        self.uncertain = "create"
        with self.assertRaises(requests.Timeout):
            self.send()
        self.assertEqual(self.record()["phase"], "creating")
        issued = list(self.requests)
        with self.assertRaises(DownloadError) as caught:
            self.send()
        self.assertEqual(caught.exception.code, "uncertain")
        self.assertEqual(self.requests, issued)

    def test_lost_move_receipt_rechecks_metadata_without_retry(self):
        self.uncertain = "move"
        with self.assertRaises(requests.Timeout):
            self.send()
        self.assertEqual(self.record()["phase"], "moving")
        issued = list(self.requests)
        result = self.send()
        self.assertEqual(self.requests, issued)
        self.assertEqual(result["transferred"], 0)
        self.assertFalse(result["content_verified"])

    def test_callback_requires_persistent_state(self):
        forbidden = Mock(side_effect=AssertionError("unexpected access"))
        with self.assertRaises(DownloadError):
            upload.send(self.src, REMOTE, forbidden, forbidden, progress=self.progress)
        forbidden.assert_not_called()


if __name__ == "__main__" and sys.argv[1:] == ["--blocked"]:
    _blocked_worker()
