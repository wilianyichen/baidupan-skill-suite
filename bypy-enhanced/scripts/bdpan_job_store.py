"""Crash-safe task control. No tokens, links, credentials or user-facing logs."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import stat
import time

from bdpan_download import DownloadError
from bdpan_protection import StateProtector, sync_parent
from bdpan_resume_download import _lock, _read, _regular, _save
from bdpan_transfer import _local_dir

ID = r"[0-9a-f]{16,64}"
ACTIVE = {"queued", "running", "pausing"}


class JobError(Exception):
    """Only use constant public codes."""


def require(value, code="invalid_arguments"):
    if not value:
        raise JobError(code)


@contextmanager
def lock(path, wait=0):
    if os.path.lexists(path):
        _regular(path)
    with path.open("a+b") as handle:
        _regular(path, handle)
        deadline = time.monotonic() + wait
        while True:
            try:
                _lock(handle)
                break
            except DownloadError:
                if time.monotonic() >= deadline:
                    raise JobError("busy") from None
                time.sleep(.02)
        yield


class JobStore:
    def __init__(self, root):
        self.root = Path(root)
        require(self.root.is_absolute() and ".." not in self.root.parts
                and not str(self.root).startswith(("\\\\", "//")), "invalid_job_directory")
        _local_dir(self.root)
        require(self.root.parent.is_dir() and self.root != self.root.parent, "invalid_job_directory")
        self.codec = StateProtector("baidupan-jobs-v1", self.root)
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.validate_root()

    def validate_root(self):
        _local_dir(self.root)
        st = self.root.lstat()
        require(stat.S_ISDIR(st.st_mode), "invalid_job_directory")
        if os.name != "nt":
            require(st.st_uid == os.geteuid() and stat.S_IMODE(st.st_mode) == 0o700,
                    "private_directory_required")

    def control(self):
        self.validate_root()
        return lock(self.root / "control.lock", wait=5)

    def file(self, key, suffix):
        require(type(key) is str and re.fullmatch(ID, key))
        return self.root / (key + suffix)

    def lease(self, key):
        return lock(self.file(key, ".worker.lock"))

    def ids(self):
        return sorted(p.name[:-4] for p in self.root.iterdir()
                      if re.fullmatch(ID + r"\.job", p.name))

    def read(self, key):
        path = self.file(key, ".job")
        require(os.path.lexists(path), "job_missing")
        record = _read(path)
        job = json.loads(self.codec.open(record["sealed"]))
        require(job["version"] == 1 and job["job_id"] == key
                and job["store"] == str(self.root), "job_identity_changed")
        return job

    def save(self, job, *, new=False):
        path = self.file(job["job_id"], ".job")
        job["updated_at"] = int(time.time())
        payload = json.dumps(job, separators=(",", ":"), ensure_ascii=False).encode()
        sealed = self.codec.seal(payload)
        require(len(sealed) < 64000, "job_too_large")
        _save(path, None if new else _read(path), {"sealed": sealed})
        sync_parent(path)

    def reconcile(self, job):
        """Held under the control lock. OS lease, not PID existence, proves a live worker."""
        if job["status"] not in ACTIVE:
            return
        try:
            with self.lease(job["job_id"]):
                pass
        except JobError as exc:
            if str(exc) == "busy":
                return
            raise
        if job["status"] == "queued" and time.time() - job["updated_at"] < 30:
            return
        job.update(status="interrupted", reason="worker_stopped")
        self.save(job)
