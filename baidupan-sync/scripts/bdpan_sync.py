#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""百度网盘同步规划工具。"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import re
import stat
import unicodedata
import os
import sys
from pathlib import Path
from pathlib import PureWindowsPath

import requests

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# Shared Windows mirror may omit common. Match the enhanced CLI's runtime lookup.
if not (REPO_ROOT / "common/bdpan_runtime.py").is_file():
    installed = Path.home() / ".claude/skills"
    if (installed / "common/bdpan_runtime.py").is_file():
        sys.path.insert(0, str(installed))

from common.bdpan_runtime import (
    configure_runtime,
    load_access_token,
)


sys.path.insert(0, str(REPO_ROOT / "bypy-enhanced/scripts"))
import bdpan_download as download
from bdpan_xpan_share import Client

configure_runtime()


def shell_join(args: list[str]) -> str:
    """Render suggestions only. Quote native arguments for PowerShell on Windows."""
    if os.name != "nt":
        import shlex
        return shlex.join(args)
    if any(any(c in value for c in "\r\n\x00") for value in args):
        raise ValueError("不能输出含控制字符的命令")
    def quote(value: str) -> str:
        # PowerShell recognizes typographic single quotes as delimiters, too.
        escaped = "".join(c*2 if c in "'\u2018\u2019\u201a\u201b" else c for c in value)
        return "'" + escaped + "'"
    return "& " + " ".join(quote(value) for value in args)


def format_size(size: int) -> str:
    value = float(size)
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if value < 1024:
            return f"{value:.2f} {unit}"
        value /= 1024
    return f"{value:.2f} PB"


def should_include(rel_path: str, includes: list[str], excludes: list[str]) -> bool:
    include_match = True if not includes else any(fnmatch.fnmatch(rel_path, pattern) for pattern in includes)
    exclude_match = any(fnmatch.fnmatch(rel_path, pattern) for pattern in excludes)
    return include_match and not exclude_match


def check_name(value: str) -> str:
    if (not isinstance(value, str) or value in ("", ".", "..")
            or re.search(r'[\\/:*?"<>|\x00-\x1f\x7f]', value)
            or value.endswith((" ", ".")) or PureWindowsPath(value).is_reserved()):
        raise ValueError("unsafe filename")
    return value


def remote_root(value):
    path = value.replace("\\", "/").strip("/")
    if not path:
        if value != "/":
            raise ValueError("invalid root")
        return "/"
    return "/" + "/".join(check_name(p) for p in path.split("/"))


def snapshot(path):
    s = path.lstat()
    if stat.S_ISLNK(s.st_mode) or getattr(s, "st_file_attributes", 0) & 0x441400:
        raise ValueError("link or offline file")
    if not (stat.S_ISDIR(s.st_mode) or stat.S_ISREG(s.st_mode)):
        raise ValueError("special file")
    return s.st_mode, s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_dev, s.st_ino


class ScanBudgetExceeded(RuntimeError):
    pass


