#!/usr/bin/env python3
"""Build a runtime archive and SHA-256 sidecar from the reviewed Git index."""
from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from release_guard import PROJECT, ReleaseError, bundle, publish, snapshot


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--output-dir", type=Path, default=PROJECT / "dist")
    parser.add_argument("--package-name", default="")
    parser.add_argument("--root-name", default="baidupan-tools")
    args = parser.parse_args()
    filename = args.package_name or f"baidupan-tools-linux-{datetime.now():%Y%m%d-%H%M%S}"
    if not filename.endswith(".tar.gz"):
        filename += ".tar.gz"
    try:
        archive = bundle(snapshot(PROJECT), args.root_name)
        checksum = publish(args.output_dir, filename, archive)
    except ReleaseError as exc:
        parser.error(str(exc))
    except (OSError, ValueError, TimeoutError):
        parser.error("failed reading staged inputs or creating release outputs")
    print(f"{checksum}  {filename}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
