"""Bounded, read-only document search. Paths are data, never executable instructions."""
from collections import Counter, deque
import hashlib
import importlib.util
import io
from pathlib import PurePosixPath
import re
import subprocess

import requests

from bdpan_arrival import ArrivalError, _external, _key
import bdpan_discover as discover
import bdpan_download as download
from bdpan_target import Problem, validate_destination
from bdpan_xpan_share import Client, _more, check_row_status

# default, upper bound. Count all attempted reads, including failed downloads.
_BUDGETS = {
    "max_files": (10, 100), "max_bytes": (8 << 20, 64 << 20),
    "max_dirs": (10, 100), "max_entries": (200, 2000), "limit": (10, 100),
}
_TEXT = {".txt", ".md"}
_FORMATS = _TEXT | discover._OFFICE | {".pdf"}
_NEWLINE = re.compile(r"\r\n|[\r\n\v\f\x1c-\x1e\x85\u2028\u2029]")


def add_arguments(parser):
    parser.add_argument("remote_root", help="网盘绝对目录，禁止裸根目录")
    parser.add_argument("keyword", help="区分大小写的单行字面量，最多 128 个字符")
    parser.add_argument("--recursive", action="store_true", help="搜寻子目录")
    for name, (default, maximum) in _BUDGETS.items():
        parser.add_argument("--" + name.replace("_", "-"), type=int, default=default,
                            help=f"默认 {default}，允许 1–{maximum}")


def _require(ok):
    if not ok:
        raise ValueError("invalid_text_search")


def _validate(args):
    root = args.remote_root
    _require(isinstance(root, str) and root != "/" and len(root) <= 1024)
    try:
        validate_destination(root)
    except ArrivalError:
        raise ValueError("invalid_search_root") from None
    word = args.keyword
    _require(isinstance(word, str) and word.strip() and len(word) <= 128 and
             not re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff\u2028\u2029]", word))
    for name, (_, maximum) in _BUDGETS.items():
        n = getattr(args, name)
        _require(type(n) is int and 1 <= n <= maximum)


def _page(data, parent, limit, seen_paths, seen_ids, token):
    _require(isinstance(data, dict) and ("errno" in data or "error_code" in data)
             and str(data.get("errno", 0)) == "0"
             and str(data.get("error_code", 0)) == "0")
    for key in ("has_more", "hasmore"):
        if key in data:
            _require(str(data[key]) in ("0", "1"))
    if "has_more" in data and "hasmore" in data:
        _require(str(data["has_more"]) == str(data["hasmore"]))
    rows = data.get("list")
    _require(isinstance(rows, list) and len(rows) <= limit)
    try:
        more = _more(data, len(rows), limit)
        checked = []
        for raw in rows:
            check_row_status(raw)
            row = discover.clean_row(raw)
            _require(all(str(raw.get(k, 0)) == "0" for k in ("errno", "error_code")))
            path = row["path"]
            _require(len(path) <= 1024 and path.rpartition("/")[0] == parent
                     and token not in path and not re.search(
                         r"(?i)(access_token|refresh_token|client_secret|bduss)\s*=", path))
            validate_destination(path)
            key = _key(path)
            _require(key not in seen_paths and row["fs_id"] not in seen_ids)
            seen_paths.add(key)
            seen_ids.add(row["fs_id"])
            checked.append(row)
        return checked, more
    except (ArrivalError, discover.Invalid, Problem):
        raise ValueError("invalid_directory_page") from None


