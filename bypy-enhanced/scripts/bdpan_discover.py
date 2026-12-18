"""Scoped XPAN keyword search, local document previews, offline-only share plans.

Reference: baidu-netdisk/baidu-drive-sdk-go, baidudriver/api/file_info.go,
KeywordSearch. The API requests one set of 500 candidates. No implicit global
search, recursive fallback, custom cookies, sharing requests or task retries.
"""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import zipfile

_SEARCH = "https://pan.baidu.com/rest/2.0/xpan/file"
_MAX_FILE = 4 * 1024 * 1024
_MAX_TEXT = 1024 * 1024
_OFFICE = {".docx", ".pptx", ".xlsx"}


class Invalid(Exception):
    """Fixed messages only. Never attach raw transport or parser errors."""


def require(ok, message):
    if not ok:
        raise Invalid(message)


def cloud(path, root=False):
    require(isinstance(path, str) and path.startswith("/") and
            not re.search(r"[\x00-\x1f\x7f\\]", path) and
            not re.search(r"%(?:2e|2f|5c|25)", path, re.I) and
            ((root and path == "/") or
             not set(path[1:].split("/")).intersection({"", ".", "..", "~"})),
            "请提供明确、无跳转的网盘绝对路径")
    return path


def number(n):
    require(re.fullmatch("[0-9]{1,20}", str(n)), "清单缺少有效整数")
    return int(n)


def clean_row(row, require_string=False):
    require(isinstance(row, dict), "结果条目格式错误")
    p = cloud(row.get("path"))
    name = p.rsplit("/", 1)[1]
    require(all(row.get(key) in (None, "", name)
                for key in ("server_filename", "filename", "file_name")), "名称与路径不一致")
    fid = row.get("fs_id")
    require(not require_string or isinstance(fid, str), "转存清单的 fs_id 必须是十进制字符串")
    require(re.fullmatch(r"[1-9][0-9]{0,19}", str(fid)), "文件标识无效")
    kind = number(row.get("isdir"))
    require(kind in (0, 1), "条目类型无效")
    size = number(row.get("size", 0 if kind else None))
    return dict(path=p, server_filename=name, fs_id=str(fid), isdir=kind, size=size)


def unique(rows):
    paths = [r["path"] for r in rows]
    ids = [r["fs_id"] for r in rows]
    require(len(set(paths)) == len(set(ids)) == len(rows), "清单含重复标识或路径")
    return rows


def search(root, key, limit, recursive, get_token):
    import requests
    root = cloud(root.removesuffix("/") if root != "/" else "/", root=True)
    require(1 <= limit <= 500 and key.strip() and len(key) <= 30 and
            not re.search(r"[\x00-\x1f\x7f]", key), "关键词限 1–30 字符，返回上限为 1–500")
    params = dict(method="search", dir=root, key=key, recursion=int(recursive),
                  num=500, access_token=get_token())
    with requests.Session() as session:
        session.trust_env = False
        with session.get(_SEARCH, params=params, timeout=(12, 35),
                         allow_redirects=False) as r:
            require(r.status_code == 200, "搜索请求被拒绝 HTTP " + str(int(r.status_code)))
            obj = r.json()
    require(isinstance(obj, dict), "搜索响应格式无效")
    for code in (obj.get("errno"), obj.get("error_code", 0)):
        require(re.fullmatch(r"-?[0-9]{1,8}", str(code)), "搜索响应缺少有效状态")
        require(int(code) == 0, "搜索接口错误 " + str(int(code)))
    raw = obj.get("list")
    require(isinstance(raw, list) and len(raw) <= 500, "搜索列表格式或数量异常")
    more = obj.get("has_more")
    require(more is None or more in (0, 1, "0", "1"), "搜索翻页标志异常")
    rows = unique([clean_row(x) for x in raw])
    prefix = root.rstrip("/") + "/"
    require(all(x["path"].startswith(prefix) and
                (recursive or "/" not in x["path"][len(prefix):]) for x in rows),
            "服务端返回范围外的候选，已停止且不输出结果")
    return dict(source="xpan-search", root=root, recursive=recursive, count=min(len(rows), limit),
                candidates=len(rows), server_has_more=None if more is None else bool(int(more)),
                truncated=len(rows) > limit or more in (1, "1") or len(rows) == 500,
                exhaustive=False, entries=rows[:limit])


