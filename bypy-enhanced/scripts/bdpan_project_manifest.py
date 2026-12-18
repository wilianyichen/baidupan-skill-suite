"""Offline project inventory. Reject incomplete trees before hashing any file."""
import hashlib
import json
import os
from pathlib import Path
import stat

from bdpan_arrival import _key
from bdpan_download import DownloadError
from bdpan_job_store import JobError, require
from bdpan_resume_download import _regular
from bdpan_tools import _safe_component, cloud_path, local_path


MAX_FILES = 10000
MAX_DIRECTORIES = 999


def _component(name):
    _safe_component(name)
    require(not _key(name).startswith(".bdpan-"), "reserved_name")


def _signature(info):
    # Detect concurrent changes within one scan. Times never enter the plan.
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def _inventory(base, remote):
    directories = {}
    files = {}
    pending = [base]
    while pending:
        parent = pending.pop()
        local_path(parent, base, kind="directory")
        directories[parent] = _signature(parent.lstat())
        seen = set()
        # scandir raises on unreadable directories. Never skip inaccessible nodes.
        with os.scandir(parent) as entries:
            for entry in entries:
                name = entry.name
                _component(name)
                key = _key(name)
                require(key not in seen, "project_path_collision")
                seen.add(key)
                path = parent / name
                relative = path.relative_to(base).as_posix()
                cloud_path(remote + "/" + relative, remote, file=True)
                # DirEntry.stat() can return zero inode/device fields on Windows.
                info = path.lstat()
                if stat.S_ISDIR(info.st_mode):
                    require(len(directories) + len(pending) <= MAX_DIRECTORIES,
                            "project_directory_limit")
                    pending.append(local_path(path, base, kind="directory"))
                else:
                    require(len(files) < MAX_FILES, "project_file_limit")
                    local_path(path, base, kind="file")
                    require(info.st_size > 0, "project_empty_file")
                    files[relative] = _signature(info)
    require(files, "project_empty")
    return directories, files


def _scan(local, local_root, remote, cloud_root):
    root = local_path(local_root, kind="directory")
    base = local_path(local, root, kind="directory")
    require(base != root, "project_root_required")
    cloud_path(remote, cloud_path(cloud_root), file=True)
    for name in (*base.parts[1:], *remote.split("/")[1:]):
        _component(name)

    directories, signatures = _inventory(base, remote)
    files = []
    for relative in sorted(signatures):
        path = local_path(base / relative, base, kind="file")
        expected = signatures[relative]
        with path.open("rb") as handle:
            require(_signature(_regular(path, handle)) == expected, "project_changed")
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
            current = _regular(path, handle)
            require(_signature(current) == expected, "project_changed")
        files.append(dict(path=relative, size=current.st_size, sha256=digest))

    # Include empty directories and changes made while hashing later siblings.
    for path, signature in directories.items():
        require(_signature(path.lstat()) == signature, "project_changed")
    for relative, signature in signatures.items():
        require(_signature((base / relative).lstat()) == signature, "project_changed")
    names = sorted(p.relative_to(base).as_posix() for p in directories if p != base)
    plan = dict(version="baidupan.project.v1", local=str(base), remote=remote,
                directories=names, files=files)
    encoded = json.dumps(plan, sort_keys=True, ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8")
    return dict(directories=names, files=files, bytes=sum(f["size"] for f in files),
                digest=hashlib.sha256(encoded).hexdigest())


def scan(local: Path, local_root: Path, remote: str, cloud_root: str) -> dict:
    """Return an ordered, scope-bound snapshot without opening network credentials."""
    try:
        return _scan(local, local_root, remote, cloud_root)
    except (DownloadError, OSError, ValueError, RuntimeError):
        raise JobError("project_scan_denied") from None
