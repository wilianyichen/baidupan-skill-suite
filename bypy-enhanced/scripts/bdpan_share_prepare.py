"""Read-only two-pass preparation for an independent sharing service.

The XPAN grant is used only for account and directory metadata. This module
does not send a share request, look up an MCP service, or generate a password.
"""
import hashlib
import hmac
import json
import re

from bdpan_arrival import ArrivalError, _external, _key
from bdpan_discover import Invalid, clean_row, cloud
from bdpan_target import Problem, need, validate_destination
from bdpan_xpan_share import Client, decimal


def add_arguments(parser):
    parser.add_argument("paths", nargs="+", help="1–20 个精确的网盘文件绝对路径")
    parser.add_argument("--days", type=int, choices=(1, 7, 30), default=7)
    parser.add_argument("--approved-sha256", help="用户已确认的初次计划摘要，重新读取元数据后交接")


def _validate(args):
    paths = args.paths
    need(isinstance(paths, (list, tuple)) and 1 <= len(paths) <= 20
         and type(args.days) is int and args.days in (1, 7, 30), "share_invalid_request")
    approved = args.approved_sha256
    need(approved is None or isinstance(approved, str) and re.fullmatch("[0-9a-f]{64}", approved),
         "share_invalid_request")
    spellings = {}
    files = set()
    parents = {}
    for path in paths:
        try:
            validate_destination(cloud(path))
        except (Invalid, ArrivalError):
            raise Problem("share_invalid_request") from None
        need(len(path) <= 1000, "share_invalid_request")
        parts = path[1:].split("/")
        key = ()
        for part in parts:
            key += (_key(part),)
            need(spellings.setdefault(key, part) == part, "share_ambiguous")
        need(key not in files, "share_ambiguous")
        files.add(key)
        directory, _, name = path.rpartition("/")
        parents.setdefault(directory or "/", {})[_key(name)] = path
    need(not any(key[:n] in files for key in files for n in range(1, len(key))),
         "share_ambiguous")
    return parents


def _version(raw):
    # These are provider hints. They are neither readback nor content verification.
    version = {}
    for field in ("server_mtime", "local_mtime", "mtime", "server_ctime", "local_ctime", "ctime"):
        value = raw.get(field)
        if value is not None:
            need(re.fullmatch("[0-9]{1,20}", str(value)), "share_invalid_metadata")
            version[field] = int(value)
    for field in ("md5", "server_md5"):
        value = raw.get(field)
        if value is not None and value != "":
            need(isinstance(value, str) and re.fullmatch("[A-Za-z0-9_=-]{1,128}", value),
                 "share_invalid_metadata")
            version[field] = value
    need(any(version.get(k) for k in ("server_mtime", "mtime", "md5", "server_md5")),
         "share_invalid_metadata")
    return version


def _collect(client, parents):
    selected = {}
    identities = set()
    for parent, wanted in parents.items():
        for raw in client.list_files(parent):
            try:
                row = clean_row(raw)
            except Invalid:
                raise Problem("share_invalid_metadata") from None
            path, fid = row["path"], row["fs_id"]
            need((path.rpartition("/")[0] or "/") == parent, "share_invalid_metadata")
            need(fid not in identities, "share_ambiguous")
            identities.add(fid)
            expected = wanted.get(_key(row["server_filename"]))
            if expected is None:
                continue
            need(path == expected and path not in selected, "share_ambiguous")
            need(raw.get("server_filename") == row["server_filename"], "share_invalid_metadata")
            need(not row["isdir"], "share_file_required")
            selected[path] = dict(path=path, fs_id=fid, size=row["size"], version=_version(raw))
        need(all(path in selected for path in wanted.values()), "share_missing")
    return selected


def run(args, get_token):
    """Return only a preview on the first pass. Never print credentials or invoke tools."""
    parents = _validate(args)
    try:
        grant = _external("share_authorization_required", get_token)
    except ArrivalError:
        raise Problem("share_authorization_required") from None
    client = Client(grant)
    account = decimal(client.identity())
    selected = _collect(client, parents)
    files = [selected[path] for path in args.paths]
    payload = dict(schema="share-prepare-v1", tool="file_sharelink_set", account=account,
                   days=args.days, files=files)
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    approved = args.approved_sha256 is not None
    result = dict(executed=False, handoff_ready=approved, requires_confirmation=True,
                  plan_sha256=digest, days=args.days, content_verified=False,
                  files=[dict(path=f["path"], size=f["size"], version_fields=sorted(f["version"]))
                         for f in files])
    if approved:
        need(hmac.compare_digest(digest, args.approved_sha256), "share_changed")
        binding = f"baidupan-share-account-v1:{digest}:{account}".encode("ascii")
        # The service can default a missing password. Deliberately do not emit
        # directly callable argument names, even as a nested object.
        result["handoff"] = dict(
            tool="file_sharelink_set", callable=False,
            account_check_sha256=hashlib.sha256(binding).hexdigest(),
            requires_same_account_check=True, requires_separate_random_pwd=True,
            fields=dict(fsid_list_json=json.dumps([f["fs_id"] for f in files],
                                                  separators=(",", ":")),
                        period_days=args.days))
    return result
