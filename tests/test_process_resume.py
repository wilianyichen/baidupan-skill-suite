"""Kill a real uploader between parts and restart it. The provider is a local double."""
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import requests

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[1] / "bypy-enhanced/scripts"))
import bdpan_resume_upload as upload


def child():
    # The only IPC is a private temporary directory. Neither worker sees live credentials.
    root = Path.cwd()
    rows = []
    source = root / "sample.bin"
    state = root / "resume.json"
    expected = hashlib.sha256(source.read_bytes()).hexdigest()
    marker = "synthetic-upload-id"

    def post(client, method, token, body, chunk=None):
        if method == "precreate":
            (root / "session").touch(exist_ok=False)
            return {"uploadid": marker}
        if body["uploadid"] != marker:
            raise AssertionError("lost upload session")
        if method == "upload":
            seq = int(body["partseq"])
            if seq == 1 and not (root / "blocked").exists():
                (root / "blocked").touch(exist_ok=False)
                time.sleep(60)
                raise AssertionError("test harness did not kill worker")
            # Any duplicate acknowledged part fails with FileExistsError.
            with (root / f"part{seq}").open("xb") as handle:
                handle.write(chunk)
            return {"md5": hashlib.md5(chunk).hexdigest()}
        if method != "create":
            raise AssertionError("unexpected upload phase")
        rows.append(dict(path=body["path"], fs_id=7, size=source.stat().st_size, isdir=0))
        return rows[0]

    def move(stage, dest, token):
        if rows[0]["path"] != stage:
            raise AssertionError("unexpected stage")
        rows[0]["path"] = dest
        return {"status": "moved"}

    with patch.object(requests.Session, "request", side_effect=AssertionError("network")), \
            patch.object(upload, "_post", post), patch.object(upload, "_move", move):
        receipt = upload.send(source, "/sandbox/sample.bin", lambda _: list(rows),
                              lambda: "dummy", state, expected)
    print(json.dumps({k: receipt[k] for k in ("resumed_from", "transferred", "content_verified")}))


@unittest.skipUnless(sys.platform == "linux" or os.name == "nt", "Platform state provider")
class RestartTests(unittest.TestCase):
    def test_worker_killed_after_first_acknowledgement(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            private = root / "private"
            private.mkdir(mode=0o700)
            key = private / "state.key"
            key.write_bytes(secrets.token_bytes(32))
            if sys.platform == "linux":
                key.chmod(0o600)
            env = {k: v for k, v in os.environ.items()
                   if k.upper() in {"PATH", "WINDIR", "SYSTEMDRIVE", "SYSTEMROOT", "LANG"}}
            env.update(HOME=folder, USERPROFILE=folder, TEMP=folder, TMP=folder, TMPDIR=folder,
                       BDPAN_STATE_KEY_FILE=str(key), BYPY_TOKEN_FILE=str(root / "absent"))
            original = b"x" * upload.PART + b"end of sample"
            (root / "sample.bin").write_bytes(original)
            command = [sys.executable, "-I", "-B", "-X", "utf8", str(HERE), "--worker"]
            kwargs = dict(cwd=root, env=env, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            with subprocess.Popen(command, stdout=subprocess.DEVNULL, **kwargs) as proc:
                try:
                    deadline = time.monotonic() + 30
                    while not (root / "blocked").exists():
                        self.assertIsNone(proc.poll(), "upload worker stopped before checkpoint")
                        self.assertLess(time.monotonic(), deadline, "checkpoint not reached")
                        time.sleep(.03)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait(timeout=10)
                self.assertNotEqual(proc.returncode, 0)
            saved = (root / "resume.json").read_text(encoding="utf8")
            self.assertNotIn("synthetic-upload-id", saved)
            self.assertEqual(json.loads(saved)["committed"], upload.PART)
            self.assertFalse((root / "part1").exists())
            resumed = subprocess.run(command, stdout=subprocess.PIPE, timeout=30, **kwargs)
            self.assertEqual(resumed.returncode, 0)
            self.assertEqual(json.loads(resumed.stdout), dict(resumed_from=upload.PART,
                             transferred=len(original) - upload.PART, content_verified=False))
            self.assertEqual((root / "part0").read_bytes() + (root / "part1").read_bytes(), original)


if __name__ == "__main__" and sys.argv[1:] == ["--worker"]:
    child()
