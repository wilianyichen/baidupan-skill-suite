#!/usr/bin/env python3
"""Build a versioned runtime, release notes and SHA-256 from staged files."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from release_guard import PROJECT, ReleaseError, bundle, publish, require, snapshot, tag


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--version", help="Optional assertion against the staged VERSION")
    parser.add_argument("--output-dir", type=Path, default=PROJECT / "dist")
    args = parser.parse_args()
    try:
        files = snapshot(PROJECT)
        version = tag(files["VERSION"].decode().strip())
        if args.version is not None:
            require(tag(args.version) == version, "version differs from staged VERSION")
        note = f"docs/releases/{version}.md"
        require(note in files, "missing staged release notes")
        prefix = f"baidupan-skill-suite-{version}"
        archive_name = f"{prefix}-linux.tar.gz"
        checksum = publish(args.output_dir, archive_name, bundle(files, "baidupan-tools"),
                           {f"{prefix}-release-notes.md": files[note]})
    except ReleaseError as exc:
        parser.error(str(exc))
    except (OSError, ValueError, TimeoutError):
        parser.error("failed reading staged inputs or creating release outputs")
    print(f"{checksum}  {archive_name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
