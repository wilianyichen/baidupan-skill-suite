#!/usr/bin/env python3
"""Offline checks of the release built from the current Git index."""
from __future__ import annotations

import argparse
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from release_guard import PROJECT, ReleaseError, bundle, require, snapshot


def verify(artifact: Path) -> dict:
    files = snapshot(PROJECT)
    expected = bundle(files, "baidupan-tools")
    require(artifact.read_bytes() == expected, "artifact differs from staged release")
    digest = sha256(expected).hexdigest()
    require(artifact.name.endswith(".tar.gz"), "expected .tar.gz")
    checksum = artifact.with_name(artifact.name.removesuffix(".tar.gz") + ".sha256")
    require(checksum.read_text("ascii").strip() == f"{digest}  {artifact.name}",
            "invalid checksum file")
    version = files["VERSION"].decode().strip()
    with tempfile.TemporaryDirectory(prefix="bdpan smoke ") as temp:
        root = Path(temp).resolve()
        home = root / "empty home"
        home.mkdir()
        # Only launch byte-identical entries built from the previously checked index.
        with tarfile.open(fileobj=io.BytesIO(expected), mode="r:gz") as archive:
            for member in archive:
                name = member.name.removeprefix("baidupan-tools/")
                require(member.isfile() and name in files, "unexpected archive member")
                payload = archive.extractfile(member).read()
                require(payload == files[name], "archive payload mismatch")
                dest = root / "dist" / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.open("xb") as handle:
                    handle.write(payload)
        env = {k: v for k, v in os.environ.items()
               if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "LANG"}}
        env.update(HOME=str(home), USERPROFILE=str(home), TMP=str(root), TEMP=str(root),
                   TMPDIR=str(root), BYPY_TOKEN_FILE=str(home / "absent"))
        commands = 0

        def run(script, *args, expected_code=0):
            nonlocal commands
            result = subprocess.run(
                [sys.executable, "-I", "-B", "-X", "utf8", root / "dist" / script, *args],
                stdin=subprocess.DEVNULL, env=env, cwd=home, capture_output=True, timeout=40)
            require(result.returncode == expected_code,
                    f"unexpected exit for {Path(script).name} {' '.join(args)}")
            commands += 1
            return (result.stderr if expected_code else result.stdout).decode("utf8")

        main = "bypy-enhanced/scripts/bdpan_enhanced.py"
        for filename in sorted(files):
            if "/scripts/" not in filename or not filename.endswith(".py"):
                continue
            if (filename == main or filename.startswith("bypy-baidu-netdisk/")
                    or (filename.startswith("baidupan-") and Path(filename).name.startswith("bdpan_"))):
                run(filename, "--help")
        for cmd in ("receive", "resume-upload", "resume-download", "verify-readback", "forest",
                    "download-verified", "batch-download-verified", "server-search", "read-text"):
            run(main, cmd, "--help")
        run("bypy-enhanced/scripts/bdpan_mcp.py", "--help")
        run("bypy-enhanced/scripts/bdpan_runner.py", "--help")
        for operation in ("capabilities", "sync-plan", "search-text", "share-prepare",
                          "receive-status", "verify-readback"):
            run(main, "agent", operation, "--help")
        agent = json.loads(run(main, "agent", "capabilities", "--schemas"))
        require(agent["schema"] == "baidupan.agent.v1" and agent["status"] == "complete"
                and agent["cloud_writes"] == 0 and not agent["data"]["account_checked"]
                and len(agent["data"]["operations"]) == 6
                and all("inputSchema" in op for op in agent["data"]["operations"].values()),
                "invalid agent capabilities")
        require(run(main, "version").strip() == version, "version mismatch")
        doctor = json.loads(run(main, "doctor"))
        windows = os.name == "nt"
        require(doctor["offline"] and not doctor["account_checked"] and doctor["modules"]["requests"]
                and doctor["windows_dpapi"] == windows and doctor["receive_ready_local"] == windows
                and doctor["resume_upload_ready_local"] == windows, "unexpected local capability report")
        detail = json.loads(run(main, "receive", "doctor", expected_code=0 if windows else 1))
        if windows:
            require(detail["ready_local"] and not detail["cloud_verified"], "unexpected receive report")
        else:
            require(detail["error"] == "local_setup", "unconfigured state did not stop safely")
            if sys.platform == "linux":
                require(doctor["state_reason"] == "key_not_configured", "unexpected state failure")
                private = root / "temporary private"
                private.mkdir(mode=0o700)
                key = private / "test.key"
                with key.open("xb") as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    stream.write(os.urandom(32))
                env["BDPAN_STATE_KEY_FILE"] = str(key)
                report = json.loads(run(main, "agent", "capabilities"))["data"]
                require(report["state_backend"] == "linux-aesgcm" and report["state_ready"]
                        and report["resume_upload_ready_local"] and report["receive_ready_local"]
                        and not report["windows_dpapi"], "Linux state protection unavailable")
                require(json.loads(run(main, "receive", "doctor"))["ready_local"], "journal unavailable")
        require(not any(home.iterdir()), "unexpected offline files in home")
        return dict(version=version, files=len(files), checks=commands, sha256=digest,
                    windows_dpapi=windows, account_checked=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifact", type=Path)
    try:
        print(json.dumps(verify(parser.parse_args().artifact)))
    except (OSError, ValueError, KeyError, ReleaseError, subprocess.TimeoutExpired) as exc:
        parser.error(str(exc) if isinstance(exc, ReleaseError) else type(exc).__name__)
