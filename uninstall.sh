#!/usr/bin/env bash
set -euo pipefail

BIN_DIR="${HOME}/.local/bin"
SHARE_DIR="${HOME}/.local/share/multica-t3-bridge"
ZSHENV="${HOME}/.zshenv"

echo "[1/3] Removing bridge binaries and library..."
for name in multica-t3-bridge multica-t3-env-hook multica-t3-steer-hook; do
  if [[ -e "${BIN_DIR}/${name}" || -L "${BIN_DIR}/${name}" ]]; then
    rm -f "${BIN_DIR}/${name}"
    echo "      Removed ${BIN_DIR}/${name}"
  fi
done

if [[ -e "${BIN_DIR}/multica" || -L "${BIN_DIR}/multica" ]]; then
  if grep -q "multica-t3-bridge" "${BIN_DIR}/multica" 2>/dev/null; then
    rm -f "${BIN_DIR}/multica"
    echo "      Removed multica shim ${BIN_DIR}/multica"
  else
    echo "      Kept ${BIN_DIR}/multica (not a multica-t3-bridge shim)"
  fi
fi

if [[ -L "${SHARE_DIR}/lib/multica_t3_bridge" ]]; then
  rm -f "${SHARE_DIR}/lib/multica_t3_bridge"
elif [[ -d "${SHARE_DIR}/lib/multica_t3_bridge" ]]; then
  rm -rf "${SHARE_DIR}/lib/multica_t3_bridge"
fi
rmdir "${SHARE_DIR}/lib" 2>/dev/null || true

echo "[2/3] Removing shell hook..."
rm -f "${SHARE_DIR}/shell/env.zsh"
rmdir "${SHARE_DIR}/shell" 2>/dev/null || true

echo "[3/3] Cleaning managed block in ${ZSHENV}..."
if [[ -f "$ZSHENV" ]]; then
  python3 - "$ZSHENV" <<'PY'
import os, re, shutil, sys
from pathlib import Path

zshenv = Path(sys.argv[1])
MARKER_START = "# >>> multica-t3-bridge >>>"
MARKER_END = "# <<< multica-t3-bridge <<<"
original = zshenv.read_text(encoding="utf-8")
pattern = re.compile(
    re.escape(MARKER_START) + r".*?" + re.escape(MARKER_END) + r"\n?",
    re.DOTALL,
)
updated = pattern.sub("", original)
if updated != original:
    tmp = zshenv.with_name(f".zshenv.tmp.{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(updated)
    shutil.copymode(zshenv, tmp)
    os.replace(tmp, zshenv)
    print("      Removed managed block from ~/.zshenv.")
else:
    print("      No managed block found in ~/.zshenv.")
PY
fi

echo "Done. (Preserved optional user config and hooks under ~/.local/share/multica-t3-bridge/ if present.)"
