#!/usr/bin/env python3
"""Check the complete Git index or reachable history without opening checkout data.

Exit codes are 0 for a clean scan, 1 for findings and 2 for an incomplete scan.
Only relative filenames, categories and line numbers are reported.
"""
from __future__ import annotations

import argparse
import io
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from release_guard import (
    PRIVATE_NAME,
    PROJECT,
    RUNTIME,
    ReleaseError,
    git,
    require,
)
from release_guard import content_findings as scan_content


def entries(root: Path, history: str | None):
    """Yield Git mode, object ID and path from immutable trees or one staged snapshot."""
    if history is None:
        require(not git(root, "rev-parse", "--show-prefix").strip(), "expected repository root")
        records = git(root, "ls-files", "--stage", "-z")
        for record in records.split(b"\0"):
            if record:
                header, path = record.split(b"\t", 1)
                mode, oid, stage = header.split()
                require(stage == b"0", "unresolved Git index")
                yield mode, oid, path
        return
    require(history == "HEAD" or re.fullmatch(r"[a-fA-F0-9]{7,64}", history),
            "expected HEAD or hexadecimal commit ID")
    require(git(root, "rev-parse", "--is-shallow-repository").strip() == b"false",
            "complete history required for a history scan")
    commit = git(root, "rev-parse", "--verify", history + "^{commit}").strip().decode("ascii")
    for revision in git(root, "rev-list", commit).decode("ascii").splitlines():
        for record in git(root, "ls-tree", "-rz", revision).split(b"\0"):
            if record:
                header, path = record.split(b"\t", 1)
                mode, _, oid = header.split()
                yield mode, oid, path


def content_findings(data: bytes):
    """Check the same rules as the packager, permitting exact inert markers."""
    yield from scan_content(data, allow_placeholders=True)


def inspect_tree(root: Path, history: str | None = None) -> tuple[int, int, list[str]]:
    by_oid: dict[bytes, set[str]] = {}
    problems = set()
    paths = set()
    for mode, oid, raw_path in entries(root, history):
        name = raw_path.decode("utf-8")
        paths.add(name)
        # Do not let unusual filenames inject control characters into CI logs.
        label = name if re.fullmatch(r"[\w./-]{1,240}", name) else "[redacted filename]"
        if PRIVATE_NAME.search(name) or RUNTIME.search(name):
            problems.add(f"{label} (private filename or runtime artifact)")
        if mode not in (b"100644", b"100755"):
            problems.add(f"{label} (link or non-regular Git entry)")
            continue
        by_oid.setdefault(oid, set()).add(label)
    require(by_oid, "no regular Git files to scan")
    batch = b"\n".join(by_oid) + b"\n"
    raw = io.BytesIO(git(root, "cat-file", "--batch", stdin=batch))
    for oid, names in by_oid.items():
        header = raw.readline().split()
        require(len(header) == 3 and header[:2] == [oid, b"blob"], "missing Git blob")
        size = int(header[2])
        data = raw.read(size)
        require(len(data) == size and raw.read(1) == b"\n", "truncated Git blob")
        for finding in content_findings(data):
            problems.update(f"{name} ({finding})" for name in names)
    return len(paths), len(by_oid), sorted(problems)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--history", metavar="COMMIT", help="Scan commit and ancestors instead of index")
    args = parser.parse_args()
    try:
        paths, blobs, problems = inspect_tree(PROJECT, args.history)
    except ReleaseError as exc:
        parser.error(str(exc))
    except (OSError, ValueError):
        parser.error("Git data could not be checked")
    print(f"Checked {paths} paths and {blobs} Git blobs, {len(problems)} finding(s)")
    for finding in problems:
        print(finding)
    return int(bool(problems))


if __name__ == "__main__":
    raise SystemExit(main())
