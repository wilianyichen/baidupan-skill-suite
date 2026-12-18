"""Independent cloud readback into a brand new directory. No archive extraction."""
import argparse
import contextlib
import getpass
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import unicodedata
import warnings

from bdpan_download import DownloadError, download_file, _identity
from bdpan_forest import ForestError, build_forest, iter_entries
from bdpan_transfer import _local_dir, _manifest, _name, _remote


class ReadbackError(Exception):
    """Only constant, non-sensitive messages belong here."""


def require(condition, code):
    if not condition:
        raise ReadbackError(code)


def _check_paths(files, directories=()):
    # Check each prefix too: e.g. Foo/a and foo/b alias on Windows.
    aliases = {}
    for rel in [*files, *directories]:
        require(isinstance(rel, str), "invalid_path")
        parts = rel.split("/")
        for i, name in enumerate(parts):
            _name(name)
            part = "/".join(parts[:i + 1])
            key = unicodedata.normalize("NFC", part).casefold()
            require(aliases.setdefault(key, part) == part, "path_collision")
            if i + 1 < len(parts) or rel in directories:
                require(part not in files, "file_as_directory")


def _read_manifest(path):
    h = json.loads(path.read_text("utf-8-sig"), object_pairs_hook=_manifest)
    require(isinstance(h, dict) and h and all(
        isinstance(v, str) and re.fullmatch("[0-9a-fA-F]{64}", v)
        for v in h.values()), "invalid_or_empty_manifest")
    _check_paths(h)
    return {k: v.lower() for k, v in h.items()}


def _inventory(root, expected, list_files, selected, limit):
    files, directories = {}, set()
    if selected:
        parents = {}
        ids = set()
        for rel in expected:
            path = root + "/" + rel
            parent = path.rsplit("/", 1)[0]
            if parent not in parents:
                require(len(parents) < limit, "directory_limit")
                parents[parent] = list(list_files(parent))
            matching = [row for row in parents[parent] if row.get("path") == path]
            require(len(matching) == 1, "target_missing_or_ambiguous")
            record = matching[0]
            ident, _, _ = _identity(record)
            require(ident not in ids, "duplicate_id")
            ids.add(ident)
            files[rel] = record
            parts = rel.split("/")
            directories.update("/".join(parts[:i]) for i in range(1, len(parts)))
    else:
        # Only list descendants of the requested root, never its siblings.
        tree = build_forest([root], list_files, max_dirs=limit)
        require(tree["complete"], "incomplete_inventory")
        for _, row in iter_entries(tree):
            rel = row["path"][len(root) + 1:]
            if row["isdir"]:
                directories.add(rel)
            else:
                files[rel] = row
    require(set(files) == set(expected), "remote_file_set_mismatch")
    _check_paths(files, directories)
    return files, directories


def _regular(path):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and
            not getattr(info, "st_file_attributes", 0) & 0x400, "not_independent_file")
    return info


