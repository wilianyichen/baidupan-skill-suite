#!/usr/bin/env bash
set -euo pipefail

BUNDLE_PATH="${1:-}"
INSTALL_PARENT="${2:-$HOME/tools}"
ROOT_NAME="${3:-baidupan-tools}"
TARGET_DIR="$INSTALL_PARENT/$ROOT_NAME"

if [ -z "$BUNDLE_PATH" ]; then
  echo "Usage: bash update_linux_bundle.sh <bundle.tar.gz> [install_parent] [root_name]" >&2
  exit 1
fi

if [ ! -f "$BUNDLE_PATH" ]; then
  echo "ERROR: bundle not found: $BUNDLE_PATH" >&2
  exit 1
fi

if [[ ! "$ROOT_NAME" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
  echo "ERROR: invalid installation root name" >&2
  exit 1
fi
if [ -L "$TARGET_DIR" ] || { [ -e "$TARGET_DIR" ] && [ ! -d "$TARGET_DIR" ]; }; then
  echo "ERROR: target must be a regular installation directory" >&2
  exit 1
fi
mkdir -p -- "$INSTALL_PARENT"
TMP_DIR="$(mktemp -d "$INSTALL_PARENT/.bdpan-update.XXXXXXXX")"
STAMP="$(date +%Y%m%d-%H%M%S)"
BACKUP_DIR="${TARGET_DIR}.bak-${STAMP}"

cleanup() {
  rm -rf -- "$TMP_DIR"
}
trap cleanup EXIT

echo "[1/6] verify layout and extract bundle"
python3 -I -B - "$BUNDLE_PATH" "$TMP_DIR" "$ROOT_NAME" <<'PY'
import shutil
import sys
import tarfile
from pathlib import Path, PurePosixPath

bundle, staging, root = sys.argv[1:]
private = {".venv", ".bypy", ".bdpan_snapshots", ".bypy_runtime", ".env",
           "bypy.token.json", "bypy.json", "xpan-cred.json", "cookies.txt"}
with tarfile.open(bundle, "r:gz") as archive:
    for entry in archive:
        path = PurePosixPath(entry.name)
        if (not path.parts or path.parts[0] != root or ".." in path.parts
                or "\\" in entry.name or ":" in entry.name
                or any(part.casefold() in private for part in path.parts[1:])
                or not (entry.isdir() or entry.isfile())):
            raise SystemExit("ERROR: unsafe archive entry or bundled runtime data")
        target = Path(staging, *path.parts)
        if entry.isdir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.extractfile(entry) as source, target.open("xb") as output:
            shutil.copyfileobj(source, output)
        target.chmod(0o755 if entry.mode & 0o111 else 0o644)
for required in ("scripts/bootstrap_min_venv.py", "bypy-enhanced/scripts/bdpan_enhanced.py"):
    if not Path(staging, root, required).is_file():
        raise SystemExit("ERROR: incomplete bundle")
PY

if [ -e "$BACKUP_DIR" ] || [ -L "$BACKUP_DIR" ]; then
  echo "ERROR: backup path already exists" >&2
  exit 1
fi

if [ -d "$TARGET_DIR" ]; then
  echo "[2/6] keep previous installation and private data in $BACKUP_DIR"
  mv -- "$TARGET_DIR" "$BACKUP_DIR"
else
  echo "[2/6] no previous install, skip backup"
fi

echo "[3/6] deploy new files without copying private state"
mv -- "$TMP_DIR/$ROOT_NAME" "$TARGET_DIR"

echo "[4/6] create a fresh venv"
python3 "$TARGET_DIR/scripts/bootstrap_min_venv.py"

echo "[5/6] install or refresh Codex suite skill"
if [ -f "$TARGET_DIR/scripts/install_codex_suite_skill.sh" ] && [ -f "$TARGET_DIR/baidupan-suite/SKILL.md" ]; then
  bash "$TARGET_DIR/scripts/install_codex_suite_skill.sh" "$TARGET_DIR"
else
  echo "WARN: baidupan-suite or install_codex_suite_skill.sh not found, skipped skill install" >&2
fi

echo "[6/6] offline smoke test"
"$TARGET_DIR/.venv/bin/python" "$TARGET_DIR/bypy-enhanced/scripts/bdpan_enhanced.py" --help >/dev/null

echo
echo "Update completed."
echo "Current install: $TARGET_DIR"
if [ -d "$BACKUP_DIR" ]; then
  echo "Backup kept at:  $BACKUP_DIR"
fi