def _office(data, ext):
    """Read selected text nodes only, no ZIP extraction, external XML or macros."""
    from defusedxml.ElementTree import fromstring

    def tag(n):
        return n.tag.rsplit("}", 1)[-1]

    def text(node):
        return "".join(t.text or "" for t in node.iter() if tag(t) == "t")

    patterns = {".docx": r"word/document\.xml", ".pptx": r"ppt/slides/slide[1-9][0-9]*\.xml",
                ".xlsx": r"xl/worksheets/sheet[1-9][0-9]*\.xml"}
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        infos = z.infolist()
        require(0 < len(infos) <= 1024 and
                len({i.filename.casefold() for i in infos}) == len(infos) and
                sum(i.file_size for i in infos) <= 24 << 20, "Office 压缩包超限或含重复路径")
        for i in infos:
            require(i.orig_filename == i.filename and not i.filename.startswith("/") and
                    "\\" not in i.filename and ".." not in i.filename.split("/") and
                    i.file_size <= 4 << 20 and i.file_size <= 150 * max(i.compress_size, 1) and
                    i.compress_type in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED) and
                    not i.flag_bits & 1, "Office 成员路径、压缩率、加密或大小异常")

        def xml(name):
            with z.open(name) as f:
                b = f.read((4 << 20) + 1)
            require(len(b) == z.getinfo(name).file_size and len(b) <= 4 << 20, "Office 内容过大")
            return fromstring(b, forbid_dtd=True, forbid_entities=True, forbid_external=True)

        strings = []
        if ext == ".xlsx" and "xl/sharedStrings.xml" in z.namelist():
            strings = [text(node) for node in xml("xl/sharedStrings.xml") if tag(node) == "si"]
        names = [n for n in z.namelist() if re.fullmatch(patterns[ext], n)]
        require(names, "缺少可读取的 Office 正文")
        for name in sorted(names, key=lambda n: int(re.search(r"\d+|$", n)[0] or "0")):
            for node in xml(name).iter():
                if ext == ".xlsx" and tag(node) == "c":
                    value = next((c.text or "" for c in node if tag(c) == "v"), "")
                    if node.get("t") == "s":
                        value = strings[number(value)]
                    elif node.get("t") == "inlineStr":
                        value = text(node)
                    if value:
                        yield value
                elif ext != ".xlsx" and tag(node) == "p":
                    yield text(node)


def _sections(data, ext):
    if ext == ".pdf":
        from pypdf import PdfReader
        doc = PdfReader(io.BytesIO(data), strict=True)
        require(not doc.is_encrypted and len(doc.pages) <= 100, "PDF 加密或页数过多")
        for page in doc.pages:
            yield page.extract_text() or ""
    else:
        yield from _office(data, ext)


def _limit_memory():
    """Fail closed if an OS memory limit cannot be applied to this child."""
    limit = 384 << 20
    if os.name != "nt":
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
        return
    import ctypes as ct
    from ctypes import wintypes as wt

    class Basic(ct.Structure):
        _fields_ = [("process_time", ct.c_longlong), ("job_time", ct.c_longlong),
                    ("flags", wt.DWORD), ("min_ws", ct.c_size_t), ("max_ws", ct.c_size_t),
                    ("active", wt.DWORD), ("affinity", ct.c_size_t), ("priority", wt.DWORD),
                    ("scheduling", wt.DWORD)]

    class Info(ct.Structure):
        _fields_ = [("basic", Basic), ("io", ct.c_ulonglong * 6), ("process_limit", ct.c_size_t),
                    ("job_limit", ct.c_size_t), ("peak_process", ct.c_size_t), ("peak_job", ct.c_size_t)]
    api = ct.WinDLL("kernel32", use_last_error=True)
    api.CreateJobObjectW.restype = wt.HANDLE
    api.GetCurrentProcess.restype = wt.HANDLE
    api.SetInformationJobObject.argtypes = [wt.HANDLE, ct.c_int, ct.c_void_p, wt.DWORD]
    api.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
    info = Info()
    info.basic.flags = 0x100   # JOB_OBJECT_LIMIT_PROCESS_MEMORY
    info.process_limit = limit
    job = api.CreateJobObjectW(None, None)
    require(job and api.SetInformationJobObject(job, 9, ct.byref(info), ct.sizeof(info)) and
            api.AssignProcessToJobObject(job, api.GetCurrentProcess()), "无法限制解析进程内存")
    # Handle is deliberately kept open until this short-lived worker exits.


