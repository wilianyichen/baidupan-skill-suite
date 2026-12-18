"""Machine-facing, cloud-read-only operations. Never replay a transfer."""
from collections import Counter
import contextlib
import io
import json
from pathlib import Path
import re
import sys

from bdpan_agent_input import InvalidArguments, Parser, decode
from bdpan_arrival import ArrivalError, _external
from bdpan_extensions import report
from bdpan_target import Problem, validate_destination

SCHEMA = "baidupan.agent.v1"
OPERATIONS = {
    "capabilities": ("offline", "none"),
    "sync-plan": ("read", "none"),
    "search-text": ("read", "none"),
    "share-prepare": ("read", "none"),
    "receive-status": ("offline", "journal_lock"),
    "verify-readback": ("read", "new_directory"),
}


def parser():
    from bdpan_share_prepare import add_arguments as share_args
    from bdpan_text_search import add_arguments as search_args

    p = Parser(prog="bdpan_enhanced.py agent", allow_abbrev=False,
               description="Agent v1，云端只读。除帮助外，每次标准输出仅一条 JSON。")
    commands = p.add_subparsers(dest="operation", required=True)

    p.tools = {}

    def add(name, description):
        tool = commands.add_parser(name, help=description, description=description, allow_abbrev=False)
        p.tools[name] = tool
        return tool

    commands.add_parser("request", help="从标准输入读取一次 UTF-8 JSON 请求，最多 64 KiB",
                        allow_abbrev=False)
    add("capabilities", "离线检查运行条件和命令边界").add_argument(
        "--schemas", action="store_true", help="为每个工具返回 JSON Schema 参数定义")
    plan = add("sync-plan", "只读比较两侧文件，冲突优先，按预算回读")
    plan.add_argument("direction", choices=("up", "down"))
    plan.add_argument("local_root", help="两个方向都先传本地目录")
    plan.add_argument("remote_root", help="网盘非根绝对目录")
    plan.add_argument("--metadata-only", action="store_true")
    plan.add_argument("--max-verify-files", type=int, default=100)
    plan.add_argument("--max-verify-bytes", type=int, default=64 << 20)
    plan.add_argument("--max-entries", type=int, default=10000, help="每侧条目上限，含目录")
    plan.add_argument("--limit", type=int, default=10, help="返回样例数，0 仅统计")
    plan.add_argument("--include", action="append")
    plan.add_argument("--exclude", action="append")
    search_args(add("search-text", "限量回读指定目录并检索字面量"))
    share_args(add("share-prepare", "核实文件和期限，仅准备外发交接，不发布"))
    status = add("receive-status", "离线读取转存记录，不重提")
    status.add_argument("--state", type=Path, required=True)
    verify = add("verify-readback", "下载到本地新目录，按独立 SHA-256 清单复核")
    verify.add_argument("remote")
    verify.add_argument("local", type=Path)
    verify.add_argument("--sha256-manifest", type=Path, required=True)
    verify.add_argument("--directories-manifest", type=Path)
    verify.add_argument("--selected-only", action="store_true")
    verify.add_argument("--max-dirs", type=int, default=1000)
    verify.set_defaults(test_7z=False, password_stdin=False)
    return p


def result(status, code, next_action, data=None, *, confirm=False, retry=False):
    return dict(ok=status != "error", status=status, code=code, next_action=next_action,
                requires_confirmation=confirm, retryable=retry, data=data or {})


def capabilities(schemas=False):
    health = report()
    health["operations"] = {
        name: dict(cloud=cloud, local_write=local,
                   ready_local=health["receive_ready_local"] if name == "receive-status"
                   else cloud == "offline" or health["modules"]["requests"])
        for name, (cloud, local) in OPERATIONS.items()
    }
    if schemas:
        for name, tool in parser().tools.items():
            health["operations"][name].update(description=tool.description, inputSchema=tool.input_schema())
    health["publishes_links"] = False
    return result("complete", "local_only", "select_operation", health)


