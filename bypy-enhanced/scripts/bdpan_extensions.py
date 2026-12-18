"""Portable public entry points. No credential storage, refresh or provisioning."""
import argparse
import contextlib
import importlib.util
import io
import json
import os
import sys


VERSION = "0.2.0-rc.1"
_DOWNLOADS = {"download-verified": "download", "batch-download-verified": "batch-download"}
COMMANDS = frozenset((
    "receive", "resume-upload", "resume-download", "verify-readback", "forest",
    "read-text", "server-search", "share-plan", "version", "doctor", "auth-status",
    "agent", *_DOWNLOADS,
))


def report():
    """Probe local state protection without reading cloud credentials or journals."""
    from bdpan_protection import StateError, StateProtector, backend

    modules = {name: importlib.util.find_spec(name) is not None
               for name in ("requests", "pypdf", "defusedxml")}
    reason = "ready"
    try:
        StateProtector("bdpan-doctor", os.devnull)
    except StateError as exc:
        reason = str(exc)
    ready = reason == "ready"
    return dict(version=VERSION, offline=True, account_checked=False, modules=modules,
                state_backend=backend(), state_ready=ready, state_reason=reason,
                windows_dpapi=os.name == "nt" and ready,
                receive_ready_local=modules["requests"] and ready,
                resume_upload_ready_local=modules["requests"] and ready)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "参数无效，请查看 --help。不要传入凭据。\n")


def _auth_status(args, get_token):
    """Verify one expected object, without dlink, redirects, refresh or retries."""
    import requests
    from bdpan_download import _identity, _META

    try:
        identity = _identity(dict(path=args.remote, fs_id=args.fs_id, size=args.size, isdir=0))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            token = get_token()
        if not isinstance(token, str) or not token.strip():
            raise ValueError
        with requests.Session() as client:
            client.trust_env = False
            query = dict(method="filemetas", fsids=json.dumps([identity[0]]), access_token=token)
            with client.get(_META, params=query, timeout=(15, 45), allow_redirects=False) as r:
                if r.status_code != 200:
                    raise ValueError
                obj = r.json()
        rows = obj.get("list")
        verified = (str(obj.get("errno")) == "0" and str(obj.get("error_code", 0)) == "0"
                    and isinstance(rows, list) and len(rows) == 1
                    and _identity(rows[0]) == identity
                    and all(str(rows[0].get(key, 0)) == "0" for key in ("errno", "error_code")))
    except (Exception, SystemExit):
        # Legacy callbacks may exit. HTTP exception messages can contain signed URLs.
        verified = False
    print(json.dumps(dict(metadata_verified=verified, content_verified=False, writes=0)))
    return 0 if verified else 1


def main(argv, list_files, get_token):
    """argv starts at the subcommand. Inject read-only listing and credential callbacks."""
    if not argv or argv[0] not in COMMANDS:
        print("未知增强命令", file=sys.stderr)
        return 2
    name = argv[0]
    if name in ("version", "doctor", "auth-status"):
        p = _Parser(prog="bdpan_enhanced.py " + name, allow_abbrev=False)
        if name == "auth-status":
            p.add_argument("remote", help="用于验证授权的已知文件绝对路径")
            p.add_argument("--fs-id", required=True, help="已知文件 ID")
            p.add_argument("--size", required=True, help="已知文件字节数")
        args = p.parse_args(argv[1:])
        if name == "auth-status":
            return _auth_status(args, get_token)
        print(VERSION if name == "version" else json.dumps(report(), sort_keys=True))
        return 0

    if name == "agent":
        from bdpan_agent import cli
    elif name in _DOWNLOADS or name == "forest":
        from bdpan_transfer import cli
        argv = [_DOWNLOADS.get(name, name), *argv[1:]]
    elif name == "receive":
        from bdpan_receive import cli
    elif name == "resume-upload":
        from bdpan_resume_upload import cli
    elif name == "resume-download":
        from bdpan_resume_download import cli
    elif name == "verify-readback":
        from bdpan_verify_readback import cli
    else:
        from bdpan_discover import cli
    return cli(argv, list_files, get_token)