def worker(ext):
    try:
        _limit_memory()
        data = sys.stdin.buffer.read(_MAX_FILE + 1)
        require(ext in _OFFICE | {".pdf"} and len(data) <= _MAX_FILE, "格式或大小无效")
        out = io.StringIO()
        for block in _sections(data, ext):
            out.write(block[:_MAX_TEXT + 1 - out.tell()])
            if out.tell() > _MAX_TEXT:
                break
            out.write("\n")
            if out.tell() > _MAX_TEXT:
                break
        sys.stdout.buffer.write(out.getvalue().encode("utf-8"))
        return 0
    except ImportError:
        return 3
    except Exception:
        return 1


def extract(data, ext):
    if ext in {".txt", ".md"}:
        body = data.decode("utf-8-sig")
        require("\0" not in body, "拒绝读取二进制文本")
        return body
    require(ext in _OFFICE | {".pdf"}, "格式不支持")
    # Do not forward the agent environment or secrets to a document parser.
    env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR", "TEMP", "TMP", "LANG")
           if key in os.environ}
    r = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()),
                        "--parser-worker", ext], input=data, stdout=subprocess.PIPE,
                       stderr=subprocess.DEVNULL, timeout=15, env=env,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    require(r.returncode != 3, "缺少可选的 pypdf 或 defusedxml")
    require(r.returncode == 0, "文档解析或子进程资源检查失败")
    return r.stdout.decode("utf-8")


def read_text(args, list_dir, get_token):
    import requests
    from bdpan_download import _identity, _meta, _stream
    from bdpan_transfer import _lookup
    path = cloud(args.remote)
    ext = Path(path).suffix.lower()
    require(ext in _OFFICE | {".txt", ".md", ".pdf"}, "仅支持文本和指定文档格式")
    require(1 <= args.max_chars <= 20000, "最多返回 20000 个字符")
    require(args.find is None or (args.find.strip() and len(args.find) <= 128), "关键词长度无效")
    if args.sha256 is not None:
        require(re.fullmatch(r"[0-9a-fA-F]{64}", args.sha256), "SHA-256 格式无效")
    identity = _identity(_lookup(list_dir, path, False))
    require(0 <= identity[2] <= _MAX_FILE, "仅预览不超过 4 MiB 的文件")
    token = get_token()
    with requests.Session() as session, io.BytesIO() as out:
        session.trust_env = False
        link = _meta(session, identity, token)
        digest = _stream(session, link, token, out, identity[2])
        data = out.getvalue()
    require(hashlib.sha256(data).hexdigest() == digest and len(data) == identity[2],
            "正文完整性异常")
    if args.sha256:
        require(args.sha256.lower() == digest, "正文摘要与给定摘要不符")
    body = extract(data, ext)
    truncated = len(body) > _MAX_TEXT
    body = body[:_MAX_TEXT]
    result = dict(path=path, source="local-extract", bytes=len(data), sha256=digest,
                  sha256_verified=bool(args.sha256), scanned_chars=len(body),
                  extraction_truncated=truncated, untrusted_content=True,
                  full_text_assured=ext in {".txt", ".md"} and not truncated)
    if args.find is None:
        result.update(text=body[:args.max_chars], output_truncated=len(body) > args.max_chars)
    else:
        matches = []
        budget = args.max_chars
        count = 0
        for i, line in enumerate(body.splitlines(), 1):
            if args.find not in line:
                continue
            count += 1
            if len(matches) < 20 and budget >= len(args.find):
                size = min(budget, 360)
                start = max(0, line.index(args.find) - (size - len(args.find)) // 2)
                snippet = line[start:start + size]
                matches.append(dict(line=i, text=snippet, clipped=len(snippet) != len(line)))
                budget -= len(snippet)
        result.update(matches=matches, matched_lines=count, output_truncated=count > len(matches))
    return result


def _share_rows(path):
    """Only consume a local, explicitly supplied page. Never fetch a sharing URL."""
    import stat
    p = Path(path).absolute()
    require(".." not in p.parts and p.suffix.lower() == ".json" and
            not str(p).startswith("\\\\") and ":" not in p.name, "请指定本机 JSON 清单")
    for parent in (*reversed(p.parents), p):
        st = parent.lstat()
        require(not (getattr(st, "st_file_attributes", 0) & 0x441400 or stat.S_ISLNK(st.st_mode)),
                "拒绝链接、重解析点或离线文件")
    require(stat.S_ISREG(st.st_mode) and st.st_size <= 1024 * 1024, "清单必须是小型常规文件")
    with p.open("rb") as src:
        data = src.read(1024 * 1024 + 1)
    require(len(data) <= 1024 * 1024, "清单超过 1 MiB")
    def object_pairs(items):
        require(len(items) == len(dict(items)), "清单重复字段")
        return dict(items)
    doc = json.loads(data.decode("utf-8-sig"), object_pairs_hook=object_pairs)
    require(isinstance(doc, dict) and doc.get("code", 0) == 0, "分享清单状态异常")
    obj = doc.get("data", doc)
    require(isinstance(obj, dict), "分享清单格式无效")
    rows = obj.get("list", obj.get("items"))
    require(isinstance(rows, list) and len(rows) <= 100 and obj.get("count", len(rows)) == len(rows),
            "分享清单数量无效")
    more = obj.get("has_more")
    require(isinstance(more, bool), "分享清单需注明 has_more")
    return unique([clean_row(item, True) for item in rows]), more


def share_plan(args):
    result = dict(mode="offline-plan", operation=args.action, executed=False,
                  requires_confirmation=args.action != "browse", requires_external_service=True)
    target = "/apps/bdpan"
    if args.action == "create":
        names = [cloud(n) for n in args.paths]
        require(len(set(names)) == len(names) and not any(
            b.startswith(a + "/") for a in names for b in names), "分享路径重复或嵌套")
        result.update(paths=names, days=args.days, paths_verified=False,
                      in_official_scope=all(p.startswith(target + "/") for p in names))
        return result
    rows, more = _share_rows(args.inventory)
    result.update(list_only=True, page_has_more=more)
    if args.action == "browse":
        return dict(result, entries=rows)
    ids = args.fsid
    require(len(ids) == len(set(ids)), "选择项重复")
    selected = [r for r in rows if r["fs_id"] in ids]
    require(selected and len(selected) == len(ids), "所选对象不在给定分享页")
    from bdpan_target import validate_destination
    dest = validate_destination(args.destination)
    require(len({r["server_filename"].casefold() for r in selected}) == len(selected),
            "所选目标同名冲突")
    require(not any(b["path"].startswith(a["path"] + "/") for a in selected for b in selected),
            "选择项嵌套")
    return dict(result, entries=selected, destination=dest,
                includes_subtrees=any(r["isdir"] for r in selected), destination_verified=False)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "参数无效，请查看 --help。不要传入链接、提取码或凭据。\n")


