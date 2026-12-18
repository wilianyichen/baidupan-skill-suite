"""Project admission, replay and handoff through the actual scoped job gateway."""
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
import bdpan_runner as runner
from bdpan_job_store import JobStore
from bdpan_tools import Gateway


@unittest.skipUnless(sys.platform == "linux" or os.name == "nt", "Platform state provider")
class ProjectEnvironment(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.local = self.base / "samples"
        self.source = self.local / "project-source"
        (self.source / "nested" / "empty").mkdir(parents=True)
        self.item = self.source / "nested" / "fixture.txt"
        self.item.write_bytes(b"abc")
        (self.source / "fixture.txt").write_bytes(b"other")
        self.state = self.base / "jobs"
        private = self.base / "private"
        private.mkdir(mode=0o700)
        key = private / "state.key"
        key.write_bytes(secrets.token_bytes(32))
        if os.name != "nt":
            key.chmod(0o600)
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.base), "USERPROFILE": str(self.base),
            "BDPAN_STATE_KEY_FILE": str(key), "BYPY_CONFIG_DIR": "",
            "BYPY_TOKEN_FILE": str(private / "absent")}))
        for target, name in ((requests.Session, "request"), (jobs, "load_access_token"),
                             (jobs, "_launch")):
            guard = self.enterContext(patch.object(target, name, side_effect=AssertionError(name)))
            self.addCleanup(guard.assert_not_called)
        self.client = Mock()
        self.client.list_files.return_value = []
        self.binding, self.marker = secrets.token_hex(32), secrets.token_hex(24)
        self.account = self.enterContext(patch.object(
            jobs, "_account", return_value=(self.binding, self.client, self.marker)))
        self.id, self.other = "a" * 32, "b" * 32
        self.paths = dict(local=str(self.source), remote="/scope/target")
        self.gateway = self.connect()

    def connect(self, **changes):
        options = dict(cloud_root="/scope", local_root=str(self.local), jobs_dir=str(self.state),
                       allow_upload=True, allow_download=True, allow_projects=True, queue_only=True)
        return Gateway(SimpleNamespace(**{**options, **changes}))

    def invoke(self, action, *, via=None, ok=True, **args):
        response = (via or self.gateway).call("baidupan_job_" + action, args)
        rendered = json.dumps(response, ensure_ascii=False)
        for private in (self.marker, self.binding, self.base.name, self.source.name, self.item.name):
            self.assertNotIn(private, rendered)
        self.assertEqual(response["ok"], ok, response["code"])
        return response

    def request(self, **changes):
        paths = {**self.paths, **changes}
        plan = self.invoke("project_plan", **paths)["data"]
        return dict(**paths, request_id=self.id, digest=plan["digest"])

    def single(self, remote):
        return dict(request_id=self.other, local=str(self.item), remote=remote, direction="upload",
                    sha256=hashlib.sha256(self.item.read_bytes()).hexdigest())


