#!/usr/bin/env python3
"""百度网盘技能项目的跨平台运行时工具。"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

TOKEN_ENV_VAR = "BYPY_TOKEN_FILE"
TOKEN_FILENAME = "bypy.token.json"
BYPY_NATIVE_TOKEN_FILENAME = "bypy.json"
BYPY_CONFIG_DIR_ENV = "BYPY_CONFIG_DIR"
DEFAULT_BYPY_DIRNAME = ".bypy"
BYPY_RUNTIME_DIRNAME = ".bypy_runtime"
PROXY_MODE_ENV_VAR = "BDPAN_PROXY_MODE"
PROXY_ENV_KEYS = ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy")
DEFAULT_CONNECT_TIMEOUT = 10
DEFAULT_READ_TIMEOUT = 60


def configure_stdio() -> None:
    """尽量把标准输出切到 UTF-8，减少 Windows 终端乱码。"""
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is None or not hasattr(stream, "reconfigure"):
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            continue


def proxy_mode() -> str:
    value = os.environ.get(PROXY_MODE_ENV_VAR, "auto").strip().lower()
    if value in {"1", "true", "yes", "on", "proxy"}:
        return "proxy"
    if value in {"0", "false", "no", "off", "direct"}:
        return "direct"
    return "auto"


def should_use_proxy_env() -> bool:
    mode = proxy_mode()
    if mode == "proxy":
        return True
    if mode == "direct":
        return False
    return any(os.environ.get(key) for key in PROXY_ENV_KEYS)


def disable_proxy_env() -> None:
    """禁用代理环境变量，避免百度网盘 API 误走代理。"""
    for key in PROXY_ENV_KEYS:
        os.environ[key] = ""
    os.environ["NO_PROXY"] = "*"
    os.environ["no_proxy"] = "*"


def configure_requests_session(session) -> None:
    """统一 requests Session 的代理行为。"""
    session.trust_env = should_use_proxy_env()


def request_timeout(read_timeout: float = DEFAULT_READ_TIMEOUT) -> tuple[int, int | float]:
    """统一 requests timeout，避免连接不可达时长时间挂起。"""
    return (DEFAULT_CONNECT_TIMEOUT, read_timeout)


def configure_runtime() -> None:
    configure_stdio()
    if not should_use_proxy_env():
        disable_proxy_env()


def get_repo_root(script_file: str) -> Path:
    return Path(script_file).resolve().parents[2]


def default_bypy_token_path() -> Path:
    return Path.home() / DEFAULT_BYPY_DIRNAME / TOKEN_FILENAME


def default_bypy_native_token_path() -> Path:
    return Path.home() / DEFAULT_BYPY_DIRNAME / BYPY_NATIVE_TOKEN_FILENAME


def token_candidates(script_file: str) -> list[Path]:
    """Explicit configuration is authoritative. Never discover credentials in a checkout."""
    env_token = os.environ.get(TOKEN_ENV_VAR)
    if env_token:
        return [Path(env_token).expanduser()]
    return [default_bypy_token_path(), default_bypy_native_token_path()]


def resolve_token_file(script_file: str) -> Path | None:
    for candidate in token_candidates(script_file):
        if candidate.is_file():
            return candidate
    return None


def describe_token_search_order(script_file: str) -> list[str]:
    return [str(path) for path in token_candidates(script_file)]


def load_token_data(script_file: str) -> tuple[Path, dict]:
    token_path = resolve_token_file(script_file)
    if token_path is None:
        raise FileNotFoundError("未找到可用的 token 文件")
    try:
        with token_path.open("r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except (ValueError, OSError):
        raise KeyError("token 文件无效或无法读取") from None
    if not isinstance(data, dict):
        raise KeyError("token 文件内容无效")
    return token_path, data


def load_access_token(script_file: str) -> str:
    _, data = load_token_data(script_file)
    token = data.get("access_token")
    if not isinstance(token, str) or not token.strip():
        raise KeyError("token 文件缺少 access_token 字段")
    return token


def write_private_file(path: Path, content: bytes) -> None:
    """Create privately and replace atomically, preserving the previous file on failure."""
    pending = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".bypy-", delete=False) as handle:
            pending = Path(handle.name)
            handle.write(content)
        os.replace(pending, path)
        pending = None
    except OSError:
        raise RuntimeError("无法安全保存 token 文件") from None
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def ensure_bypy_token_file(script_file: str) -> Path:
    """Prepare the native bypy file only when its default location is empty."""
    resolved = resolve_token_file(script_file)
    if resolved is None:
        raise FileNotFoundError("未找到可用的 token 文件")
    native = default_bypy_native_token_path()
    if not native.exists():
        write_private_file(native, resolved.read_bytes())
    return native


def prepare_bypy_config_dir(script_file: str) -> Path:
    """Never fall back to the working directory or a shared temporary directory."""
    env_dir = os.environ.get(BYPY_CONFIG_DIR_ENV)
    config_dir = Path(env_dir).expanduser() if env_dir else Path.home() / BYPY_RUNTIME_DIRNAME
    if not env_dir and config_dir.resolve() != Path.home().resolve() / BYPY_RUNTIME_DIRNAME:
        raise RuntimeError("默认 bypy 配置目录存在重定向，请显式设置 BYPY_CONFIG_DIR")
    resolved = resolve_token_file(script_file)
    if resolved is None:
        raise FileNotFoundError("未找到可用的 token 文件")
    native = config_dir / BYPY_NATIVE_TOKEN_FILENAME
    if native.resolve() != resolved.resolve():
        write_private_file(native, resolved.read_bytes())
    return config_dir


class PublicError(RuntimeError):
    """Contains only fixed messages and numeric server status codes."""


def api_error(operation: str, result: dict) -> PublicError:
    code = result.get("errno", result.get("error_code"))
    detail = f" (errno={code})" if type(code) is int else ""
    return PublicError(f"{operation} 失败{detail}")


def safe_error(error: Exception) -> str:
    """Never print raw exception strings, URLs, payloads or authorization headers."""
    if isinstance(error, PublicError):
        return str(error)
    status = getattr(getattr(error, "response", None), "status_code", None)
    if type(status) is int:
        return f"HTTP {status}"
    return type(error).__name__


def quiet_bypy(operation, *args, **kwargs):
    """Keep third-party diagnostics out of CLI logs, even when a request fails."""
    with open(os.devnull, "w", encoding="utf-8") as sink, redirect_stdout(sink), redirect_stderr(sink):
        try:
            return operation(*args, **kwargs)
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - isolate third-party diagnostics
            raise PublicError(f"bypy 调用失败 ({safe_error(exc)})") from None


def bypy_files(client, path: str) -> list[dict]:
    """ByPy.list returns a status code. Read only the requested formatted fields."""
    code = quiet_bypy(client.list, path, fmt="$t\t$s\t$f")
    if code != 0:
        raise PublicError("bypy 列出目录失败")
    files = []
    for record in client.file_list:
        kind, size, name = record.split("\t", 2)
        if kind not in {"D", "F"} or not name or name in {".", ".."} or "/" in name:
            raise PublicError("bypy 列表记录无效")
        files.append({"name": name, "size": int(size), "isdir": kind == "D"})
    return files


def python_command() -> str:
    return sys.executable or "python"


def shell_join(parts: list[str]) -> str:
    if os.name == "nt":
        return subprocess.list2cmdline(parts)
    return " ".join(shlex.quote(part) for part in parts)
