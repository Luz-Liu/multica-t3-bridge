"""Generic fail-open pre-start hook runner (`hooks.d` + config/env extensions).

Allows users to plug in custom context prefetchers, memory/task injectors, or
extra environment variables without modifying `multica-t3-bridge` core code.

Hook contract:
  - Executable files placed under `~/.local/share/multica-t3-bridge/hooks.d/`
    (or listed in `config.json` `pre_start_hooks` / `T3_BRIDGE_HOOKS`).
  - Executed in parallel before `t3 thread start/send`.
  - Receives task context as JSON on stdin:
      {
        "cwd": "...",
        "project_target": "...",
        "issue_id": "...",
        "task_tmp_dir": "...",
        "prompt": "...",
        "is_resume": false,
        "provider": "antigravity",
        "model": "gemini-4-neon",
        "conversation": ""
      }
  - Outputs either:
      1. Plain text -> prepended into the prompt header, OR
      2. JSON object -> `{"prompt_prepend": "...", "env": {"KEY": "VAL"}}`
  - Any non-zero exit, timeout, or invalid output is ignored (fail-open).
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import config

DEFAULT_HOOK_TIMEOUT_SECONDS = 12.0


@dataclass
class HookResult:
    prompt_blocks: list[str] = field(default_factory=list)
    prompt_replace: Optional[str] = None
    extra_env: dict[str, str] = field(default_factory=dict)


def discover_hooks() -> list[Path]:
    """Return deduplicated, ordered list of executable pre-start hook paths."""
    candidates: list[Path] = []

    if config.HOOKS_DIR.is_dir():
        for entry in sorted(config.HOOKS_DIR.iterdir(), key=lambda p: p.name):
            if entry.name.startswith("."):
                continue
            if entry.is_file() and os.access(entry, os.X_OK):
                candidates.append(entry)

    local_cfg = config.load_local_config()
    cfg_hooks = local_cfg.get("pre_start_hooks")
    if isinstance(cfg_hooks, list):
        for raw in cfg_hooks:
            if isinstance(raw, str) and raw.strip():
                p = Path(raw.strip()).expanduser()
                if p.is_file() and os.access(p, os.X_OK):
                    candidates.append(p)

    env_hooks = os.environ.get("T3_BRIDGE_HOOKS", "").strip()
    if env_hooks:
        for raw in env_hooks.split(os.pathsep):
            if not raw.strip():
                continue
            p = Path(raw.strip()).expanduser()
            if p.is_file() and os.access(p, os.X_OK):
                candidates.append(p)

    seen: set[str] = set()
    unique: list[Path] = []
    for p in candidates:
        key = os.path.realpath(str(p))
        if key not in seen:
            seen.add(key)
            unique.append(p)
    return unique


def _run_single_hook(
    hook_path: Path,
    payload_json: str,
    *,
    cwd: str,
    task_tmp_dir: str,
    timeout: float,
) -> tuple[str, Optional[str], dict[str, str]]:
    env = os.environ.copy()
    if task_tmp_dir:
        env["TMPDIR"] = task_tmp_dir
    try:
        proc = subprocess.run(
            [str(hook_path)],
            input=payload_json,
            cwd=cwd or None,
            env=env,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return "", None, {}

    if proc.returncode != 0:
        return "", None, {}

    raw = proc.stdout.strip()
    if not raw:
        return "", None, {}

    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                snippet = str(obj.get("prompt_prepend") or "").strip()
                replace_raw = obj.get("prompt_replace")
                prompt_replace = (
                    replace_raw.strip()
                    if isinstance(replace_raw, str) and replace_raw.strip()
                    else None
                )
                extra_env: dict[str, str] = {}
                raw_env = obj.get("env")
                if isinstance(raw_env, dict):
                    for k, v in raw_env.items():
                        ks = str(k).strip()
                        vs = "" if v is None else str(v)
                        if ks and vs != "":
                            extra_env[ks] = vs
                return snippet, prompt_replace, extra_env
        except json.JSONDecodeError:
            pass

    return raw, None, {}


def run_pre_start_hooks(context: dict) -> HookResult:
    """Execute all discovered hooks in parallel and merge their outputs in order."""
    hooks = discover_hooks()
    if not hooks:
        return HookResult()

    try:
        timeout = float(
            os.environ.get("T3_BRIDGE_HOOK_TIMEOUT", str(DEFAULT_HOOK_TIMEOUT_SECONDS))
        )
        if timeout <= 0:
            timeout = DEFAULT_HOOK_TIMEOUT_SECONDS
    except ValueError:
        timeout = DEFAULT_HOOK_TIMEOUT_SECONDS

    payload_json = json.dumps(context, ensure_ascii=False)
    cwd = str(context.get("cwd") or "")
    task_tmp_dir = str(context.get("task_tmp_dir") or "")

    result = HookResult()
    max_workers = min(len(hooks), 8)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [
            pool.submit(
                _run_single_hook,
                h,
                payload_json,
                cwd=cwd,
                task_tmp_dir=task_tmp_dir,
                timeout=timeout,
            )
            for h in hooks
        ]
        for fut in futures:
            try:
                snippet, prompt_replace, extra_env = fut.result()
            except Exception:
                continue
            if snippet:
                result.prompt_blocks.append(snippet)
            if prompt_replace is not None:
                result.prompt_replace = prompt_replace
            if extra_env:
                result.extra_env.update(extra_env)
    return result
