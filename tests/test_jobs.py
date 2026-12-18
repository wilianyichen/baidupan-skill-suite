"""Offline integration of scoped MCP calls, durable records and real worker transitions."""
import hashlib
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "bypy-enhanced/scripts"), str(ROOT)]
import bdpan_jobs as jobs
import bdpan_resume_upload as upload
from bdpan_download import DownloadError
from bdpan_job_store import JobStore, lock
from bdpan_tools import Gateway


class AbruptExit(BaseException):
    """Leave the last durable worker state as if the process had exited."""


@unittest.skipUnless(sys.platform == "linux" or os.name == "nt", "Platform state provider")
class JobTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.local = self.base / "data"
        self.local.mkdir()
        self.source = self.local / "private-sample.bin"
        self.source.write_bytes(b"sample")
        self.state = self.base / "tasks"
        private = self.base / "private"
        private.mkdir(mode=0o700)
        self.key = private / "state.key"
        self.key.write_bytes(secrets.token_bytes(32))
        if os.name != "nt":
            self.key.chmod(0o600)
        self.replace(patch.dict(os.environ, {
            "HOME": str(self.base), "USERPROFILE": str(self.base),
            "BDPAN_STATE_KEY_FILE": str(self.key), "BYPY_CONFIG_DIR": "",
            "BYPY_TOKEN_FILE": str(private / "absent")}))
        for guard in (patch.object(requests.Session, "request", side_effect=AssertionError("network")),
                      patch.object(jobs, "load_access_token", side_effect=AssertionError("account"))):
            self.addCleanup(self.replace(guard).assert_not_called)
        self.launch = self.replace(patch.object(jobs, "_launch"))
        self.client = Mock()
        self.client.list_files.return_value = []
        self.marker = secrets.token_hex(24)
        self.binding = secrets.token_hex(32)
        self.account = self.replace(patch.object(jobs, "_account",
                                    return_value=(self.binding, self.client, self.marker)))
        self.id = "a" * 32
        self.request = dict(request_id=self.id, local=str(self.source),
                            remote="/scope/private-sample.bin", direction="upload",
                            sha256=hashlib.sha256(self.source.read_bytes()).hexdigest())
        self.gateway = self.connect()

    def replace(self, patcher):
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def connect(self, **changes):
        opts = dict(cloud_root="/scope", local_root=str(self.local), jobs_dir=str(self.state),
                    allow_upload=True, allow_download=True)
        return Gateway(SimpleNamespace(**{**opts, **changes}))

    def invoke(self, action, *, via=None, ok=True, **changes):
        defaults = self.request if action == "start" else {} if action == "list" else {"job_id": self.id}
        resp = (via or self.gateway).call("baidupan_job_" + action, {**defaults, **changes})
        render = json.dumps(resp, ensure_ascii=False)
        for value in (self.marker, self.binding, self.base.name, self.source.name, self.request["sha256"]):
            self.assertNotIn(value, render)
        self.assertEqual(resp["ok"], ok, resp["code"])
        if ok:
            self.assertEqual(resp["schema"], jobs.VERSION)
        return resp

    def work(self, attempt=1):
        jobs.worker(self.state, self.id, attempt)

    def receipt(self, offset=0):
        return dict(sha256=self.request["sha256"], bytes=6, sha256_verified=True,
                    resumed_from=offset, transferred=6 - offset, http_status=206 if offset else 200,
                    output=self.marker, path=self.request["remote"])

    def test_request_id_is_stable_across_hosts_and_reserves_destination(self):
        self.assertEqual(self.invoke("start")["status"], "queued")
        self.assertEqual(self.invoke("start", via=self.connect())["data"]["attempt"], 1)
        self.account.assert_called_once()
        self.assertEqual(self.invoke("start", ok=False, pause_after_bytes=1)["code"], "request_id_conflict")
        self.assertEqual(self.invoke("start", ok=False, sha256="0"*64)["code"], "request_id_conflict")
        self.assertEqual(self.invoke("start", ok=False, request_id="b"*32)["code"], "destination_reserved")
        self.launch.assert_called_once_with(self.state, self.id, 1)

    def test_account_lookup_does_not_occupy_the_control_lock(self):
        def account():
            # A second caller must be able to acquire the control lock without
            # waiting for the remote account lookup to finish.
            with lock(self.state / "control.lock"):
                return self.binding, self.client, self.marker

        self.account.side_effect = account
        self.assertEqual(self.invoke("start")["status"], "queued")
        self.account.assert_called_once()

    def test_permissions_and_scopes_survive_reconnection(self):
        passive = self.connect(allow_upload=False, allow_download=False)
        visible = {t["name"] for t in passive.tools() if t["name"].startswith("baidupan_job_")}
        self.assertEqual(visible, {"baidupan_job_list", "baidupan_job_status"})
        self.invoke("start", via=passive, ok=False)
        download_only = self.connect(allow_upload=False)
        self.invoke("start", via=download_only, ok=False)
        self.invoke("start")
        self.invoke("pause", via=download_only, ok=False)
        self.assertEqual(self.invoke("status", via=passive)["status"], "queued")
        other = self.base / "other"
        other.mkdir()
        for gateway in (self.connect(cloud_root="/other"), self.connect(local_root=str(other))):
            self.assertEqual(self.invoke("list", via=gateway)["data"]["jobs"], [])
            self.assertEqual(self.invoke("status", via=gateway, ok=False)["code"], "job_missing")
            self.invoke("pause", via=gateway, ok=False)
        self.launch.assert_called_once()

    def test_invalid_or_reserved_arguments_never_launch(self):
        for changes in ({"request_id": "../other"}, {"remote": "/scope-other/item"},
                        {"remote": "/scope/../escape"}, {"remote": "/scope/.bdpan-stage-test"},
                        {"direction": "download"}, {"direction": "delete"},
                        {"local": str(self.key)}, {"local": str(self.state / "notes")},
                        {"sha256": "x"*64}, {"pause_after_bytes": True}, {"pause_after_bytes": 0},
                        {"pause_after_bytes": 2**53}, {"arbitrary": self.marker}):
            with self.subTest(field=next(iter(changes))):
                self.invoke("start", ok=False, **changes)
        self.launch.assert_not_called()
        self.assertFalse(list(self.state.glob("*.job")))
        self.assertEqual(self.source.read_bytes(), b"sample")
        with self.assertRaises(ValueError):
            self.connect(jobs_dir=str(self.local / "records"))

    def test_durable_record_is_opaque_and_bound_to_id(self):
        self.invoke("start")
        path = self.state / (self.id + ".job")
        envelope = json.loads(path.read_text("utf-8"))
        self.assertEqual(set(envelope), {"sealed"})
        private = JobStore(self.state).read(self.id)
        self.assertEqual(private["remote"], self.request["remote"])
        self.assertEqual(private["account"], self.binding)
        self.assertNotIn(self.marker, json.dumps(private))
        other = "b" * 32
        (self.state / (other + ".job")).write_bytes(path.read_bytes())
        self.invoke("status", via=self.connect(), ok=False, job_id=other)
        envelope["sealed"] = "!" + envelope["sealed"][1:]
        path.write_text(json.dumps(envelope), encoding="utf-8")
        self.invoke("resume", via=self.connect(), ok=False)
        self.launch.assert_called_once()

    def test_wrong_account_blocks_before_transfer(self):
        self.invoke("start")
        self.account.return_value = (secrets.token_hex(32), self.client, self.marker)
        with patch.object(upload, "send") as send:
            self.work()
            send.assert_not_called()
        reply = self.invoke("status", via=self.connect())
        self.assertEqual((reply["status"], reply["code"]), ("blocked", "account_changed"))
        self.assertFalse(reply["retryable"])
        self.assertTrue(reply["requires_confirmation"])
        self.invoke("retry", ok=False)
        self.invoke("resume", ok=False)
        self.launch.assert_called_once()

    def test_pause_before_worker_launch_invalidates_delayed_worker(self):
        self.invoke("start")
        self.assertEqual(self.invoke("pause")["status"], "paused")
        with patch.object(jobs, "_transfer", return_value=self.receipt()) as transfer:
            self.work()
            self.assertEqual(self.invoke("resume", via=self.connect())["data"]["attempt"], 2)
            self.work(1)
            transfer.assert_not_called()
            self.work(2)
            self.work(2)
            transfer.assert_called_once()
        reply = self.invoke("status")
        self.assertEqual((reply["status"], reply["next_action"]), ("complete", "verify_readback"))
        self.assertEqual(reply["data"]["verification"], "metadata")
        self.assertFalse(reply["data"]["sha256_verified"])
        self.assertEqual(self.invoke("start")["status"], "complete")
        self.invoke("resume", ok=False)
        self.assertEqual(self.launch.call_count, 2)

    def test_pause_during_transfer_is_acknowledged_at_next_checkpoint(self):
        self.invoke("start")
        observer = self.connect()
        seen = []

        def transfer(store, job, progress):
            progress("parts", 0, 6)
            seen.append(self.invoke("status", via=observer)["status"])
            seen.append(self.invoke("pause", via=observer)["status"])
            progress("parts", 3, 6)
            seen.append("unexpected publication")

        with patch.object(jobs, "_transfer", transfer):
            self.work()
        self.assertEqual(seen, ["running", "pausing"])
        reply = self.invoke("status", via=self.connect())
        self.assertEqual(reply["status"], "paused")
        self.assertEqual(reply["data"]["committed"], 3)
        self.assertEqual(reply["data"]["transferred"], 3)
        self.assertEqual(self.invoke("pause")["status"], "paused")
        self.invoke("retry", ok=False)

    def test_download_budget_tracks_delta_and_separate_host_checks_receipt(self):
        self.invoke("start", direction="download", local=str(self.local / "out"), pause_after_bytes=2)

        def transfer(store, job, progress):
            offset = job["committed"]
            progress("partial", offset, 6)
            progress("partial", offset + 2, 6)
            return self.receipt(offset)

        with patch.object(jobs, "_transfer", transfer):
            for attempt in (1, 2):
                self.work(attempt)
                host = self.connect()
                reply = self.invoke("status", via=host)
                self.assertEqual(reply["status"], "paused")
                self.assertEqual(reply["data"]["committed"], attempt * 2)
                self.assertEqual(reply["data"]["transferred"], 2)
                self.invoke("resume", via=host, **({"pause_after_bytes": 2} if attempt == 1 else {}))
            self.work(3)
        reply = self.invoke("status", via=self.connect())
        self.assertEqual((reply["status"], reply["code"]), ("complete", "content_verified"))
        row = reply["data"]
        self.assertEqual((row["resumed_from"], row["transferred"], row["http_status"]), (4, 2, 206))
        self.assertTrue(row["sha256_verified"])
        self.assertEqual(self.invoke("list")["data"]["jobs"], [row])
        self.assertEqual(self.invoke("list", after=self.id)["data"]["jobs"], [])

    def test_released_worker_lease_recovers_progress_but_missing_checkpoint_blocks(self):
        self.invoke("start")

        def crashed(store, job, progress):
            progress("parts", 3, 6)
            raise AbruptExit

        with patch.object(jobs, "_transfer", crashed), self.assertRaises(AbruptExit):
            self.work()
        host = self.connect()
        info = self.invoke("status", via=host)
        self.assertEqual((info["status"], info["data"]["committed"]), ("interrupted", 3))
        self.invoke("resume", via=host)
        with patch.object(upload, "send") as send:
            self.work(2)
            send.assert_not_called()
        reply = self.invoke("status")
        self.assertEqual((reply["status"], reply["code"]), ("blocked", "missing_checkpoint"))

    def test_failed_launch_is_resumable(self):
        self.launch.side_effect = OSError(self.marker)
        reply = self.invoke("start")
        self.assertEqual((reply["status"], reply["code"]), ("interrupted", "worker_launch_failed"))
        self.launch.side_effect = None
        self.assertEqual(self.invoke("resume", via=self.connect())["data"]["attempt"], 2)

    def test_manual_retry_limit_cannot_be_bypassed_with_start_or_resume(self):
        self.invoke("start")
        with patch.object(jobs, "_transfer", side_effect=requests.Timeout(self.marker)):
            for attempt in range(1, 5):
                self.work(attempt)
                reply = self.invoke("status")
                self.assertEqual(reply["data"]["retries"], attempt - 1)
                self.invoke("resume", ok=False)
                if attempt < 4:
                    self.assertEqual(reply["status"], "failed")
                    self.assertTrue(reply["retryable"])
                    self.invoke("retry", via=self.connect())
        self.assertEqual((reply["status"], reply["code"]), ("blocked", "retry_limit"))
        self.invoke("retry", ok=False)
        self.assertEqual(self.invoke("start")["status"], "blocked")
        self.assertEqual(self.launch.call_count, 4)

    def test_integrity_and_tls_failures_cannot_be_retried(self):
        for i, problem in enumerate((DownloadError("sha256", self.marker),
                                     requests.exceptions.SSLError(self.marker), ValueError(self.marker))):
            self.id = str(i + 1) * 32
            self.invoke("start", request_id=self.id, remote=f"/scope/test-{i}")
            with patch.object(jobs, "_transfer", side_effect=problem):
                self.work()
            reply = self.invoke("status")
            self.assertEqual(reply["status"], "blocked")
            self.assertFalse(reply["retryable"])
            self.invoke("retry", ok=False)

    def test_missing_download_sha256_verification_blocks_success(self):
        self.invoke("start", direction="download", local=str(self.local / "new"))
        receipt = self.receipt()
        receipt["sha256_verified"] = False
        with patch.object(jobs, "_transfer", return_value=receipt):
            self.work()
        reply = self.invoke("status")
        self.assertEqual((reply["status"], reply["code"]), ("blocked", "integrity_error"))
        self.assertFalse(reply["data"]["sha256_verified"])

    def test_lost_create_receipt_never_replays_the_merge(self):
        self.invoke("start")
        calls = []

        def post(client, method, token, body, chunk=None):
            calls.append(method)
            if method == "precreate":
                return dict(uploadid="fake")
            if method == "upload":
                return dict(md5=hashlib.md5(chunk).hexdigest())
            raise requests.Timeout(self.marker)

        with patch.object(upload, "_post", post):
            self.work()
            reply = self.invoke("status", via=self.connect())
            self.assertEqual((reply["status"], reply["code"]), ("blocked", "uncertain"))
            self.invoke("retry", ok=False)
            self.invoke("resume", ok=False)
            self.assertEqual(self.invoke("start")["status"], "blocked")
            self.work()
        self.assertEqual(calls, ["precreate", "upload", "create"])
        self.launch.assert_called_once()

    def test_lost_move_receipt_is_rechecked_without_another_write(self):
        self.invoke("start")
        calls = []
        rows = []
        self.client.list_files.side_effect = lambda _: list(rows)

        def post(client, method, token, body, chunk=None):
            calls.append(method)
            if method == "precreate":
                return dict(uploadid="fake")
            if method == "upload":
                return dict(md5=hashlib.md5(chunk).hexdigest())
            rows.append(dict(path=body["path"], size=6, isdir=0, fs_id=7))
            return rows[0]

        def move(stage, destination, token):
            calls.append("move")
            rows[0]["path"] = destination
            raise requests.Timeout(self.marker)

        with patch.object(upload, "_post", post), patch.object(upload, "_move", move):
            self.work()
            host = self.connect()
            response = self.invoke("status", via=host)
            self.assertEqual((response["status"], response["code"]),
                             ("interrupted", "check_publication"))
            self.invoke("retry", via=host, ok=False)
            self.invoke("resume", via=host)
            self.work(2)
        result = self.invoke("status")
        self.assertEqual((result["status"], result["data"]["transferred"]), ("complete", 0))
        self.assertEqual(result["next_action"], "verify_readback")
        self.assertEqual(calls, ["precreate", "upload", "create", "move"])
