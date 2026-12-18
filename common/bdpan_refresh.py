#!/usr/bin/env python3
"""百度网盘 OAuth Token 自动刷新模块。

功能：
- 用 refresh_token 向百度 OAuth 换取新的 access_token
- 仅更新当前选中的 token 文件，OAuth 应用凭证来自环境变量
- 可独立运行或作为库调用
- 支持"--check-only"仅检查过期状态，不执行刷新

用法：
  # 主动刷新（用于 cron）
  python common/bdpan_refresh.py /path/to/script_using_token.py

  # 仅检查 token 是否即将过期（用于监控）
  python common/bdpan_refresh.py --check-only /path/to/script_using_token.py
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import requests

if __package__:
    from . import bdpan_runtime as runtime
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import bdpan_runtime as runtime

TOKEN_URL = "https://openapi.baidu.com/oauth/2.0/token"
REFRESH_BEFORE_SECONDS = 5 * 24 * 3600


def _selected(script_file: str) -> tuple[Path, dict]:
    try:
        return runtime.load_token_data(script_file)
    except (OSError, KeyError):
        raise runtime.PublicError("未找到有效的 token 文件") from None


def _utc_time(timestamp: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(timestamp))


def _save(path: Path, access_token: str, refresh_token: str, expires_in: int) -> list[str]:
    now_ts = int(time.time())
    data = {
        "access_token": access_token,
        "expires_in": expires_in,
        "refresh_token": refresh_token,
        "scope": "basic netdisk",
        "session_key": "",
        "session_secret": "",
        "_obtained_at": now_ts,
        "_obtained_at_human": _utc_time(now_ts),
    }
    runtime.write_private_file(path, json.dumps(data, indent=2).encode("utf-8"))
    return [str(path)]


def save_token(script_file: str, access_token: str, refresh_token: str,
               expires_in: int = 2592000) -> list[str]:
    """Write only to the active credential file, or the configured default for initial setup."""
    target = runtime.resolve_token_file(script_file) or runtime.token_candidates(script_file)[0]
    return _save(target, access_token, refresh_token, expires_in)


def _exchange(data: dict) -> dict:
    old = data.get("refresh_token")
    if not isinstance(old, str) or not old.strip():
        raise runtime.PublicError("缺少 refresh_token，请重新授权")
    client_id = os.environ.get("BAIDU_XPAN_CLIENT_ID")
    secret = os.environ.get("BAIDU_XPAN_CLIENT_SECRET")
    if not client_id or not secret:
        raise runtime.PublicError("刷新需要 BAIDU_XPAN_CLIENT_ID 和 BAIDU_XPAN_CLIENT_SECRET")
    payload = {
        "grant_type": "refresh_token",
        "refresh_token": old,
        "client_id": client_id,
        "client_secret": secret,
    }
    try:
        with requests.Session() as session:
            runtime.configure_requests_session(session)
            resp = session.post(TOKEN_URL, data=payload, timeout=runtime.request_timeout(30),
                                allow_redirects=False)
            if resp.status_code != 200:
                raise runtime.PublicError("OAuth 刷新失败，请检查授权和应用配置")
            result = resp.json()
    except (requests.RequestException, ValueError):
        raise runtime.PublicError("OAuth 请求失败或响应无效") from None

    if not isinstance(result, dict) or "error" in result:
        raise runtime.PublicError("OAuth 刷新失败，请检查授权和应用配置")
    access = result.get("access_token")
    refresh = result.get("refresh_token", old)
    try:
        expires = int(result.get("expires_in", 2592000))
    except (ValueError, TypeError, OverflowError):
        raise runtime.PublicError("OAuth 有效期无效") from None
    if expires <= 0 or not all(isinstance(t, str) and t.strip() for t in (access, refresh)):
        raise runtime.PublicError("OAuth 新凭证无效，原凭证未更改")
    return {"access_token": access, "refresh_token": refresh, "expires_in": expires}


def refresh_access_token(script_file: str) -> dict:
    return _exchange(_selected(script_file)[1])


def refresh_and_save(script_file: str) -> dict:
    path, previous = _selected(script_file)
    new_data = _exchange(previous)
    new_data["_written"] = _save(path, **new_data)
    return new_data


def check_status(script_file: str) -> dict:
    """Check the selected file locally without triggering a refresh."""
    status = {"status": "missing", "days_remaining": None, "obtained_at": None}
    try:
        _, data = _selected(script_file)
    except runtime.PublicError:
        return status
    if not data.get("refresh_token"):
        return {**status, "status": "no_refresh_token"}
    try:
        obtained = int(data["_obtained_at"])
        expiry = obtained + int(data.get("expires_in", 2592000))
        remaining = expiry - int(time.time())
        state = "expired" if remaining <= 0 else ("expiring_soon" if remaining <= REFRESH_BEFORE_SECONDS else "ok")
        return {
            "status": state,
            "days_remaining": round(remaining / 86400, 1),
            "obtained_at": _utc_time(obtained),
            "expires_at": _utc_time(expiry),
        }
    except (ValueError, KeyError, TypeError, OSError, OverflowError):
        return {**status, "status": "unknown_expiry"}


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(
        description="百度网盘 OAuth Token 自动刷新工具",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例：
  python bdpan_refresh.py /path/to/suite/bypy-enhanced/scripts/bdpan_enhanced.py
  python bdpan_refresh.py --check-only /path/to/suite/bypy-enhanced/scripts/bdpan_enhanced.py
        """,
    )
    parser.add_argument("script_file", help="工具套件中的任意脚本文件路径")
    parser.add_argument(
        "--check-only", action="store_true",
        help="仅检查 token 过期状态，不执行刷新",
    )
    parser.add_argument(
        "--force", action="store_true",
        help="即使 token 未过期也强制刷新",
    )
    args = parser.parse_args()

    if args.check_only:
        status = check_status(args.script_file)
        print(f"状态: {status['status']}")
        if status.get("obtained_at"):
            print(f"获取时间: {status['obtained_at']}")
        if status.get("expires_at"):
            print(f"过期时间: {status['expires_at']}")
        if status.get("days_remaining") is not None:
            print(f"剩余天数: {status['days_remaining']:.1f}")
        sys.exit(0 if status["status"] == "ok" else 1)

    if not args.force:
        status = check_status(args.script_file)
        if status["status"] == "ok":
            print(f"Token 状态正常（{status['days_remaining']:.1f} 天后过期），跳过刷新")
            print(f"过期时间: {status.get('expires_at', '未知')}")
            return

    print("正在刷新百度网盘 access_token ...")
    try:
        result = refresh_and_save(args.script_file)
        print("✅ Token 刷新成功！")
        print(f"  expires_in: {result['expires_in']} 秒 ({result['expires_in'] // 86400} 天)")
    except RuntimeError as e:
        print(f"❌ 刷新失败: {runtime.safe_error(e)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
