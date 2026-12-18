"""Single-consumption queue runner tests with encrypted records and no live account."""
from contextlib import redirect_stdout, redirect_stderr
import io
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "bypy-enhanced/scripts"
sys.path[:0] = [str(SCRIPTS), str(ROOT)]
import bdpan_jobs as jobs
import bdpan_runner as runner
from bdpan_job_store import JobStore


@unittest.skipUnless(sys.platform == "linux" or os.name == "nt", "Platform state provider")
class RunnerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.local = self.base / "samples"
        self.local.mkdir()
        self.root = self.base / "jobs"
        private = self.base / "private"
        private.mkdir(mode=0o700)
        key = private / "state.key"
        key.write_bytes(secrets.token_bytes(32))
        if os.name != "nt":
            key.chmod(0o600)
        env = patch.dict(os.environ, {
            "HOME": str(self.base), "USERPROFILE": str(self.base),
            "BDPAN_STATE_KEY_FILE": str(key), "BYPY_CONFIG_DIR": "",
            "BYPY_TOKEN_FILE": str(private / "absent")})
        env.start()
        self.addCleanup(env.stop)
        guard = patch.object(jobs, "_account", side_effect=AssertionError("account"))
        account = guard.start()
        self.addCleanup(guard.stop)
        self.addCleanup(account.assert_not_called)
        self.store = JobStore(self.root)
        self.opts = ["--jobs-dir", str(self.root), "--local-root", str(self.local),
                     "--cloud-root", "/samples"]
        self.marker = "sensitive-fixture"
        self.sha = secrets.token_hex(32)

    def seed(self, char, **changes):
        key = char * 32
        job = dict(version=1, job_id=key, store=str(self.root), local_root=str(self.local),
                   local=str(self.local / self.marker), remote="/samples/" + self.marker,
                   cloud_root="/samples", attempt=1, retries=0, status="waiting", limit=None,
                   direction="download", reason="waiting", account=self.marker, sha256=self.sha,
                   committed=0, transferred=0, resumed_from=None, verification="none",
                   sha256_verified=False, http_status=None, total=None)
        with self.store.control():
            self.store.save({**job, **changes}, new=True)
        return key

    def invoke(self, *args, expected=0):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            rc = runner.main([*self.opts, *args])
        self.assertEqual(rc, expected)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(len(stdout.getvalue().splitlines()), 1)
        for value in (self.marker, self.sha, self.base.name):
            self.assertNotIn(value, stdout.getvalue())
        return json.loads(stdout.getvalue())

    def transfer(self, store, job, progress):
        # Worker events occur after the runner has released the control lock.
        print(self.marker, file=sys.stderr)
        progress("partial", 0, 6)
        progress("partial", 3, 6)
        return dict(sha256=self.sha, sha256_verified=True, bytes=6, http_status=200,
                    resumed_from=0, transferred=6, output=self.marker)

    def test_next_consumes_exactly_one_matching_job_and_never_replays(self):
        self.seed("1", direction="upload")
        self.seed("2", cloud_root="/other")
        self.seed("3", local_root=str(self.base))
        self.seed("4", status="paused")
        first, second = self.seed("5"), self.seed("6")
        with patch.object(jobs, "_transfer", side_effect=self.transfer) as transfer:
            result = self.invoke("--allow-download", "--next")
            self.assertEqual(result["status"], "complete")
            self.assertEqual(result["data"]["job_id"], first)
            self.assertEqual(self.store.read(second)["status"], "waiting")
            self.invoke("--allow-download", "--job-id", first, expected=1)
            self.assertEqual(transfer.call_count, 1)

    def test_explicit_id_and_direction_do_not_fall_back_to_other_jobs(self):
        upload = self.seed("1", direction="upload")
        other = self.seed("2", cloud_root="/other")
        target = self.seed("3", limit=3)
        with patch.object(jobs, "_transfer", side_effect=self.transfer) as transfer:
            for key in (upload, other):
                self.invoke("--job-id", key, "--allow-download", expected=1)
            transfer.assert_not_called()
            result = self.invoke("--job-id", target, "--allow-download")
            self.assertEqual(result["status"], "paused")
            self.assertEqual(result["data"]["committed"], 3)
            idle = self.invoke("--next", "--allow-download")
            self.assertEqual(idle["status"], "idle")
            self.assertEqual(transfer.call_count, 1)

    def test_bad_options_and_untrusted_diagnostics(self):
        key = self.seed("a")
        self.invoke("--next", expected=2)
        self.invoke("--allow-upload", "--next", "--job-id", key, expected=2)
        self.invoke("--allow-download", "--job-id", self.marker, expected=2)
        with patch.object(jobs, "worker", side_effect=RuntimeError(self.marker)):
            out = self.invoke("--job-id", key, "--allow-download", expected=1)
        self.assertEqual(out["code"], "runner_unavailable")

    def test_empty_queue_in_an_independent_process(self):
        res = subprocess.run([sys.executable, "-I", "-B", str(SCRIPTS / "bdpan_runner.py"),
                              *self.opts, "--allow-download", "--next"],
                             cwd=self.base, stdin=subprocess.DEVNULL, capture_output=True,
                             timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(res.returncode, 0)
        self.assertFalse(res.stderr)
        self.assertEqual(json.loads(res.stdout)["status"], "idle")
