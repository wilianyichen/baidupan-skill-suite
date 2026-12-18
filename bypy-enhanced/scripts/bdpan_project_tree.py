"""Project directory creation and strict cloud-prefix reconciliation."""
import re
import hashlib

import requests

from bdpan_arrival import _key, _manifest
from bdpan_forest import _entry
from bdpan_job_store import JobError, require
from bdpan_resume_upload import XPAN
from bdpan_target import Problem, validate_destination
from bdpan_xpan_share import check_row_status


def mkdir_one(path: str, token: str) -> int:
    """Submit one mkdir for an already scoped, absent path. Never adopt an existing entry."""
    try:
        validate_destination(path)
        require(path != "/" and len(path) <= 1024)
        with requests.Session() as session:
            session.trust_env = False
            with session.post(XPAN, params={"method": "create", "access_token": token},
                              data={"path": path, "isdir": "1", "rtype": "0"},
                              headers={"User-Agent": "pan.baidu.com"},
                              timeout=(10, 40), allow_redirects=False) as response:
                require(response.status_code == 200)
                result = response.json()
        check_row_status(result)
        require(type(result.get("errno")) is int and result["errno"] == 0)
        require(result.get("path") == path and str(result.get("isdir", 1)) == "1")
        fid = str(result.get("fs_id"))
        require(re.fullmatch(r"[1-9][0-9]{0,31}", fid))
        return int(fid)
    except (Exception, SystemExit):
        raise JobError("mkdir_uncertain") from None


def _expected(remote, plan, completed, stage):
    validate_destination(remote)
    require(remote != "/" and len(remote) <= 1024)
    dirs, files = plan["directories"], plan["files"]
    require(isinstance(dirs, list) and isinstance(files, list) and files)
    require(type(completed) is int and 0 <= completed <= len(files))
    entries = dict.fromkeys(dirs)
    for item in files:
        entries[item["path"]] = item["size"]
        require(item["size"] is not None)
    require(len(entries) == len(dirs) + len(files))
    _manifest(entries)  # Check each ancestor, duplicate normalized names and unsafe components.
    for rel in entries:
        path = validate_destination(remote + "/" + rel)
        require(len(path) <= 1024 and not _key(rel.rsplit("/", 1)[-1]).startswith(".bdpan-"))
    expected = {item["path"]: item["size"] for item in files[:completed]}
    if stage is not None:
        require(completed < len(files))
        current = files[completed]
        parent = (remote + "/" + current["path"]).rpartition("/")[0]
        directory, _, name = stage.rpartition("/")
        require(directory == parent and re.fullmatch(r"\.bdpan-stage-[0-9a-f]{32}", name))
        expected[stage[len(remote) + 1:]] = current["size"]
    return set(dirs), expected


def inspect_tree(list_files, remote: str, plan: dict, completed: int, *, stage=None,
                 directory_ids=None) -> dict[str, int]:
    """Check exactly the committed prefix and planned directories. No content proof."""
    try:
        dirs, expected = _expected(remote, plan, completed, stage)
    except Exception:
        raise JobError("invalid_project_plan") from None

    seen_dirs = {""}
    seen_paths, seen_ids = set(), set()
    published = {}
    folder_ids = {}
    try:
        if directory_ids is not None:
            parent = remote.rpartition("/")[0]
            require(parent)
            matches = [row for row in list_files(parent) if _key(row["path"]) == _key(remote)]
            require(len(matches) == 1)
            check_row_status(matches[0])
            fid, node = _entry(parent, matches[0])
            require(node["isdir"] and node["path"] == remote)
            folder_ids[""] = fid
            seen_ids.add(fid)
        # No provider-supplied path controls the next listing. Require each parent
        # to have returned its planned child before descending into that child.
        for directory in ["", *sorted(dirs)]:
            require(directory in seen_dirs)
            parent = remote + "/" + directory if directory else remote
            rows = list_files(parent)
            require(isinstance(rows, (list, tuple)))
            for row in rows:
                check_row_status(row)
                fid, node = _entry(parent, row)
                rel = node["path"][len(remote) + 1:]
                require(rel not in seen_paths and fid not in seen_ids)
                seen_paths.add(rel)
                seen_ids.add(fid)
                if node["isdir"]:
                    require(rel in dirs)
                    seen_dirs.add(rel)
                    folder_ids[rel] = fid
                else:
                    require(rel in expected and expected[rel] == node["size"])
                    if node["path"] != stage:
                        published[rel] = fid
        require(len(published) == completed)
        if directory_ids is not None:
            chain = hashlib.sha256()
            for directory in ["", *sorted(dirs)]:
                chain.update(str(folder_ids[directory]).encode("ascii") + b"\0")
            require(chain.hexdigest() == directory_ids)
    except (Exception, SystemExit) as exc:
        if isinstance(exc, Problem) and exc.code == "directory_transport":
            raise Problem("directory_transport") from None
        raise JobError("project_tree_mismatch") from None
    return published