class ProjectAdmissionTests(ProjectEnvironment):
    def test_plan_is_offline_discloses_no_paths_and_never_queues(self):
        req = self.request()
        self.assertRegex(req["digest"], r"^[a-f0-9]{64}$")
        self.assertEqual(req, self.request())
        self.account.assert_not_called()
        self.assertFalse(list(self.state.glob("*.job")))
        for args in (dict(local=str(self.local)), dict(remote="/scope"),
                     dict(local=str(self.base)), dict(remote="/scope-other/demo")):
            with self.subTest(args=args):
                self.invoke("project_plan", ok=False, **{**self.paths, **args})
        self.account.assert_not_called()

    def test_opt_in_and_direction_required_for_project_operations(self):
        req = self.request()
        disabled = self.connect(allow_projects=False)
        self.assertFalse(any("project_" in tool["name"] for tool in disabled.tools()))
        self.invoke("project_plan", via=disabled, ok=False, **self.paths)
        self.invoke("project_start", via=disabled, ok=False, **req)
        self.invoke("project_start", via=self.connect(allow_upload=False), ok=False, **req)
        self.invoke("project_readback", via=self.connect(allow_download=False), ok=False,
                    request_id=self.other, source_job_id=self.id, local=str(self.local / "copy"))
        self.account.assert_not_called()
        self.assertFalse(list(self.state.glob("*.job")))

    def test_reject_changed_source_or_wrong_digest_before_admission(self):
        req = self.request()
        for invalid in ({"digest": "f" * 64}, {"digest": "invalid"}, {"request_id": "../id"},
                        {"pause_after_bytes": True}, {"pause_after_bytes": 0},
                        {"remote": "/scope/new-target"}, {"extra": self.marker}):
            with self.subTest(field=next(iter(invalid))):
                self.invoke("project_start", ok=False, **{**req, **invalid})
        self.item.write_bytes(b"xyz")
        self.invoke("project_start", ok=False, **req)
        self.item.write_bytes(b"abc")
        (self.source / "new-empty").mkdir()
        self.invoke("project_start", ok=False, **req)
        self.assertFalse(list(self.state.glob("*.job")))
        self.client.list_files.assert_not_called()

    def test_replay_and_status_in_new_host_have_one_stable_job(self):
        req = dict(**self.request(), pause_after_bytes=7)
        first = self.invoke("project_start", **req)
        self.assertEqual(first["status"], "waiting")
        second = self.invoke("project_start", via=self.connect(), **req)
        self.assertEqual(first["data"], second["data"])
        self.account.assert_called_once()
        self.assertEqual(JobStore(self.state).ids(), [self.id])
        row = self.invoke("status", via=self.connect(), job_id=self.id)["data"]
        self.assertEqual(row["kind"], "project")
        self.assertEqual((row["attempt"], row["files_total"], row["files_complete"]), (1, 2, 0))
        self.assertEqual((row["files_skipped"], row["committed"], row["transferred"]), (0, 0, 0))
        self.assertEqual(self.invoke("list", via=self.connect())["data"]["jobs"], [row])
        self.assertEqual(self.invoke("list", via=self.connect(cloud_root="/other"))["data"]["jobs"], [])
        self.invoke("status", via=self.connect(cloud_root="/other"), ok=False, job_id=self.id)
        for invalid in (dict(pause_after_bytes=1), dict(digest="f" * 64),
                        self.request(remote="/scope/different")):
            with self.subTest(field=next(iter(invalid))):
                self.invoke("project_start", ok=False, **{**req, **invalid})
        self.assertEqual(self.invoke("status", job_id=self.id)["data"], row)

    def test_project_reserves_its_tree_against_single_and_project_jobs(self):
        req = self.request()
        self.invoke("project_start", **req)
        for remote in (req["remote"], req["remote"] + "/nested/item.bin", "/scope/TARGET/other"):
            with self.subTest(remote=remote):
                self.invoke("start", ok=False, **self.single(remote))
        for remote in (req["remote"], req["remote"] + "/subdir", "/scope/TARGET"):
            other = dict(self.request(remote=remote), request_id=self.other)
            self.invoke("project_start", ok=False, **other)
        self.invoke("start", **self.single(req["remote"] + "-other/file.bin"))
        self.assertEqual(JobStore(self.state).ids(), [self.id, self.other])

    def test_existing_single_file_blocks_a_new_parent_project(self):
        req = self.request()
        self.invoke("start", **self.single(req["remote"] + "/nested/item.bin"))
        self.invoke("project_start", ok=False, **req)
        self.assertEqual(JobStore(self.state).ids(), [self.other])

    def test_request_ids_cannot_be_reused_between_single_and_project_jobs(self):
        req = self.request()
        self.invoke("project_start", **req)
        single = self.single("/scope/another.bin")
        self.invoke("start", ok=False, **{**single, "request_id": self.id})
        self.invoke("start", **single)
        self.invoke("project_start", ok=False, **{**self.request(remote="/scope/new"),
                                                 "request_id": self.other})
        self.assertEqual(self.invoke("status", job_id=self.id)["data"]["kind"], "project")
        self.assertEqual(self.invoke("status", job_id=self.other)["status"], "waiting")

    def test_incomplete_or_single_file_upload_cannot_authorize_readback(self):
        self.invoke("project_start", **self.request())
        self.invoke("start", **self.single("/scope/other.txt"))
        # A completed single-file upload still has no project inventory.
        store = JobStore(self.state)
        with store.control():
            single = store.read(self.other)
            single.update(status="complete", committed=3, total=3, verification="metadata")
            store.save(single)
        dest = self.local / "readback"
        for source in (self.id, self.other, "d" * 32):
            self.invoke("project_readback", request_id="c" * 32, source_job_id=source,
                        local=str(dest), ok=False)
        self.assertFalse(dest.exists())
        self.assertEqual(JobStore(self.state).ids(), [self.id, self.other])

    def seed_complete(self):
        # Simulate just the terminal receipt to exercise readback admission.
        # No synthetic cloud metadata is used to assert transfer success.
        self.invoke("project_start", **self.request())
        store = JobStore(self.state)
        with store.control():
            source = store.read(self.id)
            source.update(status="complete", reason="uploaded_metadata", verification="metadata",
                          committed=source["total"], files_complete=source["files_total"])
            store.save(source)
        return dict(request_id=self.other, source_job_id=self.id, local=str(self.local / "restore"))

    def test_completed_source_allows_fresh_scoped_readback_without_rehashing_original(self):
        req = self.seed_complete()
        self.item.write_bytes(b"changed after upload")
        for target in (self.local, self.source, self.base / "outside"):
            self.invoke("project_readback", ok=False, **{**req, "local": str(target)})
        self.invoke("project_readback", via=self.connect(cloud_root="/other"), ok=False, **req)
        self.account.return_value = (secrets.token_hex(32), self.client, self.marker)
        self.invoke("project_readback", ok=False, **req)
        self.account.return_value = (self.binding, self.client, self.marker)
        host = self.connect(allow_upload=False)
        row = self.invoke("project_readback", via=host, **req)["data"]
        self.assertEqual((row["status"], row["direction"], row["total"]), ("waiting", "download", 8))
        self.assertEqual(self.invoke("project_readback", via=self.connect(), **req)["data"], row)
        self.assertFalse(Path(req["local"]).exists())
        self.assertEqual(self.item.read_bytes(), b"changed after upload")
        self.client.list_files.assert_not_called()

    def test_catalog_tampering_blocks_readback_and_never_queues_new_job(self):
        req = self.seed_complete()
        catalog = self.state / (self.id + ".catalog")
        data = catalog.read_bytes()
        self.assertNotIn(self.item.name.encode(), data)
        catalog.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        self.account.reset_mock()
        self.invoke("project_readback", ok=False, **req)
        self.account.assert_not_called()
        self.assertEqual(JobStore(self.state).ids(), [self.id])
        self.assertFalse(Path(req["local"]).exists())

    def test_readback_cannot_write_into_its_original_project(self):
        req = self.seed_complete()
        for key, dest in ((self.other, self.source / "restored"),
                          ("c" * 32, self.source / "nested" / "copy")):
            with self.subTest(dest=dest):
                result = self.invoke("project_readback", via=self.connect(), ok=False,
                                     **{**req, "request_id": key, "local": str(dest)})
                self.assertEqual(result["code"], "project_source_overlap")
                self.assertFalse(dest.exists())
        self.assertEqual(JobStore(self.state).ids(), [self.id])
        self.assertEqual(self.item.read_bytes(), b"abc")

    def test_pause_requested_during_preflight_keeps_directory_creation_resumable(self):
        self.invoke("project_start", **self.request())

        def pause(parent):
            self.assertEqual(parent, "/scope")
            self.assertEqual(self.invoke("pause", via=self.connect(), job_id=self.id)["status"], "pausing")
            return []

        self.client.list_files.side_effect = pause
        jobs.worker(self.state, self.id, 1, external=True)
        result = self.invoke("status", via=self.connect(), job_id=self.id)
        self.assertEqual(result["status"], "paused")
        self.assertFalse(JobStore(self.state).read(self.id).get("creating_dir"))
        self.assertEqual(self.invoke("resume", via=self.connect(), job_id=self.id)["status"], "waiting")

    def test_paused_job_requires_opt_in_and_resumes_with_new_attempt(self):
        self.invoke("project_start", **self.request())
        self.assertEqual(self.invoke("pause", job_id=self.id)["status"], "paused")
        for gateway in (self.connect(allow_projects=False), self.connect(allow_upload=False),
                        self.connect(cloud_root="/other")):
            self.invoke("resume", via=gateway, job_id=self.id, ok=False)
        self.invoke("retry", job_id=self.id, ok=False)
        second = self.invoke("resume", via=self.connect(), job_id=self.id)
        self.assertEqual((second["status"], second["data"]["attempt"]), ("waiting", 2))
        self.account.reset_mock()
        jobs.worker(self.state, self.id, 1, external=True)
        self.assertEqual(self.invoke("status", job_id=self.id)["status"], "waiting")
        self.account.assert_not_called()

    def test_runner_requires_project_capability_and_matching_direction(self):
        self.invoke("project_start", **self.request())
        common = ["--jobs-dir", str(self.state), "--local-root", str(self.local),
                  "--cloud-root", "/scope"]
        with patch.object(jobs, "worker") as worker:
            for flags in (["--allow-upload"], ["--allow-projects", "--allow-download"]):
                rc, out = runner.run(runner._parse([*common, *flags, "--job-id", self.id]))
                self.assertNotEqual(rc, 0)
                self.assertFalse(out["ok"])
                rc, out = runner.run(runner._parse([*common, *flags, "--next"]))
                self.assertEqual((rc, out["status"]), (0, "idle"))
            worker.assert_not_called()
        self.assertEqual(self.invoke("status", job_id=self.id)["status"], "waiting")

    def test_changed_account_blocks_before_any_cloud_access(self):
        self.invoke("project_start", **self.request())
        self.account.return_value = (secrets.token_hex(32), self.client, self.marker)
        self.client.reset_mock()
        jobs.worker(self.state, self.id, 1, external=True)
        result = self.invoke("status", via=self.connect(), job_id=self.id)
        self.assertEqual((result["status"], result["code"]), ("blocked", "account_changed"))
        self.client.list_files.assert_not_called()
        self.invoke("retry", job_id=self.id, ok=False)
        self.invoke("resume", job_id=self.id, ok=False)

    def test_changed_source_after_queueing_stops_before_remote_write(self):
        self.invoke("project_start", **self.request())
        self.item.write_bytes(b"xyz")
        jobs.worker(self.state, self.id, 1, external=True)
        result = self.invoke("status", via=self.connect(), job_id=self.id)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["data"]["committed"], 0)
        self.assertFalse(result["retryable"])

    def test_tampering_and_relabeling_cannot_adopt_existing_project(self):
        self.invoke("project_start", **self.request())
        file = self.state / (self.id + ".job")
        envelope = json.loads(file.read_text("utf-8"))
        self.assertEqual(set(envelope), {"sealed"})
        (self.state / (self.other + ".job")).write_bytes(file.read_bytes())
        self.invoke("status", via=self.connect(), ok=False, job_id=self.other)
        envelope["sealed"] = "!" + envelope["sealed"][1:]
        file.write_text(json.dumps(envelope), encoding="utf-8")
        self.invoke("status", via=self.connect(), ok=False, job_id=self.id)
        self.invoke("resume", via=self.connect(), ok=False, job_id=self.id)