def _files(args, pager, token, stats, reasons, matches):
    def exhausted():
        if len(matches) == args.limit:
            reasons["result_budget"] += 1
            return True
        if stats["attempted_files"] == args.max_files:
            reasons["file_budget"] += 1
            return True
        return False

    pending = deque([args.remote_root])
    seen_paths, seen_ids = set(), set()
    while pending:
        if stats["directories"] >= args.max_dirs:
            reasons["directory_budget"] += 1
            return
        parent = pending.popleft()
        start = 0
        while True:
            if exhausted():
                return
            limit = min(100, args.max_entries - stats["entries"])
            if limit == 0:
                reasons["entry_budget"] += 1
                return
            if stats["pages"] >= 200:
                reasons["page_budget"] += 1
                return
            if start == 0:
                stats["directories"] += 1
            stats["pages"] += 1
            try:
                data = _external("listing_failed", pager, parent, start, limit)
            except ArrivalError:
                reasons["listing_failed"] += 1
                return
            rows, more = _page(data, parent, limit, seen_paths, seen_ids, token)
            stats["entries"] += len(rows)
            for row in rows:
                if row["isdir"]:
                    if args.recursive:
                        pending.append(row["path"])
                elif exhausted():
                    return
                else:
                    yield row
            if not more:
                break
            start += len(rows)


def _read(session, row, token):
    identity = download._identity(row)
    link = download._meta(session, identity, token)
    with io.BytesIO() as output:
        digest = download._stream(session, link, token, output, row["size"])
        data = output.getvalue()
    _require(len(data) == row["size"] and hashlib.sha256(data).hexdigest() == digest)
    return data


def _locate(text, keyword):
    offset = text.find(keyword)
    if offset < 0:
        return None
    line, start = 1, 0
    for match in _NEWLINE.finditer(text, 0, offset):
        line += 1
        start = match.end()
    return dict(line=line, column=offset - start + 1)


def run(args, list_files, get_token):
    """Inject a (parent, start, limit) page reader for tests. Do not list whole trees."""
    _validate(args)
    token = _external("authorization_required", get_token)
    _require(isinstance(token, str) and token.strip())
    pager = list_files
    if pager is None:
        client = Client(token)

        def pager(parent, start, limit):
            return client._request("directory", dict(dir=parent, start=start, limit=limit, web=1))

    matches, reasons = [], Counter()
    stats = dict(directories=0, pages=0, entries=0, attempted_files=0, reserved_bytes=0,
                 downloaded_bytes=0, scanned_files=0)
    with requests.Session() as session:
        session.trust_env = False
        for row in _files(args, pager, token, stats, reasons, matches):
            size = row["size"]
            ext = PurePosixPath(row["path"]).suffix.lower()
            if ext not in _FORMATS:
                reasons["unsupported_format"] += 1
                continue
            if size > discover._MAX_FILE:
                reasons["file_too_large"] += 1
                continue
            if stats["reserved_bytes"] + size > args.max_bytes:
                reasons["byte_budget"] += 1
                continue
            if ext not in _TEXT:
                module = "pypdf" if ext == ".pdf" else "defusedxml"
                if importlib.util.find_spec(module) is None:
                    reasons["parser_unavailable"] += 1
                    continue
            stats["attempted_files"] += 1
            stats["reserved_bytes"] += size
            try:
                data = _read(session, row, token)
            except download.DownloadError as exc:
                if exc.code in {"identity", "link", "redirect", "size"}:
                    raise ValueError("untrusted_download") from None
                reasons["download_failed"] += 1
                break  # Do not keep requesting files after an authorization refusal.
            except (requests.RequestException, OSError):
                reasons["download_failed"] += 1
                break
            stats["downloaded_bytes"] += size
            try:
                body = discover.extract(data, ext)
            except (discover.Invalid, UnicodeError, OSError, subprocess.SubprocessError):
                reasons["extraction_failed"] += 1
                continue
            if ext not in _TEXT:
                # Structured documents can contain images, annotations and omitted text.
                reasons["extraction_partial"] += 1
                body = body[:discover._MAX_TEXT]
            stats["scanned_files"] += 1
            location = _locate(body, args.keyword)
            if location:
                matches.append(dict(relative_path=row["path"][len(args.remote_root) + 1:],
                                    **location))
    return dict(complete=not reasons, matches=matches, reason_counts=dict(reasons), stats=stats,
                recursive=args.recursive, untrusted_paths=True)
