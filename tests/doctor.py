#!/usr/bin/env python3
"""Health check (`doctor`) for a local `multica-t3-bridge` installation."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path


def check(ok: bool, label: str, detail: str = "") -> bool:
    icon = "✅" if ok else "❌"
    suffix = f" — {detail}" if detail else ""
    print(f"{icon} {label}{suffix}")
    return ok


def warn(label: str, detail: str = "") -> None:
    suffix = f" — {detail}" if detail else ""
    print(f"⚠️  {label}{suffix}")


def main() -> int:
    home = Path.home()
    bin_dir = home / ".local" / "bin"
    env_zsh = home / ".local" / "share" / "multica-t3-bridge" / "shell" / "env.zsh"
    zshenv = home / ".zshenv"

    all_ok = True
    print("=== multica-t3-bridge doctor ===")

    # 1. Core executables
    for name in ("multica-t3-bridge", "multica-t3-env-hook", "multica-t3-steer-hook"):
        p = bin_dir / name
        exists = p.is_file() and os.access(p, os.X_OK)
        target = f"-> {p.resolve()}" if p.is_symlink() else str(p)
        all_ok &= check(exists, f"bin/{name}", target if exists else "missing or not executable")

    # 2. Bridge --version
    bridge = bin_dir / "multica-t3-bridge"
    if bridge.is_file() and os.access(bridge, os.X_OK):
        r = subprocess.run([str(bridge), "--version"], text=True, capture_output=True)
        all_ok &= check(r.returncode == 0, "bridge --version", r.stdout.strip() or r.stderr.strip())

    # 3. Real multica + shim check
    shim = bin_dir / "multica"
    if shim.is_file():
        r = subprocess.run([str(shim), "--version"], text=True, capture_output=True)
        all_ok &= check(
            r.returncode == 0,
            "multica shim passthrough",
            (r.stdout.strip() or r.stderr.strip()).splitlines()[0] if (r.stdout or r.stderr) else "ok",
        )
    else:
        warn("multica shim", "not installed (optional; env.zsh still restores MULTICA_* in zsh)")

    # 4. PATH order
    path_entries = [os.path.realpath(d) for d in os.environ.get("PATH", "").split(os.pathsep) if d]
    bin_real = os.path.realpath(str(bin_dir))
    if bin_real in path_entries:
        check(True, "PATH includes ~/.local/bin", f"index={path_entries.index(bin_real)}")
    else:
        warn("PATH missing ~/.local/bin", "add `export PATH=\"$HOME/.local/bin:$PATH\"` to your shell rc")

    # 5. shell/env.zsh + ~/.zshenv + zsh -u safety
    all_ok &= check(env_zsh.is_file(), "shell/env.zsh", str(env_zsh))
    if zshenv.is_file() and "multica-t3-bridge/shell/env.zsh" in zshenv.read_text(encoding="utf-8"):
        check(True, "~/.zshenv source line", "managed 1-line block found")
    else:
        warn("~/.zshenv", "does not source ~/.local/share/multica-t3-bridge/shell/env.zsh")

    if shutil.which("zsh") and env_zsh.is_file():
        r = subprocess.run(
            ["zsh", "-f", "-u", "-c", f'source "{env_zsh}" && cd /tmp && echo ok'],
            text=True,
            capture_output=True,
        )
        all_ok &= check(r.returncode == 0 and "ok" in r.stdout, "env.zsh under `zsh -u` (nounset)", r.stderr.strip() or "clean")

    # 6. T3 Code detection
    t3_candidates = [
        Path("/Applications/T3 Code (Beta).app/Contents/MacOS/T3 Code (Beta)"),
        Path("/Applications/T3 Code.app/Contents/MacOS/T3 Code"),
    ]
    override_node = os.environ.get("T3_BRIDGE_NODE", "")
    override_bin = os.environ.get("T3_BRIDGE_BIN", "")
    found_t3 = (override_node and override_bin and Path(override_node).is_file()) or any(c.is_file() for c in t3_candidates)
    if found_t3:
        which_t3 = override_node or str(next(c for c in t3_candidates if c.is_file()))
        check(True, "T3 Code binary", which_t3)
    else:
        warn("T3 Code binary", "not found in /Applications (set T3_BRIDGE_NODE & T3_BRIDGE_BIN if installed elsewhere)")

    # 7. Steer hooks in ~/.t3/projects/multica*
    proj_dirs = sorted(home.glob(".t3/projects/multica*"))
    if proj_dirs:
        expected_cmd = str(bin_dir / "multica-t3-steer-hook")
        for pd in proj_dirs:
            if not pd.is_dir():
                continue
            hp = pd / ".agents" / "hooks.json"
            ok = False
            if hp.is_file():
                try:
                    data = json.loads(hp.read_text(encoding="utf-8"))
                    pre = data.get("hooks", {}).get("PreInvocation", [])
                    ok = any(isinstance(x, dict) and x.get("command") == expected_cmd for x in pre)
                except (OSError, json.JSONDecodeError):
                    ok = False
            all_ok &= check(ok, f"steer hook ({pd.name})", str(hp))
    else:
        warn("T3 multica project hooks", "no ~/.t3/projects/multica* dirs yet (auto-created on first run)")

    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
