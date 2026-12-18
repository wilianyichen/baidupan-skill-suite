"""Host-defined scope for MCP. Tool arguments cannot widen startup permissions."""
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import unicodedata

import bdpan_agent as agent
from bdpan_agent_input import LIMIT, InvalidArguments
from bdpan_arrival import ArrivalError, _component
from bdpan_target import validate_destination

# No arbitrary command forwarding, even if the CLI gains more commands.
_OPERATIONS = ("capabilities", "sync-plan", "search-text", "share-prepare",
               "receive-status", "verify-readback")
_PRIVATE = re.compile(
    r"(?i)(?:\.git|\.ssh|\.gnupg|\.aws|\.bypy|\.env(?:\..*)?|bypy(?:\.token)?\.json|"
    r"xpan-cred\.json|(?:credentials?|tokens?|cookies?)(?:\..*)?|.*\.(?:pem|pfx|p12|key|kdbx|job|catalog|checkpoint|part))")
_DEVICE = re.compile(r"(?i)(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[1-9])")
_SCRIPT = Path(__file__).resolve().with_name("bdpan_enhanced.py")


def _require(ok):
    if not ok:
        raise ValueError("scope_denied")


def cloud_path(value, root=None, *, file=False):
    """Use an exact boundary, not a string prefix or decoded path."""
    try:
        validate_destination(value)
    except ArrivalError:
        raise ValueError("scope_denied") from None
    _require(value != "/" and len(value) <= 1024)
    if root is not None:
        _require((value == root and not file) or value.startswith(root + "/"))
    return value


def _inside(path, root):
    return path == root or root in path.parents


def _overlap(first, second):
    return _inside(first, second) or _inside(second, first)


def _private_paths():
    # Exclude both link names and their destinations without opening credentials.
    paths = [Path.home() / ".bypy", Path.home() / ".bypy" / "bypy.token.json",
             Path.home() / ".bypy" / "bypy.json"]
    for name in ("BYPY_TOKEN_FILE", "BYPY_CONFIG_DIR", "BDPAN_STATE_KEY_FILE"):
        value = os.environ.get(name)
        if value:
            paths.append(Path(os.path.abspath(os.path.expanduser(value))))
    for path in paths:
        yield path
        try:
            yield path.resolve(strict=False)
        except (OSError, RuntimeError):
            raise ValueError("scope_denied") from None


def _safe_component(name):
    part = unicodedata.normalize("NFKC", name)
    try:
        _component(name)
    except ArrivalError:
        raise ValueError("scope_denied") from None
    _require(not _PRIVATE.fullmatch(part) and not re.search(r'[:*?"<>|]', part)
             and not _DEVICE.fullmatch(part.split(".", 1)[0].rstrip()))
    if os.name == "nt":
        _require(not re.search(r"~[0-9]+(?:\.|$)", part))


def local_path(value, root=None, *, kind="any"):
    """Validate before any filesystem operation. Recheck on every invocation."""
    _require(isinstance(value, (str, Path)) and kind in {"any", "directory", "file", "new"})
    raw = os.fspath(value)
    path = Path(raw)
    _require(path.is_absolute() and path.parent != path and not raw.startswith(("\\\\", "//")))
    # Catch alternate spellings that pathlib would normalize away.
    _require(raw.replace("/", os.sep) == str(path) and ".." not in path.parts)
    if root is not None:
        base = Path(root)
        _require(path.parts[:len(base.parts)] == base.parts)
    for item in path.parts[1:]:
        _safe_component(item)
    _require(not any(_overlap(path, forbidden) for forbidden in _private_paths()))
    try:
        for parent in (*reversed(path.parents), path):
            try:
                info = parent.lstat()
            except FileNotFoundError:
                _require(kind in {"any", "new"})
                break
            _require(not getattr(info, "st_file_attributes", 0) & 0x441400)
            directory = stat.S_ISDIR(info.st_mode)
            if parent != path:
                _require(directory)
                continue
            _require(kind != "new")
            if directory:
                _require(kind != "file")
            else:
                _require(kind != "directory" and stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        _require(path.resolve(strict=False) == path)
    except (OSError, RuntimeError):
        raise ValueError("scope_denied") from None
    return path


def add_arguments(parser):
    parser.add_argument("--cloud-root", help="授权的网盘绝对目录，禁止根目录")
    parser.add_argument("--local-root", help="已存在的独立本地资料目录，使用绝对路径")
    parser.add_argument("--jobs-dir", help="授权目录之外的专用任务记录目录")
    parser.add_argument("--allow-projects", action="store_true", help="允许在授权方向编排完整项目")
    parser.add_argument("--queue-only", action="store_true", help="仅持久化任务，由独立执行器接续")
    parser.add_argument("--allow-upload", action="store_true", help="允许在授权范围内上传")
    parser.add_argument("--allow-download", action="store_true", help="允许回读到本地或启动下载任务")


def _tool_name(operation):
    return "baidupan_" + operation.replace("-", "_")


def _definition(operation, tool):
    schema = tool.input_schema()
    if operation == "share-prepare":
        schema["properties"].pop("approved_sha256")
    cloud, local = agent.OPERATIONS[operation]
    return dict(name=_tool_name(operation), description=tool.description, inputSchema=schema,
                annotations=dict(readOnlyHint=local == "none", destructiveHint=False,
                                 idempotentHint=local != "new_directory", openWorldHint=cloud == "read"))


def _error(code):
    return dict(agent.result("error", code, "inspect_scope_and_prerequisites"), schema=agent.SCHEMA)


def _invoke(payload):
    # Never give a requester a process name, arbitrary CLI flags, or access to stdio.
    allowed = {"HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "WINDIR", "SYSTEMDRIVE",
               "SYSTEMROOT", "PATH", "TEMP", "TMP", "TMPDIR", "LANG", "BYPY_TOKEN_FILE",
               "BDPAN_STATE_KEY_FILE"}
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    proc = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", str(_SCRIPT), "agent", "request"],
                          input=payload, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=3600)
    response = json.loads(proc.stdout)
    if (response.get("schema") != agent.SCHEMA or response.get("cloud_writes") != 0
            or (proc.returncode == 0) != response.get("ok")):
        raise RuntimeError
    return response


