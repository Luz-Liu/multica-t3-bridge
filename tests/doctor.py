#!/usr/bin/env python3
"""Health check for a local multica-t3-bridge installation."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

HOME = Path.home()
BIN_DIR = HOME / ".local" / "bin"
SHARE_DIR = HOME / ".local" / "share" / "multica-t3-bridge"
LIB_PKG = SHARE_DIR / "lib" / "multica_t3_bridge"
HOOKS_DIR = SHARE_DIR / "hooks.d"
SHELL_HOOK = SHARE_DIR / "shell" / "env.zsh"
ZSHENV = HOME / ".zshenv"

failures = 0


def check(label: str, ok: bool, detail: str = "", *, warn_only: bool = False) -> None:
    global failures
    if ok:
        icon = "✅"
    elif warn_only:
        icon = "⚠️"
    else:
        icon = "❌"
        failures += 1
    suffix = f" — {detail}" if detail else ""
    print(f"{icon} {label}{suffix}")


def main() -> int:
    print("=== multica-t3-bridge doctor ===")

    check("lib/multica_t3_bridge", LIB_PKG.is_dir(), str(LIB_PKG))

    for name in ("multica-t3-bridge", "multica-t3-env-hook", "multica-t3-steer-hook"):
        p = BIN_DIR / name
        ok = p.is_file() and os.access(p, os.X_OK)
        detail = f"-> {os.readlink(p)}" if p.is_symlink() else str(p)
        check(f"bin/{name}", ok, detail)

    bridge = BIN_DIR / "multica-t3-bridge"
    if bridge.is_file():
        r = subprocess.run([str(bridge), "--version"], text=True, capture_output=True)
        check("bridge --version", r.returncode == 0 and bool(r.stdout.strip()), r.stdout.strip() or r.stderr.strip())

    shim = BIN_DIR / "multica"
    if shim.is_file() and os.access(shim, os.X_OK):
        r = subprocess.run([str(shim), "--version"], text=True, capture_output=True)
        check("multica shim passthrough", r.returncode == 0, (r.stdout or r.stderr).strip().splitlines()[0] if (r.stdout or r.stderr).strip() else f"rc={r.returncode}")
    else:
        check("multica shim", False, "not installed (optional)", warn_only=True)

    path_parts = os.environ.get("PATH", "").split(os.pathsep)
    bin_str = str(BIN_DIR)
    in_path = bin_str in path_parts
    check("PATH includes ~/.local/bin", in_path, f"index={path_parts.index(bin_str)}" if in_path else "add ~/.local/bin to PATH", warn_only=True)

    check("shell/env.zsh", SHELL_HOOK.is_file(), str(SHELL_HOOK))

    if ZSHENV.is_file():
        txt = ZSHENV.read_text(encoding="utf-8")
        has_managed = "multica-t3-bridge/shell/env.zsh" in txt
        check("~/.zshenv source line", has_managed, "managed 1-line block found" if has_managed else "missing source line")
    else:
        check("~/.zshenv", False, "file missing")

    if SHELL_HOOK.is_file():
        r = subprocess.run(
            ["zsh", "-f", "-u", "-c", f'source "{SHELL_HOOK}"; cd /tmp && echo OK'],
            text=True,
            capture_output=True,
        )
        check("env.zsh under `zsh -u` (nounset)", r.returncode == 0 and "OK" in r.stdout, r.stderr.strip() or "clean")

    t3_found = ""
    for candidate in (
        "/Applications/T3 Code (Beta).app/Contents/MacOS/T3 Code (Beta)",
        "/Applications/T3 Code.app/Contents/MacOS/T3 Code",
    ):
        if os.path.isfile(candidate):
            t3_found = candidate
            break
    if not t3_found and os.environ.get("T3_BRIDGE_NODE"):
        t3_found = os.environ["T3_BRIDGE_NODE"]
    check("T3 Code binary", bool(t3_found), t3_found or "not found in /Applications", warn_only=True)

    mc_cfg = HOME / ".multica" / "config.json"
    if mc_cfg.is_file():
        try:
            cfg = json.loads(mc_cfg.read_text(encoding="utf-8"))
            overrides = cfg.get("profile_command_overrides") if isinstance(cfg, dict) else {}
            bound = [k for k, v in (overrides or {}).items() if isinstance(v, str) and "multica-t3-bridge" in v]
            check(
                "~/.multica/config.json binding",
                bool(bound),
                f"{len(bound)} profile(s) bound to multica-t3-bridge"
                if bound
                else "no profile_command_overrides pointing to multica-t3-bridge yet",
                warn_only=True,
            )
        except (OSError, json.JSONDecodeError):
            check("~/.multica/config.json binding", False, "unreadable JSON", warn_only=True)

    if HOOKS_DIR.is_dir():
        active_hooks = sorted(
            p.name for p in HOOKS_DIR.iterdir() if not p.name.startswith(".") and p.is_file() and os.access(p, os.X_OK)
        )
        check("hooks.d pre-start plugins", True, ", ".join(active_hooks) if active_hooks else "none (optional)")

    t3_projects = HOME / ".t3" / "projects"
    if t3_projects.is_dir():
        for proj in sorted(t3_projects.glob("multica*")):
            if not proj.is_dir():
                continue
            hf = proj / ".agents" / "hooks.json"
            ok = False
            if hf.is_file():
                try:
                    data = json.loads(hf.read_text(encoding="utf-8"))
                    hooks_obj = data.get("hooks", {})
                    pre = hooks_obj.get("PreInvocation", [])
                    stop = hooks_obj.get("Stop", [])
                    has_pre = any(isinstance(x, dict) and "multica-t3-steer-hook" in str(x.get("command", "")) for x in pre)
                    has_stop = any(isinstance(x, dict) and "multica-t3-steer-hook" in str(x.get("command", "")) for x in stop)
                    ok = has_pre and has_stop
                except (OSError, json.JSONDecodeError):
                    ok = False
            check(f"steer+stop hooks ({proj.name})", ok, str(hf), warn_only=True)

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