def sync_plan(args, get_token):
    # Share the CLI's integrity rules, without parsing human-readable output.
    if (args.remote_root == "/" or not 0 <= args.limit <= 100
            or not 1 <= args.max_entries <= 100000
            or min(args.max_verify_bytes, args.max_verify_files) < 0):
        raise InvalidArguments
    validate_destination(args.remote_root)
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "baidupan-sync/scripts"))
    try:
        import bdpan_sync as sync
    finally:
        sys.path.pop(0)
    args.command = "plan-" + args.direction
    args.delete_extra = False
    try:
        plan = sync.collect_plan(args, get_token)
    except sync.ScanBudgetExceeded:
        return result("error", "inventory_budget", "narrow_scope")
    except RuntimeError as exc:
        if str(exc) == "snapshot changed":
            return result("error", "snapshot_changed", "replan_after_changes_stop", retry=True)
        raise
    actions = plan["actions"]
    new = "upload_new" if args.direction == "up" else "download_new"
    order = ("conflict_content", "unverified", new, "skip")
    if any(items for name, items in actions.items() if name not in order):
        return result("error", "unknown_action", "inspect_plan")
    counts = {name: len(actions[name]) for name in order}
    reasons = Counter()
    items = []
    for name in order:
        for row in actions[name]:
            reasons[row["reason"]] += 1
            if len(items) < args.limit:
                items.append(dict(action=name, **{k: row[k] for k in (
                    "relative_path", "reason", "local_size", "remote_size")}))
    data = dict(direction=args.direction, counts=counts, reason_counts=dict(reasons),
                items=items, items_truncated=len(items) < sum(counts.values()),
                verification=plan["verification"], untrusted_paths=True, file_scope="source")
    if counts["conflict_content"]:
        return result("review", "content_conflict", "review_conflicts", data, confirm=True)
    if counts["unverified"]:
        if reasons["read_error"]:
            return result("partial", "read_failed", "check_read_access", data)
        if reasons["metadata_only"]:
            return result("partial", "metadata_only", "verify_contents", data)
        return result("partial", "readback_budget", "narrow_scope_or_budget", data)
    if counts[new]:
        return result("review", "additions", "review_new_files", data, confirm=True)
    code = "source_files_match" if counts["skip"] else "no_source_files"
    return result("complete", code, "none", data)


def receive_status(path):
    from bdpan_receive import describe, journal
    from bdpan_protection import StateError

    from bdpan_transfer import _local_dir
    from bdpan_resume_download import _regular

    if (not path.is_absolute() or str(path).startswith(("\\\\", "//"))
            or ".." in path.parts or path.suffix.lower() != ".json"):
        raise InvalidArguments
    _local_dir(path.parent)
    try:
        _regular(path)
    except FileNotFoundError:
        return result("error", "state_missing", "locate_original_state", {"no_resubmit": True})
    try:
        with journal(path) as (job, _):
            receipt = describe(job)
    except StateError:
        return result("error", "state_protected", "check_state_key", {"no_resubmit": True})
    phase = receipt["status"]
    data = {k: receipt[k] for k in ("files", "directories", "bytes", "no_resubmit")}
    data.update(offline=True, sha256_verified=False)
    if phase == "planned":
        return result("review", "planned", "review_receive_plan", data, confirm=True)
    if phase == "verified":
        return result("complete", "recorded_metadata_only", "verify_readback", data)
    if phase in ("submitting", "unconfirmed", "submitted", "pending"):
        return result("pending", phase, "receive_check", data)
    return result("error", "unknown_phase", "inspect_record", {"no_resubmit": True})


def dispatch(args, get_token):
    # Keep returned filenames inert. A server can also reflect request credentials.
    grants = []

    def token():
        value = _external("authorization_required", get_token)
        if not isinstance(value, str) or not value.strip():
            raise ArrivalError("authorization_required")
        grants.append(value)
        return value

    response = execute(args, token)
    for key in ("items", "matches", "files"):
        rows = response["data"].get(key)
        if isinstance(rows, list):
            for row in rows:
                path = row.get("relative_path", row.get("path", ""))
                if (any(grant in path for grant in grants)
                        or re.search(r"(?i)(access_token|refresh_token|client_secret|bduss)\s*=", path)):
                    return result("error", "sensitive_path", "inspect_scope_privately")
    return response