def scan_local(root, allow_missing, *, max_entries=None):
    for p in (*reversed(root.parents), root):
        try:
            info = snapshot(p)
        except FileNotFoundError:
            if allow_missing:
                return {}
            raise
        if not stat.S_ISDIR(info[0]):
            raise NotADirectoryError
    result = {}
    pending = [root]
    while pending:
        for p in pending.pop().iterdir():
            if max_entries is not None and len(result) >= max_entries:
                raise ScanBudgetExceeded
            check_name(p.name)
            info = snapshot(p)
            folder = stat.S_ISDIR(info[0])
            result[p.relative_to(root).as_posix()] = dict(
                folder=folder, size=info[1], mtime=info[2] // 10**9, stamp=info)
            if folder:
                pending.append(p)
    return result


def scan_remote(client, root, *, max_entries=None):
    result = {}
    pending = [root]
    while pending:
        parent = pending.pop()
        options = {} if max_entries is None else {"max_entries": max_entries - len(result)}
        for row in client.list_files(parent, **options):
            if max_entries is not None and len(result) >= max_entries:
                raise ScanBudgetExceeded
            full = row["path"]
            name = check_name(full.rsplit("/", 1)[-1])
            rel = full[len(root.rstrip("/")) + 1:]
            if (full != parent.rstrip("/") + "/" + name or rel in result
                    or str(row.get("isdir")) not in ("0", "1")):
                raise ValueError("ambiguous remote entry")
            folder = int(row["isdir"]) == 1
            if folder:
                pending.append(full)
            result[rel] = dict(
                folder=folder, identity=None if folder else download._identity(row),
                size=None if folder else int(row["size"]), md5=row.get("md5"),
                mtime=row.get("server_mtime"), local_mtime=row.get("local_mtime"))
    return result


def check_paths(local, remote):
    # Detect aliases across both trees, including ancestors excluded by globs.
    seen = {}
    for entries in (local, remote):
        for path, row in entries.items():
            key = unicodedata.normalize("NFC", path).casefold()
            entry = (path, row["folder"])
            if seen.setdefault(key, entry) != entry:
                raise ValueError("path alias or file/directory conflict")


def local_digest(path, expected):
    if snapshot(path) != expected:
        raise ValueError("local file changed")
    digest = hashlib.sha256()
    with path.open("rb") as f:
        if not os.path.samestat(os.fstat(f.fileno()), path.lstat()):
            raise ValueError("local file replaced")
        for block in iter(lambda: f.read(256 * 1024), b""):
            digest.update(block)
    if snapshot(path) != expected:
        raise ValueError("local file changed")
    return digest.hexdigest()


def remote_digest(identity, token):
    with requests.Session() as session, open(os.devnull, "wb") as sink:
        session.trust_env = False
        link = download._meta(session, identity, token)
        return download._stream(session, link, token, sink, identity[2])


def md5_kind(value):
    if not value:
        return "missing"
    if isinstance(value, str) and re.fullmatch("[0-9a-fA-F]{32}", value):
        return "hex_unverified"
    return "nonstandard"


def build_plan(args, root, cloud, local, remote, token):
    check_paths(local, remote)
    up = args.command.endswith("-up")
    new, changed, legacy, extra = (
        ("upload_new", "upload_changed", "conflict_remote_newer", "delete_remote")
        if up else ("download_new", "download_changed", "conflict_local_newer", "delete_local"))
    actions = {k: [] for k in (new, changed, "skip", legacy, "conflict_content", "unverified", extra)}
    stats = dict(attempted_files=0, reserved_bytes=0, verified_files=0, verified_bytes=0,
                 max_bytes=args.max_verify_bytes, max_files=args.max_verify_files,
                 metadata_only=args.metadata_only)
    failed = False
    for rel in sorted(local.keys() | remote.keys()):
        left, right = local.get(rel, {}), remote.get(rel, {})
        if (left or right)["folder"] or not should_include(rel, args.include or [], args.exclude or []):
            continue
        path = root / rel
        item = dict(relative_path=rel, local_path=str(path),
                    remote_path=cloud.rstrip("/") + "/" + rel,
                    local_size=left.get("size"), remote_size=right.get("size"),
                    local_mtime=left.get("mtime"), remote_mtime=right.get("mtime"),
                    remote_local_mtime=right.get("local_mtime"),
                    remote_md5_kind=md5_kind(right.get("md5")))
        if not left or not right:
            action = new if (bool(left) == up) else extra
            if action == extra and not args.delete_extra:
                continue
            reason = "local_only" if left else "remote_only"
        elif left["size"] != right["size"]:
            action, reason = "conflict_content", "different_size"
        elif args.metadata_only:
            action, reason = "unverified", "metadata_only"
        elif failed:
            action, reason = "unverified", "previous_read_error"
        elif (stats["attempted_files"] >= args.max_verify_files or
              stats["reserved_bytes"] + left["size"] > args.max_verify_bytes):
            action, reason = "unverified", "readback_budget"
        else:
            stats["attempted_files"] += 1
            stats["reserved_bytes"] += left["size"]
            try:
                local_hash = local_digest(path, left["stamp"])
                remote_hash = remote_digest(right["identity"], token)
            except (OSError, ValueError, requests.RequestException, download.DownloadError):
                failed = True
                action, reason = "unverified", "read_error"
            else:
                stats["verified_files"] += 1
                stats["verified_bytes"] += left["size"]
                item.update(local_sha256=local_hash, remote_sha256=remote_hash)
                if local_hash == remote_hash:
                    action, reason = "skip", "same_sha256"
                else:
                    action, reason = "conflict_content", "different_sha256"
        actions[action].append(dict(item, reason=reason))
    return dict(mode="up" if up else "down", local_root=str(root),
                remote_root=cloud, actions=actions, verification=stats)


def collect_plan(args, get_token=None):
    if min(args.max_verify_bytes, args.max_verify_files, args.limit) < 0:
        raise ValueError("negative budget")
    root = Path(args.local_root).expanduser().absolute()
    if ".." in root.parts:
        raise ValueError("relative traversal")
    cloud = remote_root(args.remote_root)
    down = args.command.endswith("-down")
    limits = {"max_entries": args.max_entries} if hasattr(args, "max_entries") else {}
    local = scan_local(root, down, **limits)
    token = get_token() if get_token is not None else load_access_token(__file__)
    client = Client(token)
    remote = scan_remote(client, cloud, **limits)
    plan = build_plan(args, root, cloud, local, remote, token)
    if scan_remote(client, cloud, **limits) != remote or scan_local(root, down, **limits) != local:
        raise RuntimeError("snapshot changed")
    return plan


def summarize_plan(plan: dict) -> None:
    print(f"模式：{plan['mode']}")
    print(f"本地根目录：{plan['local_root']}")
    print(f"网盘根目录：{plan['remote_root']}")
    print("行动统计：")
    for action, items in plan["actions"].items():
        print(f"  {action}: {len(items)}")


def preview_actions(plan: dict, limit: int) -> None:
    for action, items in plan["actions"].items():
        if not items:
            continue
        print(f"\n[{action}]")
        for item in items[:limit]:
            size = item.get("local_size")
            if size is None:
                size = item.get("remote_size", 0)
            print(f"- {item['relative_path']} ({format_size(size or 0)}) {item['reason']}")
        if len(items) > limit:
            print(f"... 其余 {len(items) - limit} 条未显示")


def maybe_write_manifest(plan: dict, manifest: str | None) -> None:
    if not manifest:
        return
    manifest_path = Path(manifest).expanduser().absolute()
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    with open(manifest_path, "x", encoding="utf-8") as handle:
        json.dump(plan, handle, ensure_ascii=False, indent=2)
    print(f"\n✅ 已写入 manifest：{manifest_path}")


def enhanced_script_path() -> str:
    return (REPO_ROOT / "bypy-enhanced" / "scripts" / "bdpan_enhanced.py").as_posix()


def print_commands(plan: dict) -> None:
    script = enhanced_script_path()
    python_exe = sys.executable
    if plan["mode"] == "up":
        commands = plan["actions"]["upload_new"]
        if not commands:
            print("✅ 没有可直接新增的上传项")
            return
        for item in commands:
            print(shell_join([python_exe, script, "upload", item["local_path"], item["remote_path"]]))
    else:
        commands = plan["actions"]["download_new"]
        if not commands:
            print("✅ 没有可直接新增的下载项")
            return
        for item in commands:
            print(shell_join([python_exe, script, "download", item["remote_path"], item["local_path"]]))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="百度网盘同步规划工具")
    subparsers = parser.add_subparsers(dest="command", required=True)

    def add_common_flags(subparser: argparse.ArgumentParser) -> None:
        subparser.add_argument("--metadata-only", action="store_true", help="不回读，等长同名项标为待核")
        subparser.add_argument("--max-verify-files", type=int, default=100, help="最多回读文件数")
        subparser.add_argument("--max-verify-bytes", type=int, default=64 * 1024**2, help="回读累计字节上限")
        subparser.add_argument("--include", action="append", help="仅包含匹配该 glob 的路径，可重复指定")
        subparser.add_argument("--exclude", action="append", help="排除匹配该 glob 的路径，可重复指定")
        subparser.add_argument("--delete-extra", action="store_true", help="额外列出另一侧独有文件的删除候选")
        subparser.add_argument("--manifest", help="把计划写入新 JSON 文件，已有文件拒绝覆盖")
        subparser.add_argument("--limit", type=int, default=20, help="预览时每类最多显示多少条")

    up_plan = subparsers.add_parser("plan-up", help="规划本地 -> 网盘")
    up_plan.add_argument("local_root")
    up_plan.add_argument("remote_root")
    add_common_flags(up_plan)

    down_plan = subparsers.add_parser("plan-down", help="规划网盘 -> 本地")
    down_plan.add_argument("remote_root")
    down_plan.add_argument("local_root")
    add_common_flags(down_plan)

    up_commands = subparsers.add_parser("commands-up", help="输出本地 -> 网盘的建议命令")
    up_commands.add_argument("local_root")
    up_commands.add_argument("remote_root")
    add_common_flags(up_commands)

    down_commands = subparsers.add_parser("commands-down", help="输出网盘 -> 本地的建议命令")
    down_commands.add_argument("remote_root")
    down_commands.add_argument("local_root")
    add_common_flags(down_commands)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    try:
        plan = collect_plan(args)
        maybe_write_manifest(plan, args.manifest)
        summarize_plan(plan)
        preview_actions(plan, args.limit)

        if args.command.startswith("commands-"):
            print("\n[建议命令]")
            print_commands(plan)
        return 0
    except FileExistsError:
        print("清单路径已存在，未覆盖。", file=sys.stderr)
        return 1
    except Exception as exc:
        # HTTP errors can contain signed URLs. Never print raw exception text.
        print(f"计划已停止，请检查授权、路径和目录稳定性 ({type(exc).__name__})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