class ProcessStopped(BaseException):
    pass


class ProjectTransferTests(ProjectEnvironment):
    """Only the remote service is substituted. Use real journals, locks and publication."""

    def setUp(self):
        super().setUp()
        import bdpan_projects as projects
        import bdpan_resume_upload as up
        import bdpan_resume_download as down

        self.rows, self.payload, self.sent, self.received = {}, {}, [], []
        self.client.list_files.side_effect = lambda parent: [
            v for path, v in self.rows.items() if path.rpartition("/")[0] == parent]
        self.enterContext(patch.object(projects, "mkdir_one", self.mkdir))
        self.enterContext(patch.object(up, "_post", self.post))
        self.enterContext(patch.object(up, "_move", self.move))
        self.enterContext(patch.object(down, "_fetch", self.fetch))
        self.enterContext(patch.object(up, "PART", 2))
        self.target = self.local / "copy"

    def create(self, path, directory, size=0):
        self.assertNotIn(path, self.rows)
        row = dict(path=path, server_filename=path.rsplit("/", 1)[1],
                   fs_id=len(self.rows) + 1, isdir=int(directory), size=size)
        self.rows[path] = row
        return row

    def mkdir(self, path, token):
        return self.create(path, True)["fs_id"]

    def post(self, client, method, token, body, chunk=None):
        path = body["path"]
        if method == "precreate":
            self.assertNotIn(path, self.payload)
            self.payload[path] = b""
            return {"uploadid": "example"}
        if method == "upload":
            self.sent.append(chunk)
            self.payload[path] += chunk
            return {"md5": hashlib.md5(chunk).hexdigest()}
        self.assertEqual(method, "create")
        return self.create(path, False, len(self.payload[path]))

    def move(self, stage, dest, token):
        self.assertNotIn(dest, self.rows)
        self.rows[dest] = dict(self.rows.pop(stage), path=dest, server_filename=dest.rsplit("/", 1)[1])
        self.payload[dest] = self.payload.pop(stage)
        return {"status": "moved"}

    def fetch(self, session, token, identity, start, consume):
        path = identity[1]
        self.received.append((path, start))
        consume([self.payload[path][start:]])
        return (206 if start else 200), None

    def work(self, key, attempt=1):
        jobs.worker(self.state, key, attempt, external=True)
        return self.invoke("status", via=self.connect(), job_id=key)

    def upload(self):
        self.invoke("project_start", **self.request())
        result = self.work(self.id)
        self.assertEqual(result["status"], "complete", result)
        self.assertFalse(result["data"]["sha256_verified"])

    def restore(self):
        self.invoke("project_readback", request_id=self.other, local=str(self.target),
                    source_job_id=self.id)
        return self.work(self.other)

    def stop_at(self, key, phase, completed):
        original = JobStore.save

        def stop(store, job, **opts):
            original(store, job, **opts)
            if (job["reason"] == phase and job["files_complete"] == completed
                    and job["current_offset"] > 0):
                raise ProcessStopped
        with patch.object(JobStore, "save", stop), self.assertRaises(ProcessStopped):
            self.work(key)
        result = self.invoke("status", via=self.connect(), job_id=key)
        self.assertEqual(result["status"], "interrupted")

    def test_cross_session_both_directions_do_not_resend_completed_items(self):
        self.invoke("project_start", **self.request())
        self.stop_at(self.id, "parts", 1)
        self.assertEqual(b"".join(self.sent), b"otherab")
        self.invoke("resume", via=self.connect(), job_id=self.id)
        row = self.work(self.id, 2)["data"]
        self.assertEqual((row["files_skipped"], row["resumed_from"], row["transferred"]), (1, 7, 1))
        self.assertEqual(b"".join(self.sent), b"otherabc")
        self.source.rename(self.local / "offline")
        self.invoke("project_readback", source_job_id=self.id, request_id=self.other, local=str(self.target))
        self.stop_at(self.other, "partial", 1)
        self.invoke("resume", via=self.connect(), job_id=self.other)
        row = self.work(self.other, 2)["data"]
        self.assertEqual(row["status"], "complete")
        self.assertTrue(row["sha256_verified"])
        self.assertEqual(len(self.received), 2)
        self.assertEqual((self.target / "fixture.txt").read_bytes(), b"other")
        self.assertEqual((self.target / "nested/fixture.txt").read_bytes(), b"abc")
        self.assertTrue((self.target / "nested/empty").is_dir())

    def test_replaced_completed_file_blocks_before_sending_more(self):
        self.invoke("project_start", **self.request())
        self.stop_at(self.id, "parts", 1)
        self.rows["/scope/target/fixture.txt"]["fs_id"] = 4444
        self.invoke("resume", job_id=self.id)
        result = self.work(self.id, 2)
        self.assertEqual(result["code"], "published_file_changed")
        self.assertEqual(b"".join(self.sent), b"otherab")

    def test_unknown_merge_blocks_instead_of_replaying(self):
        def fail(client, method, token, body, chunk=None):
            result = self.post(client, method, token, body, chunk)
            if method == "create":
                raise requests.Timeout()
            return result
        self.invoke("project_start", **self.request())
        with patch("bdpan_resume_upload._post", fail):
            result = self.work(self.id)
        self.assertEqual((result["status"], result["code"]), ("blocked", "uncertain"))
        self.invoke("retry", job_id=self.id, ok=False)

    def test_same_size_remote_mutation_fails_sha256(self):
        self.upload()
        self.payload["/scope/target/fixture.txt"] = b"OTHER"
        result = self.restore()
        self.assertEqual((result["status"], result["code"]), ("blocked", "sha256"))
        self.assertFalse((self.target / "fixture.txt").exists())

    def test_directory_identity_is_checked_even_when_empty(self):
        self.upload()
        self.rows["/scope/target/nested/empty"]["fs_id"] = 456
        self.assertEqual(self.restore()["status"], "blocked")
        self.assertFalse(self.received)

    def test_nested_content_changed_during_final_reread_is_not_certified(self):
        import bdpan_verify_readback as verify
        self.upload()
        original = verify._recheck

        def mutate(path, size, digest):
            signature = original(path, size, digest)
            if path.parent.name == "nested":
                (self.target / "fixture.txt").write_bytes(b"changed")
            return signature

        with patch.object(verify, "_recheck", mutate):
            result = self.restore()
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["data"]["sha256_verified"])

    def test_uploaded_or_restored_directory_counts_exclude_the_root(self):
        self.upload()
        status = self.invoke("status", job_id=self.id)
        for result in [status, self.restore()]:
            self.assertEqual(result["data"]["directories"], 2)
            self.assertEqual(result["data"]["dirs_ready"], 2)

    def test_forged_partial_offset_does_not_advance_sealed_progress(self):
        self.upload()
        self.invoke("project_readback", source_job_id=self.id, request_id=self.other, local=str(self.target))
        self.stop_at(self.other, "partial", 0)
        checkpoint = self.state / (self.other + ".f0.checkpoint")
        doc = json.loads(checkpoint.read_text("utf-8"))
        doc["committed"] += 1
        checkpoint.write_text(json.dumps(doc), encoding="utf-8")
        self.invoke("resume", job_id=self.other)
        result = self.work(self.other, 2)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["data"]["committed"], 5)

    def test_extra_directory_blocks_readback_before_local_writes(self):
        self.upload()
        self.mkdir("/scope/target/extra", None)
        result = self.restore()
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(self.target.exists())
        self.assertFalse(self.received)