def execute(args, token):
    name = args.operation
    if name == "capabilities":
        return capabilities(args.schemas)
    if name == "sync-plan":
        return sync_plan(args, token)
    if name == "receive-status":
        return receive_status(args.state)
    if name == "search-text":
        import bdpan_text_search
        data = bdpan_text_search.run(args, None, token)
        if not data["complete"]:
            return result("partial", "incomplete_search", "review_coverage", data)
        return result("complete", "search_complete", "none", data)
    if name == "share-prepare":
        import bdpan_share_prepare
        data = bdpan_share_prepare.run(args, token)
        if data["handoff_ready"]:
            return result("review", "handoff_only", "check_account_and_sharing_authority",
                          data, confirm=True)
        return result("review", "not_shared", "review_share_scope", data, confirm=True)
    if name == "verify-readback":
        from bdpan_verify_readback import verify
        from bdpan_xpan_share import Client
        if args.remote == "/" or not 1 <= args.max_dirs <= 10000:
            raise InvalidArguments
        validate_destination(args.remote)
        grant = token()
        receipt = verify(args, Client(grant).list_files, lambda: grant)
        data = {key: receipt[key] for key in (
            "files", "bytes", "directories", "sha256_verified", "selected_only",
            "directory_manifest_verified")}
        return result("complete", "manifest_sha256_verified", "none", data)
    raise InvalidArguments


def failure(name, exc):
    if isinstance(exc, InvalidArguments):
        return result("error", "invalid_arguments", "check_help")
    code = exc.code if isinstance(exc, (Problem, ArrivalError)) else ""
    if code == "inventory_budget":
        return result("error", "inventory_budget", "narrow_scope")
    if (code in ("authorization_required", "share_authorization_required")
            or re.search(r"_(authentication|token_invalid|token_expired|token_rejected)_-?\d+$", code)):
        return result("error", "authorization_required", "check_authorization")
    if name == "verify-readback":
        return result("error", "readback_failed", "inspect_local_output_and_manifest",
                      {"sha256_verified": False, "partial_files_possible": True})
    if name == "receive-status":
        return result("error", "state_unreadable", "inspect_record", {"no_resubmit": True})
    if name == "share-prepare":
        if code in {"share_changed", "share_missing", "share_ambiguous",
                    "share_invalid_metadata", "share_file_required", "share_invalid_request"}:
            return result("error", code, "review_share_scope", {"executed": False})
        return result("error", "share_not_prepared", "check_account_and_selection",
                      {"executed": False})
    if isinstance(exc, (ValueError, ArrivalError, FileNotFoundError, NotADirectoryError)):
        return result("error", "invalid_input_or_inventory", "check_scope")
    return result("error", "operation_failed", "inspect_prerequisites")


def cli(argv, list_files, get_token):
    # Drop legacy diagnostics completely. Only sanitized structured results may escape.
    name = argv[1] if len(argv) > 1 and argv[1] in OPERATIONS else None
    try:
        p = parser()
        inputs = argv[1:]
        if inputs == ["request"]:
            inputs = decode(sys.stdin.buffer, SCHEMA, p.tools)
            name = inputs[0]
        args = p.parse_args(inputs)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            response = dispatch(args, get_token)
    except SystemExit as exc:
        if exc.code == 0 and "args" not in locals():
            raise  # --help
        response = failure(name, exc)
    except Exception as exc:
        response = failure(name, exc)
    response.update(schema=SCHEMA, operation=name, cloud_writes=0)
    print(json.dumps(response, ensure_ascii=True, allow_nan=False, separators=(",", ":")))
    if response["ok"]:
        return 0
    return 2 if response["code"] == "invalid_arguments" else 1
