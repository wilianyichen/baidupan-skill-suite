"""Build reproducible runtime bundles from a single snapshot of the Git index.

Only paths reviewed for distribution are eligible. Never enumerate or copy the
working directory, which may contain user credentials, snapshots and live jobs.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import os
import re
import stat
import subprocess
import tarfile
from pathlib import Path, PureWindowsPath

PROJECT = Path(__file__).resolve().parents[1]
SKILLS = {
    "baidupan-apply", "baidupan-archive", "baidupan-batch-runner", "baidupan-cleanup",
    "baidupan-fs", "baidupan-index", "baidupan-monitor", "baidupan-reconcile",
    "baidupan-suite", "baidupan-sync", "baidupan-verify", "bypy-baidu-netdisk",
    "bypy-enhanced",
}
TOP_LEVEL = {"README.md", "LICENSE", "VERSION", "requirements.min.txt", "requirements.mcp.txt"}
TOOLS = {
    "scripts/bootstrap_min_venv.py", "scripts/install_codex_suite_skill.sh",
    "scripts/install_linux.sh", "scripts/update_linux_bundle.sh",
}
# The allowlist answers "may ship". This independent manifest answers "must ship".
# Never derive it from the working tree: an omitted or deleted module would then
# silently become optional, even though local smoke tests can still import it.
REQUIRED = TOP_LEVEL | TOOLS | {f"{skill}/SKILL.md" for skill in SKILLS} | {
    f"{skill}/scripts/{skill.replace('baidupan-', 'bdpan_').replace('-', '_')}.py"
    for skill in SKILLS if skill.startswith("baidupan-") and skill != "baidupan-suite"
} | {
    "SECURITY.md", "baidupan-suite/references/commands.md",
    "docs/guides/agent.md", "docs/guides/share-prepare.md", "docs/guides/text-search.md",
    "docs/guides/mcp.md", "docs/guides/jobs.md", "docs/guides/projects.md",
    "baidupan-monitor/scripts/merkle_tree.py", "baidupan-monitor/scripts/snapshot.py",
    "bypy-baidu-netdisk/references/command-routing.md",
    "bypy-baidu-netdisk/scripts/bdpan.py", "bypy-baidu-netdisk/scripts/bypy_auth.sh",
    "bypy-baidu-netdisk/scripts/bypy_cmd.py", "bypy-baidu-netdisk/scripts/bypy_tree.py",
    "common/__init__.py",
} | {
    f"common/bdpan_{module}.py"
    for module in ("runtime", "client", "inventory", "manifest", "refresh", "scan_state")
} | {
    f"bypy-enhanced/scripts/bdpan_{module}.py"
    for module in (
        "agent", "agent_input", "protection", "share_prepare", "text_search",
        "mcp", "tools", "jobs", "job_store", "runner", "projects", "project_manifest", "project_tree",
        "arrival", "discover", "download", "enhanced", "extensions", "forest",
        "receive", "resume_download", "resume_upload", "target", "transfer",
        "verify_readback", "xpan_share",
    )
}
# Reject known sensitive names even when force-staged. Never print matched values.
PRIVATE_NAME = re.compile(
    r"(?i)(?:^|/)(?:\.bdpan-(?:project|checkpoint)-|control\.lock$|\.env(?:\.|$)|\.bypy(?:/|$)|bypy(?:\.token)?\.json|xpan-cred\.json|"
    r"[^/]*(?:credential|secret|private[-_]key|\.token\.|\.session\.|\.state\.)|"
    r"[^/]*\.(?:key|pem|p12|pfx|log|db|sqlite|bak|jsonl|job|catalog|checkpoint|part|worker\.lock)(?:\.|/|$))"
)
RUNTIME = re.compile(
    r"(?i)(?:^|/)(?:\.venv|\.bypy_runtime|\.bdpan_snapshots|__pycache__|"
    r"cookies?\.txt|tokens?\.json|[^/]*\.(?:token|kdbx|jwk|keystore|pyc))(?:$|/)"
)
PRIVATE_TEXT = re.compile(
    r"""(?ix)
        -----BEGIN [\x20A-Z0-9]*PRIVATE \x20 KEY-----
        | \b(?:gh[pousr]_|github_pat_)[a-z0-9_]{24,}
        | https?://[^\s/@]+:[^\s/@]+@
        | \b(?:access_token|refresh_token|client_secret|secret_key|api_key|password|bduss|stoken)
          ["']?\s*[:=]\s*["'][^"'{}\r\n$]{6,}["']
        | \b(?:access_token|refresh_token|client_secret|secret_key|api_key|password|bduss|stoken)
          [ \t]*[:=][ \t]*(?=[a-z0-9._~+/]*[0-9~-])[a-z0-9._~+/=-]{8,}
        | [\x26?](?:access_token|refresh_token|client_secret)=[a-z0-9._~-]{8,}
        | \bBearer\s+[a-z0-9._~-]{16,}
        | (?:[a-z]:[\\/]+Users[\\/]+|/Users/|/home/)[a-z0-9._-]+[\\/]
    """
)
ADDITIONAL = re.compile(
    r"""(?ix)
        \b(?:app_secret|api_secret|oauth_token|auth_token|private_key|token|cookie|sessionid)
        ["']?\s*[:=]\s*["'][a-z0-9._~+/\-=]{10,}["']
        | \b(?:AKIA|ASIA)[A-Z0-9]{16}\b
        | \b[0-9]+\.[a-f0-9]{32}\.[0-9]+\.[0-9]+\.[0-9]+[.-][a-z0-9_-]+\b
        | \bhttps?://pan\.baidu\.com/s/[a-z0-9_-]{12,}
    """
)
# Only the repository scanner may tolerate exact, inert fixture markers.
# Runtime bundles and release notes have no such exemption.
PLACEHOLDER = re.compile(
    r"(?i)(?:fake|dummy|mock|test|sample|example|placeholder|synthetic|redacted)"
    r"(?:[-_](?:access|refresh|test|value|token|secret|password|key)){0,3}"
    r"|<(?:access_token|refresh_token|client_secret|token|password|redacted)>"
)


def content_findings(data: bytes, *, allow_placeholders: bool = False):
    """Report categories and line numbers only, never matching text."""
    if b"\0" in data:
        yield "binary data requires review"
        return
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        yield "non-UTF-8 data requires review"
        return
    for rule in (PRIVATE_TEXT, ADDITIONAL):
        for match in rule.finditer(text):
            if allow_placeholders:
                value = re.split(r"\s*[:=]\s*", match.group(), maxsplit=1)[-1].strip("'\"")
                if PLACEHOLDER.fullmatch(value):
                    continue
            line = text.count("\n", 0, match.start()) + 1
            yield f"possible credential or private path, line {line}"


class ReleaseError(ValueError):
    """Messages must not contain credential values or raw repository paths."""


def require(ok: object, problem: str) -> None:
    if not ok:
        raise ReleaseError(problem)


def component(value: str) -> str:
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}", value)
            and not value.endswith(".") and not PureWindowsPath(value).is_reserved(),
            "unsafe archive name")
    return value


def tag(value: str) -> str:
    require(re.fullmatch(r"v?\d+\.\d+\.\d+(?:-[a-zA-Z0-9]+(?:[.-][a-zA-Z0-9]+)*)?", value),
            "invalid version")
    return component("v" + value.removeprefix("v"))


def eligible(name: str) -> bool:
    require(not (PRIVATE_NAME.search(name) or RUNTIME.search(name)),
            "sensitive filename or runtime artifact in Git index")
    parts = name.split("/")
    if name in TOP_LEVEL or name in TOOLS or name in {"bypy-enhanced/bundle.json", "SECURITY.md"}:
        return True
    if parts[0] == "common":
        allowed = re.fullmatch(r"common/(?:__init__|bdpan_[a-z0-9_]+)\.py", name)
    elif parts[0] == "docs":
        allowed = re.fullmatch(r"docs/(?:guides|plans|releases)/[a-zA-Z0-9][a-zA-Z0-9._-]*\.md", name)
    elif parts[0] in SKILLS:
        if parts[1:2] == ["tests"]:
            return False
        allowed = re.fullmatch(
            r"SKILL\.md|references/[a-zA-Z0-9][a-zA-Z0-9._-]*\.md|"
            r"scripts/(?:bdpan(?:_[a-z0-9_]+)?|bypy_cmd|bypy_tree|directory_upload|"
            r"merkle_tree|snapshot|__init__)\.py|scripts/bypy_auth\.sh",
            "/".join(parts[1:]),
        )
    else:
        # CI, tests, release tooling, and all other project files are not runtime inputs.
        return False
    require(allowed, "unexpected path in a runtime directory")
    if name.endswith(".md"):
        component(parts[-1])
    return True


def git(root: Path, *args: str, stdin: bytes = b"") -> bytes:
    # Do not permit object replacement or an implicit network fetch in a partial clone.
    env = dict(os.environ, GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    try:
        result = subprocess.run(["git", "-C", str(root), *args], input=stdin,
                                capture_output=True, timeout=60, env=env, check=False)
    except subprocess.TimeoutExpired:
        raise ReleaseError("Git snapshot timeout") from None
    require(result.returncode == 0, "cannot read local Git index or blobs")
    return result.stdout


def snapshot(root: Path) -> dict[str, bytes]:
    """Keep a pinned set of object IDs, even if the working tree changes."""
    require(not git(root, "rev-parse", "--show-prefix").strip(), "expected a Git repository root")
    selected = {}
    for record in git(root, "ls-files", "--stage", "-z").split(b"\0"):
        if not record:
            continue
        header, path = record.split(b"\t", 1)
        mode, oid, stage = header.split()
        require(stage == b"0" and mode in (b"100644", b"100755"),
                "unmerged index, symlink or non-regular index entry")
        name = path.decode("utf-8")
        if eligible(name):
            selected[name] = oid
    missing = sorted(REQUIRED - selected.keys())
    if missing:
        raise ReleaseError("missing required staged release files: " + ", ".join(missing))
    require(len({name.casefold() for name in selected}) == len(selected),
            "case-insensitive filename collision in staged release files")
    raw = io.BytesIO(git(root, "cat-file", "--batch", stdin=b"\n".join(selected.values()) + b"\n"))
    files = {}
    for name, oid in selected.items():
        header = raw.readline().split()
        require(len(header) == 3 and header[:2] == [oid, b"blob"], "missing staged file")
        size = int(header[2])
        data = raw.read(size)
        require(len(data) == size and raw.read(1) == b"\n", "truncated Git blob")
        finding = next(content_findings(data), None)
        if finding:
            raise ReleaseError(f"staged {name}: {finding}")
        files[name] = data
    return files


def bundle(files: dict[str, bytes], root_name: str) -> bytes:
    component(root_name)
    output = io.BytesIO()
    with (
        gzip.GzipFile(filename="", fileobj=output, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w|", format=tarfile.PAX_FORMAT) as archive,
    ):
        for name, data in sorted(files.items()):
            require(eligible(name), "unsupported archive member")
            info = tarfile.TarInfo(f"{root_name}/{name}")
            info.mode = 0o755 if name.endswith(".sh") else 0o644
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return output.getvalue()


def publish(directory: Path, archive_name: str, archive: bytes,
            extra: dict[str, bytes] | None = None) -> str:
    component(archive_name)
    require(archive_name.endswith(".tar.gz"), "expected a .tar.gz archive")
    digest = hashlib.sha256(archive).hexdigest()
    checksum = archive_name.removesuffix(".tar.gz") + ".sha256"
    outputs = {
        archive_name: archive,
        checksum: f"{digest}  {archive_name}\n".encode("ascii"),
        **(extra or {}),
    }
    directory = directory.expanduser().absolute()
    require(".." not in directory.parts, "use a normalized output directory")
    for parent in (*reversed(directory.parents), directory):
        if os.path.lexists(parent):
            st = parent.lstat()
            require(stat.S_ISDIR(st.st_mode) and not getattr(st, "st_file_attributes", 0) & 0x400,
                    "unsafe output directory")
    directory.mkdir(parents=True, exist_ok=True)
    for name in outputs:
        component(name)
        require(not os.path.lexists(directory / name), "output already exists, choose a fresh directory")
    for name, data in outputs.items():
        with (directory / name).open("xb") as handle:
            handle.write(data)
    return digest
