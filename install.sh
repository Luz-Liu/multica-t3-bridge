#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${HOME}/.local/bin"
SHARE_DIR="${HOME}/.local/share/multica-t3-bridge"
LIB_DIR="${SHARE_DIR}/lib"
HOOKS_DIR="${SHARE_DIR}/hooks.d"
SHELL_TARGET="${SHARE_DIR}/shell/env.zsh"
ZSHENV="${HOME}/.zshenv"

MODE="link"          # link | copy
INSTALL_SHIM=1
SKIP_ZSHENV=0
SKIP_DOCTOR=0
PROJECT_DIRS=()

usage() {
  cat <<'EOF'
Usage: ./install.sh [options]

Options:
  --link                 Symlink scripts and library from this repo (default)
  --copy                 Copy standalone files into ~/.local/bin and ~/.local/share
  --no-multica-shim      Do not install the transparent ~/.local/bin/multica shim
  --skip-zshenv          Do not update ~/.zshenv
  --skip-doctor          Skip post-install doctor check
  --project-dir <path>   Register PreInvocation steer hook in <path>/.agents/hooks.json (repeatable)
  -h, --help             Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --link) MODE="link"; shift ;;
    --copy) MODE="copy"; shift ;;
    --no-multica-shim) INSTALL_SHIM=0; shift ;;
    --skip-zshenv) SKIP_ZSHENV=1; shift ;;
    --skip-doctor) SKIP_DOCTOR=1; shift ;;
    --project-dir)
      [[ $# -ge 2 ]] || { echo "error: --project-dir requires a value" >&2; exit 2; }
      PROJECT_DIRS+=("$2"); shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "error: unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

mkdir -p "$BIN_DIR" "${SHARE_DIR}/shell" "$LIB_DIR" "$HOOKS_DIR"

install_file() {
  local src="$1"
  local dst="$2"
  local mode="${3:-755}"
  mkdir -p "$(dirname "$dst")"
  local tmp="${dst}.tmp.$$"
  if [[ "$MODE" == "link" ]]; then
    ln -s "$src" "$tmp"
    mv -f "$tmp" "$dst"
  else
    cp "$src" "$tmp"
    chmod "$mode" "$tmp"
    mv -f "$tmp" "$dst"
  fi
}

install_pkg() {
  local src="$1"
  local dst="$2"
  mkdir -p "$(dirname "$dst")"
  if [[ "$MODE" == "link" ]]; then
    if [[ -d "$dst" && ! -L "$dst" ]]; then
      rm -rf "$dst"
    fi
    local tmp="${dst}.tmp.$$"
    ln -s "$src" "$tmp"
    mv -f "$tmp" "$dst"
  else
    local tmp="${dst}.tmp.$$"
    rm -rf "$tmp"
    cp -R "$src" "$tmp"
    rm -rf "$tmp/__pycache__"
    rm -rf "$dst"
    mv -f "$tmp" "$dst"
  fi
}

echo "[1/5] Installing Python library into ${LIB_DIR} (mode: ${MODE})..."
install_pkg "${REPO_DIR}/src/multica_t3_bridge" "${LIB_DIR}/multica_t3_bridge"

echo "[2/5] Installing binaries into ${BIN_DIR} (mode: ${MODE})..."
for name in multica-t3-bridge multica-t3-env-hook multica-t3-steer-hook; do
  chmod +x "${REPO_DIR}/bin/${name}"
  install_file "${REPO_DIR}/bin/${name}" "${BIN_DIR}/${name}" 755
done

if [[ "$INSTALL_SHIM" -eq 1 ]]; then
  REAL_FOUND="$(python3 - "${REPO_DIR}/bin/multica" "${BIN_DIR}/multica" <<'PY'
import os, sys
skip = {os.path.realpath(p) for p in sys.argv[1:] if os.path.exists(p)}
dirs = [d for d in os.environ.get("PATH", "").split(os.pathsep) if d]
for fb in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"):
    if fb not in dirs:
        dirs.append(fb)
for d in dirs:
    c = os.path.join(d, "multica")
    if os.path.isfile(c) and os.access(c, os.X_OK) and os.path.realpath(c) not in skip:
        print(c)
        break
PY
)"
  if [[ -n "$REAL_FOUND" ]]; then
    chmod +x "${REPO_DIR}/bin/multica"
    install_file "${REPO_DIR}/bin/multica" "${BIN_DIR}/multica" 755
    echo "      Installed multica shim (wraps real CLI: ${REAL_FOUND})"
  else
    echo "      Skipped multica shim (real \`multica\` binary not found in PATH; install multica CLI first or set MULTICA_REAL_BIN)"
  fi
fi

echo "[3/5] Installing shell hook into ${SHELL_TARGET}..."
install_file "${REPO_DIR}/shell/env.zsh" "${SHELL_TARGET}" 644

if [[ "$SKIP_ZSHENV" -eq 0 ]]; then
  echo "[4/5] Updating ${ZSHENV} (1-line source block)..."
  python3 - "$ZSHENV" <<'PY'
import datetime, os, re, shutil, sys
from pathlib import Path

zshenv = Path(sys.argv[1])
MARKER_START = "# >>> multica-t3-bridge >>>"
MARKER_END = "# <<< multica-t3-bridge <<<"
BLOCK = (
    f"{MARKER_START}\n"
    '[[ -r "$HOME/.local/share/multica-t3-bridge/shell/env.zsh" ]] && '
    'source "$HOME/.local/share/multica-t3-bridge/shell/env.zsh"\n'
    f"{MARKER_END}\n"
)

original = zshenv.read_text(encoding="utf-8") if zshenv.is_file() else ""
updated = original

managed_re = re.compile(
    re.escape(MARKER_START) + r".*?" + re.escape(MARKER_END) + r"\n?",
    re.DOTALL,
)
if managed_re.search(updated):
    updated = managed_re.sub(BLOCK, updated, count=1)
else:
    legacy_re = re.compile(
        r"_multica_t3_load_env\(\)\s*\{.*?"
        r"chpwd_functions\+=\(_multica_t3_load_env\)\s*\nfi\n?",
        re.DOTALL,
    )
    if legacy_re.search(updated):
        updated = legacy_re.sub(BLOCK, updated, count=1)
    else:
        if updated and not updated.endswith("\n"):
            updated += "\n"
        updated += BLOCK

if updated != original:
    if zshenv.is_file():
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        backup = zshenv.with_name(f".zshenv.bak.{ts}")
        shutil.copy2(zshenv, backup)
        print(f"      Backed up existing ~/.zshenv to {backup}")
    tmp = zshenv.with_name(f".zshenv.tmp.{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(updated)
    if zshenv.is_file():
        shutil.copymode(zshenv, tmp)
    os.replace(tmp, zshenv)
    print("      Updated ~/.zshenv with 1-line managed source block.")
else:
    print("      ~/.zshenv already up to date.")
PY
else
  echo "[4/5] Skipped ~/.zshenv update (--skip-zshenv)."
fi

echo "[5/5] Checking T3 project steer hooks (.agents/hooks.json)..."
if [[ ${#PROJECT_DIRS[@]} -eq 0 ]]; then
  for d in "${HOME}/.t3/projects"/multica*; do
    [[ -d "$d" ]] && PROJECT_DIRS+=("$d")
  done
fi

if [[ ${#PROJECT_DIRS[@]} -gt 0 ]]; then
  python3 - "${BIN_DIR}/multica-t3-steer-hook" "${PROJECT_DIRS[@]}" <<'PY'
import json, sys
from pathlib import Path

hook_cmd = sys.argv[1]
entry = {"type": "command", "command": hook_cmd, "timeout": 10}

for raw in sys.argv[2:]:
    proj = Path(raw).expanduser()
    hooks_path = proj / ".agents" / "hooks.json"
    data = {}
    if hooks_path.is_file():
        try:
            loaded = json.loads(hooks_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, json.JSONDecodeError):
            data = {}
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        hooks = data["hooks"] = {}
    changed = False
    for event_name in ("PreInvocation", "Stop"):
        handlers = hooks.setdefault(event_name, [])
        if not isinstance(handlers, list):
            handlers = hooks[event_name] = []
        if not any(isinstance(x, dict) and x.get("command") == hook_cmd for x in handlers):
            handlers.append(dict(entry))
            changed = True
    if changed or not hooks_path.is_file():
        hooks_path.parent.mkdir(parents=True, exist_ok=True)
        hooks_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"      Registered PreInvocation + Stop hooks in {hooks_path}")
    else:
        print(f"      PreInvocation + Stop hooks already registered in {hooks_path}")
PY
else
  echo "      No existing ~/.t3/projects/multica* directories yet (bridge will auto-register on first run)."
fi

if [[ "$SKIP_DOCTOR" -eq 0 ]]; then
  echo ""
  python3 "${REPO_DIR}/tests/doctor.py"
fi
