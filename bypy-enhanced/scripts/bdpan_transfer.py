"""Baidu download and forest commands. Cloud access is injected by the local CLI."""
import argparse
import json
import os
from pathlib import Path
import re
import stat
import sys
import unicodedata

from bdpan_download import DownloadError, download_file
from bdpan_forest import ForestError, build_forest, iter_entries, render_forest


def _require(test, message):
    if not test:
        raise DownloadError("preflight", message)


def _name(name):
    # The same manifest must be safe to materialize on Windows as on Linux.
    _require(name not in ("", ".", "..") and not re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
             and not name.endswith((" ", ".")) and not re.fullmatch(
                 r"(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])",
                 name.split(".", 1)[0].rstrip(), re.I), "存在无法安全保存的本地文件名")
    return name


def _local_dir(path, create=False):
    path = Path(path).absolute()
    _require(".." not in path.parts, "请使用无上级跳转的本地路径")
    for directory in (*reversed(path.parents), path):
        if not os.path.lexists(directory):
            if create:
                directory.mkdir()
            else:
                continue
        meta = directory.lstat()
        _require(stat.S_ISDIR(meta.st_mode) and not getattr(meta, "st_file_attributes", 0) & 0x400,
                 "本地目录为链接、文件或重解析点")
    return path


def _remote(path):
    _require(path.startswith("/") and "//" not in path and path != "/" and
             "\\" not in path and not set(path.split("/")[1:]) & {"", ".", ".."}
             and not re.search(r"[\x00-\x1f]", path), "需要明确的网盘绝对路径")
    return path


def _lookup(list_dir, path, directory):
    _remote(path)
    parent, _, name = path.rpartition("/")
    matches = [r for r in list_dir(parent or "/") if r.get("path") == path and
               r.get("server_filename") == name]
    _require(len(matches) == 1 and matches[0].get("isdir") in (int(directory), str(int(directory))),
             "网盘源不存在、类型不符或无法唯一确认")
    return matches[0]


def forest(roots, list_dir, *, max_depth=None, max_dirs=1000):
    roots = list(roots)
    parents = {}
    for root in roots:
        if root != "/":
            path = root.removesuffix("/")
            _remote(path)
            parent = path.rpartition("/")[0] or "/"
            if parent not in parents:
                parents[parent] = list_dir(parent)
            _lookup(parents.__getitem__, path, True)
    return build_forest(roots, list_dir, max_depth=max_depth, max_dirs=max_dirs)


def single(path, output_path, list_dir, get_token, expected_sha256=None):
    row = _lookup(list_dir, path, False)
    dest = Path(output_path or os.getcwd())
    if dest.is_dir() or (output_path and os.fspath(output_path).endswith(("/", os.sep))):
        dest = dest / _name(row["server_filename"])
    _name(dest.name)
    _local_dir(dest.parent, True)
    result = download_file(row, dest, get_token(), expected_sha256=expected_sha256)
    return dict(path=path, output=str(dest), **result)


def _manifest(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs), "SHA-256 清单包含重复键")
    return obj


def batch(remote_path, local_dir, list_dir, get_token, *, expected=None, max_dirs=1000,
          plan=False):
    root = _remote(remote_path.removesuffix("/"))
    base = _local_dir(local_dir or _name(root.rsplit("/", 1)[1]))
    _require(not base.exists() or not any(base.iterdir()), "目标目录必须是新目录或空目录")
    data = forest([root], list_dir, max_dirs=max_dirs)
    _require(data["complete"], "拒绝使用截断目录清单")
    seen, directories, files = set(), [], {}
    for _, row in iter_entries(data):
        rel = row["path"][len(root)+1:]
        for part in rel.split("/"):
            _name(part)
        canonical = unicodedata.normalize("NFC", rel).casefold()
        _require(canonical not in seen, "存在大小写或 Unicode 文件名冲突")
        seen.add(canonical)
        if row["isdir"]:
            directories.append(rel)
        else:
            files[rel] = row
    if expected is not None:
        _require(isinstance(expected, dict) and set(files) == set(expected) and
                 all(isinstance(v, str) and re.fullmatch(r"[a-fA-F0-9]{64}", v)
                     for v in expected.values()), "SHA-256 清单与云端文件集合不符")
    if plan:
        return {"mode": "plan", "root": root, "output": str(base), "files": len(files),
                "directories": len(directories), "directory_paths": sorted(directories),
                "bytes": data["bytes"], "entries": {p: row["size"] for p, row in files.items()},
                "manifest_paths_matched": expected is not None, "sha256_verified": False}
    _local_dir(base, True)
    _require(not any(base.iterdir()), "下载前目标目录被占用")
    for rel in directories:
        _local_dir(base / rel, True)
    receipts = {}
    token = get_token() if files else None
    for rel, row in files.items():
        try:
            receipts[rel] = download_file(row, base / rel, token,
                                          expected_sha256=expected[rel] if expected is not None else None)
        except DownloadError as exc:
            raise DownloadError(exc.code, f"批次中止，已完成 {len(receipts)}/{len(files)}，"
                                          f"失败项 {rel}，{exc.message}") from None
    return {"root": root, "output": str(base), "files": len(receipts),
            "directories": len(directories), "bytes": sum(r["bytes"] for r in receipts.values()),
            "entries": receipts, "sha256_verified": expected is not None and bool(receipts)}


def cli(argv, list_dir, get_token):
    parser = argparse.ArgumentParser(prog="bdpan_enhanced.py")
    sub = parser.add_subparsers(dest="mode", required=True)
    file = sub.add_parser("download", help="下载至新文件并计算 SHA-256")
    file.add_argument("remote")
    file.add_argument("local", nargs="?")
    file.add_argument("--sha256", help="可信的整文件 SHA-256")
    many = sub.add_parser("batch-download", help="将指定目录的内容下载到空目录")
    many.add_argument("remote")
    many.add_argument("local", nargs="?")
    many.add_argument("--sha256-manifest", type=Path, help="UTF-8 JSON，相对路径映射到 SHA-256")
    many.add_argument("--plan", action="store_true", help="只列云端清单并预检，不下载也不建本地目录")
    tree = sub.add_parser("forest", help="构建一棵或多棵独立目录树")
    tree.add_argument("roots", nargs="+")
    tree.add_argument("-d", "--depth", type=int)
    tree.add_argument("--json", action="store_true")
    for command in (many, tree):
        command.add_argument("--max-dirs", type=int, default=1000)
    args = parser.parse_args(argv)
    try:
        if args.mode == "download":
            result = single(args.remote, args.local, list_dir, get_token, args.sha256)
        elif args.mode == "batch-download":
            expected = None
            if args.sha256_manifest:
                expected = json.loads(args.sha256_manifest.read_text(encoding="utf-8-sig"),
                                      object_pairs_hook=_manifest)
                _require(isinstance(expected, dict), "摘要清单必须为 JSON 对象")
            result = batch(args.remote, args.local, list_dir, get_token,
                           expected=expected, max_dirs=args.max_dirs, plan=args.plan)
        else:
            result = forest(args.roots, list_dir, max_depth=args.depth, max_dirs=args.max_dirs)
            if not args.json:
                print(render_forest(result))
                return 0
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (DownloadError, ForestError) as exc:
        print(str(exc), file=sys.stderr)
    except Exception as exc:
        # A transport exception may include the full signed URL.
        print(f"操作中止，请检查路径、清单或连接 ({type(exc).__name__})", file=sys.stderr)
    return 1