def _signature(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def _recheck(path, size, digest):
    before = _regular(path)
    require(before.st_size == size, "stored_length_mismatch")
    h = hashlib.sha256()
    with path.open("rb") as src:
        for part in iter(lambda: src.read(1024 * 1024), b""):
            h.update(part)
    require(h.hexdigest() == digest and
            _signature(before) == _signature(_regular(path)), "stored_sha256_mismatch")
    return _signature(before)


def _password(via_stdin):
    if via_stdin:
        require(not sys.stdin.isatty(), "password_stdin_requires_pipe")
        data = sys.stdin.buffer.readline(4097).removesuffix(b"\n").removesuffix(b"\r")
    else:
        require(sys.stdin.isatty(), "masked_terminal_or_password_stdin_required")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            data = getpass.getpass("7-Zip 归档密码（仅本机，不回显） ").encode("utf-8")
    require(0 < len(data) <= 4096 and not any(c in data for c in (b"\x00", b"\n", b"\r")),
            "invalid_password_input")
    return data


def _test_archive(tool, path, password):
    # 7-Zip requests a password on stdin. Never put it in argv or process output.
    with subprocess.Popen([str(tool), "t", "-t7z", "-bd", "-bb0", "-sccUTF-8", "--", str(path)],
                          stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, shell=False,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as child:
        try:
            child.communicate(input=(password + b"\n") * 2, timeout=3600)
        except BaseException:
            child.kill()
            child.wait()
            raise
        require(child.returncode == 0, "archive_test_failed")


def _scan(base):
    files, dirs, todo = set(), set(), [base]
    while todo:
        parent = todo.pop()
        _local_dir(parent)
        for path in parent.iterdir():
            rel = path.relative_to(base).as_posix()
            if stat.S_ISDIR(path.lstat().st_mode):
                dirs.add(rel)
                todo.append(path)
            else:
                _regular(path)
                files.add(rel)
    return files, dirs


def verify(args, list_files, get_token):
    root = _remote(args.remote.removesuffix("/"))
    dest = _local_dir(args.local)
    require(not os.path.lexists(dest), "fresh_directory_required")
    require(args.max_dirs > 0, "invalid_directory_limit")
    expected = _read_manifest(args.sha256_manifest)
    require(not args.password_stdin or args.test_7z, "password_without_test")
    if args.test_7z:
        require(all(p.lower().endswith(".7z") for p in expected), "only_7z_files_allowed")
        require(args.sevenzip.is_absolute() and args.sevenzip.is_file(), "missing_7zip")
        _local_dir(args.sevenzip.parent)
        require(not args.sevenzip.is_symlink(), "untrusted_7zip_path")
    def inventory():
        return _inventory(root, expected, list_files, args.selected_only, args.max_dirs)
    files, dirs = inventory()
    original = {k: _identity(v) for k, v in files.items()}
    if args.directories_manifest:
        want = json.loads(args.directories_manifest.read_text("utf-8-sig"))
        require(isinstance(want, list) and all(isinstance(d, str) for d in want) and
                len(want) == len(dirs) and set(want) == dirs, "directory_set_mismatch")
    password = _password(args.password_stdin) if args.test_7z else None
    _local_dir(dest.parent, create=True)
    dest.mkdir(exist_ok=False)
    _local_dir(dest)
    for rel in sorted(dirs):
        _local_dir(dest / rel, create=True)
    entries = {}
    token = get_token()
    for rel in sorted(files, key=lambda k: original[k][2]):
        receipt = download_file(files[rel], dest / rel, token, expected_sha256=expected[rel])
        require(receipt["bytes"] == original[rel][2] and receipt["sha256_verified"] and
                receipt["sha256"] == expected[rel], "download_receipt_mismatch")
        entries[rel] = receipt
    latest, after_dirs = inventory()
    require(dirs == after_dirs and original == {k: _identity(v) for k, v in latest.items()},
            "remote_inventory_changed")
    require(_scan(dest) == (set(expected), dirs), "local_tree_mismatch")
    signatures = {}
    for rel, record in entries.items():
        path = dest / rel
        signatures[rel] = _recheck(path, original[rel][2], expected[rel])
        if args.test_7z:
            _test_archive(args.sevenzip, path, password)
            record["sevenZipTest"] = True
    require(_scan(dest) == (set(expected), dirs) and all(
        _signature(_regular(dest / p)) == saved for p, saved in signatures.items()),
        "local_tree_changed")
    return dict(status="verified", selected_only=args.selected_only, output=str(dest),
                files=len(entries), directories=len(dirs), sha256_verified=True,
                directory_manifest_verified=bool(args.directories_manifest),
                bytes=sum(r["bytes"] for r in entries.values()), entries=entries,
                archives_tested=len(entries) if args.test_7z else 0)


def cli(argv, list_files, get_token):
    p = argparse.ArgumentParser(prog="bdpan_enhanced.py verify-readback", allow_abbrev=False)
    p.add_argument("remote", help="网盘绝对目录")
    p.add_argument("local", type=Path, help="必须是尚不存在的新目录")
    p.add_argument("--sha256-manifest", type=Path, required=True, help="相对路径到 SHA-256 的 JSON 对象")
    p.add_argument("--directories-manifest", type=Path, help="可选，所有子目录相对路径组成的 JSON 数组")
    p.add_argument("--selected-only", action="store_true", help="只验收清单文件和它们的父目录")
    p.add_argument("--max-dirs", type=int, default=1000)
    p.add_argument("--test-7z", action="store_true", help="对 .7z 文件执行 7z t，不解包")
    default_7z = Path(os.environ.get("ProgramFiles", "")) / "7-Zip" / "7z.exe"
    p.add_argument("--sevenzip", type=Path, default=default_7z,
                   help="7-Zip 可执行文件的绝对路径，仅在测试加密归档时需要")
    p.add_argument("--password-stdin", action="store_true", help="从非交互标准输入读取一行密码")
    args = p.parse_args(argv[1:])
    try:
        # Legacy providers can print errors before raising SystemExit.
        with contextlib.redirect_stdout(io.StringIO()):
            result = verify(args, list_files, get_token)
    except (Exception, SystemExit) as exc:
        if isinstance(exc, ReadbackError):
            code = str(exc)
        elif isinstance(exc, DownloadError):
            code = exc.code
        elif isinstance(exc, ForestError):
            code = "invalid_inventory"
        else:
            code = type(exc).__name__
        print(json.dumps(dict(status="failed", error=code)), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0