def cli(argv, list_files, get_token):
    from bdpan_download import DownloadError
    parser = Parser(prog="bdpan_enhanced.py", allow_abbrev=False)
    sub = parser.add_subparsers(dest="cmd", required=True)
    search_cmd = sub.add_parser("server-search", allow_abbrev=False,
                                help="百度服务端文件名搜索（有限候选）")
    search_cmd.add_argument("root")
    search_cmd.add_argument("key")
    search_cmd.add_argument("--limit", type=int, default=100)
    search_cmd.add_argument("--direct", action="store_true", help="仅当前目录")
    reader = sub.add_parser("read-text", allow_abbrev=False, help="限量回读并在本机预览或查找文档")
    reader.add_argument("remote")
    integrity = reader.add_mutually_exclusive_group(required=True)
    integrity.add_argument("--sha256", help="可信的原件摘要")
    integrity.add_argument("--preview-unverified", action="store_true", help="没有外部摘要的预览，不能作为验收")
    reader.add_argument("--find", help="区分大小写的字面量子串")
    reader.add_argument("--max-chars", type=int, default=4000)
    plan = sub.add_parser("share-plan", allow_abbrev=False, help="仅处理离线清单，不访问分享服务")
    ops = plan.add_subparsers(dest="action", required=True)
    create = ops.add_parser("create", allow_abbrev=False)
    create.add_argument("paths", nargs="+")
    create.add_argument("--days", type=int, choices=(0, 1, 7, 30), default=7, help="0 为永久")
    ops.add_parser("browse", allow_abbrev=False).add_argument("inventory")
    select = ops.add_parser("transfer", allow_abbrev=False)
    select.add_argument("inventory")
    select.add_argument("destination")
    select.add_argument("--fsid", action="append", required=True, help="精确字符串，可重复传不同 ID")
    args = parser.parse_args(argv)
    try:
        if args.cmd == "server-search":
            result = search(args.root, args.key, args.limit, not args.direct, get_token)
        elif args.cmd == "read-text":
            result = read_text(args, list_files, get_token)
        else:
            result = share_plan(args)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (Invalid, DownloadError) as exc:
        print(str(exc), file=sys.stderr)
    except (Exception, SystemExit) as exc:
        print("操作失败，未返回正文或不完整清单 (" + type(exc).__name__ + ")", file=sys.stderr)
    return 1


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--parser-worker":
        sys.exit(worker(sys.argv[2]))
    sys.exit("请使用 bdpan_enhanced.py 调用此模块")