class Gateway:
    def __init__(self, args):
        self.cloud = cloud_path(args.cloud_root) if args.cloud_root is not None else None
        self.local = local_path(args.local_root, kind="directory") if args.local_root is not None else None
        self.jobs = None
        if args.jobs_dir is not None:
            _require(self.cloud and self.local)
            directory = local_path(args.jobs_dir)
            _require(not _overlap(directory, self.local))
            from bdpan_jobs import JobManager
            extra = {"queue_only": True} if getattr(args, "queue_only", False) else {}
            if getattr(args, "allow_projects", False):
                extra["allow_projects"] = True
            self.jobs = JobManager(directory, self.cloud, self.local,
                                   allow_upload=args.allow_upload, allow_download=args.allow_download, **extra)
        enabled = {"capabilities"}
        if self.cloud:
            enabled.update(("search-text", "share-prepare"))
        if self.local:
            enabled.add("receive-status")
        if self.cloud and self.local:
            enabled.add("sync-plan")
            if args.allow_download:
                enabled.add("verify-readback")
        self._commands = agent.parser().tools
        self._enabled = {_tool_name(op): op for op in _OPERATIONS if op in enabled}

    def tools(self):
        result = [_definition(op, self._commands[op]) for op in self._enabled.values()]
        if self.jobs is not None:
            result.extend(self.jobs.tools())
        return result

    def _check(self, op, args):
        if op in {"search-text", "sync-plan"}:
            cloud_path(args["remote_root"], self.cloud)
        if op == "sync-plan":
            path = local_path(args["local_root"], self.local, kind="directory")
            # The planner hashes local files as well. Check the contents of this
            # scope before it could encounter a private key, hard link or alias.
            budget = args.get("max_entries", 10000)
            if not 1 <= budget <= 100000:
                raise InvalidArguments
            pending = [path]
            while pending:
                for item in pending.pop().iterdir():
                    budget -= 1
                    if budget < 0:
                        raise OverflowError
                    _safe_component(item.name)
                    info = item.lstat()
                    _require(not getattr(info, "st_file_attributes", 0) & 0x441400)
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(item)
                    else:
                        _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        elif op == "share-prepare":
            _require("approved_sha256" not in args)
            for path in args["paths"]:
                cloud_path(path, self.cloud, file=True)
        elif op == "receive-status":
            local_path(args["state"], self.local, kind="file")
            local_path(args["state"] + ".lock", self.local)
        elif op == "verify-readback":
            cloud_path(args["remote"], self.cloud)
            local_path(args["local"], self.local, kind="new")
            for key in ("sha256_manifest", "directories_manifest"):
                if key in args:
                    local_path(args[key], self.local, kind="file")

    def _capabilities(self, schemas):
        answer = agent.capabilities()
        ops = answer["data"]["operations"]
        allowed = {}
        for op in self._enabled.values():
            entry = ops[op]
            if schemas:
                desc = _definition(op, self._commands[op])
                entry.update(description=desc["description"], inputSchema=desc["inputSchema"])
            allowed[op] = entry
        answer["data"].update(operations=allowed, mcp_tools=[t["name"] for t in self.tools()])
        answer.update(schema=agent.SCHEMA, operation="capabilities", cloud_writes=0)
        return answer

    def call(self, name, arguments):
        try:
            if not isinstance(name, str) or name not in {t["name"] for t in self.tools()}:
                return _error("tool_not_enabled")
            if type(arguments) is not dict:
                raise InvalidArguments
            if name.startswith("baidupan_job_") and self.jobs is not None:
                return self.jobs.call(name, arguments)
            operation = self._enabled[name]
            payload = json.dumps(dict(schema=agent.SCHEMA, operation=operation, arguments=arguments),
                                 ensure_ascii=False, allow_nan=False).encode("utf-8")
            if len(payload) > LIMIT:
                raise InvalidArguments
            self._commands[operation].encode(arguments)
            if operation == "capabilities":
                return self._capabilities(arguments.get("schemas", False))
            self._check(operation, arguments)
            response = _invoke(payload)
            if response.get("operation") != operation:
                return _error("invalid_tool_result")
            if operation == "share-prepare" and response["ok"]:
                _require(response["data"]["executed"] is False and
                         response["data"]["handoff_ready"] is False and "handoff" not in response["data"])
                response["data"]["untrusted_paths"] = True
            return response
        except InvalidArguments:
            return _error("invalid_arguments")
        except OverflowError:
            return _error("inventory_budget")
        except (ValueError, OSError):
            return _error("scope_or_input_denied")
        except (Exception, SystemExit):
            return _error("operation_failed")
