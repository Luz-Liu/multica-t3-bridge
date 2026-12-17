"""Task-scoped environment forwarding and thread-ID persistence."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Optional

from . import config

UUID_RE = re.compile(
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
)
ASSIGNED_ISSUE_RE = re.compile(
    r"Your assigned issue ID is:\s*([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
)
VALID_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

PRIVATE_MULTICA_ENV_KEYS = {
    "MULTICA_ANTIGRAVITY_HOOK_URL",
    "MULTICA_ANTIGRAVITY_HOOK_TOKEN",
}

EXCLUDED_ENV_KEYS = {
    "PATH", "PWD", "OLDPWD", "SHLVL", "_", "HOME", "USER", "LOGNAME", "SHELL",
    "TMPDIR", "TEMP", "TMP", "TERM", "TERM_PROGRAM", "TERM_PROGRAM_VERSION",
    "TERM_SESSION_ID", "COLORTERM", "LANG", "COMMAND_MODE", "DISPLAY",
    "SECURITYSESSIONID", "LaunchInstanceID", "MallocNanoZone",
    "ORIGINAL_XDG_CURRENT_DESKTOP", "INFOPATH", "MANPATH", "FPATH", "ZDOTDIR",
    "PS1", "PS2", "PROMPT", "RPROMPT", "HISTFILE", "HISTSIZE", "SAVEHIST",
    "VIRTUAL_ENV", "CONDA_DEFAULT_ENV", "CONDA_PREFIX", "EDITOR", "VISUAL",
    "PAGER", "CLICOLOR", "LSCOLORS", "LESS", "GHOSTTY_RESOURCES_DIR",
    "ITERM_SESSION_ID", "ITERM_PROFILE",
}

EXCLUDED_ENV_PREFIXES = (
    "LC_", "XPC_", "__CF", "ELECTRON_", "T3_", "T3CODE_", "NVM_", "PYENV_",
    "RBENV_", "HOMEBREW_", "SSH_", "APPLE_", "Apple_", "CHROME_", "VSCODE_",
    "CURSOR_", "ANTIGRAVITY_", "AGY_", "GEMINI_CLI_",
)


def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def write_private_json(target: Path, payload: str) -> None:
    tmp = target.parent / f"{target.name}.{os.getpid()}.tmp"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload.encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(str(tmp), str(target))


def should_forward_env_key(key: str) -> bool:
    if not VALID_ENV_KEY_RE.match(key):
        return False
    if key in PRIVATE_MULTICA_ENV_KEYS:
        return False
    if key.startswith("MULTICA_"):
        return True

    # Optional strict allowlist mode (`T3_BRIDGE_ENV_ALLOWLIST="FOO,BAR_*"`).
    allow_raw = os.environ.get("T3_BRIDGE_ENV_ALLOWLIST", "").strip()
    if allow_raw:
        for rule in allow_raw.split(","):
            rule = rule.strip()
            if not rule:
                continue
            if rule.endswith("*") and key.startswith(rule[:-1]):
                return True
            if key == rule:
                return True
        return False

    if key in EXCLUDED_ENV_KEYS:
        return False
    if key.startswith(EXCLUDED_ENV_PREFIXES):
        return False
    return True


def extract_issue_id(cwd: str, prompt: str) -> str:
    context_file = Path(cwd) / ".multica" / "daemon_task_context.json"
    try:
        if context_file.is_file():
            data = json.loads(context_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                raw = str(data.get("issue_id") or "").strip()
                if UUID_RE.fullmatch(raw):
                    return raw.lower()
    except (OSError, json.JSONDecodeError):
        pass

    env_issue = os.environ.get("MULTICA_ISSUE_ID", "").strip()
    if UUID_RE.fullmatch(env_issue):
        return env_issue.lower()

    m = ASSIGNED_ISSUE_RE.search(prompt or "")
    if m:
        return m.group(1).lower()
    return ""


def write_log_line(log_file: str, line: str) -> None:
    if not log_file:
        return
    try:
        with open(log_file, "a", encoding="utf-8") as fh:
            fh.write(f"I0000 00:00:00.000000 1 bridge.py:1] {line}\n")
            fh.flush()
    except OSError:
        pass


def record_thread_mapping(thread_id: str, log_file: str) -> None:
    """Persist UUID -> full T3 threadId mapping and log conversation=<uuid>."""
    if not thread_id:
        return
    m = UUID_RE.search(thread_id)
    if not m:
        return
    uuid_part = m.group(1)

    try:
        ensure_private_dir(config.STATE_ROOT)
        ensure_private_dir(config.THREAD_MAP_DIR)
        (config.THREAD_MAP_DIR / uuid_part).write_text(thread_id, encoding="utf-8")
    except OSError:
        pass

    write_log_line(log_file, f"conversation={uuid_part}")


def resolve_conversation_to_thread_id(conversation: str) -> str:
    conv = conversation.strip()
    if not conv:
        return ""
    if ":" in conv:
        return conv
    map_file = config.THREAD_MAP_DIR / conv
    try:
        if map_file.is_file():
            mapped = map_file.read_text(encoding="utf-8").strip()
            if mapped:
                return mapped
    except OSError:
        pass
    if UUID_RE.fullmatch(conv):
        return f"mcp:{conv}"
    return conv


def publish_task_env(
    cwd: str,
    *,
    thread_id: str = "",
    issue_id: str = "",
    task_tmp_dir: str = "",
    extra_env: Optional[dict[str, str]] = None,
    tracked_files: Optional[list[Path]] = None,
) -> list[Path]:
    """Expose daemon-injected MULTICA_* and per-agent env vars for this run."""
    forwarded_env = {
        k: v
        for k, v in os.environ.items()
        if v != "" and should_forward_env_key(k)
    }
    if task_tmp_dir:
        forwarded_env["TMPDIR"] = task_tmp_dir
    if extra_env:
        for k, v in extra_env.items():
            if VALID_ENV_KEY_RE.match(k) and v != "":
                forwarded_env[k] = v
    if not forwarded_env:
        return []

    real_cwd = os.path.realpath(cwd)
    ensure_private_dir(config.STATE_ROOT)
    ensure_private_dir(config.ENV_STATE_DIR)

    payload_obj: dict[str, object] = {
        "pid": os.getpid(),
        "workdir": real_cwd,
        "env": forwarded_env,
    }
    if thread_id:
        payload_obj["thread_id"] = thread_id
    if issue_id:
        payload_obj["issue_id"] = issue_id
    payload = json.dumps(payload_obj, ensure_ascii=False)

    targets: list[Path] = [
        config.ENV_STATE_DIR
        / f"{hashlib.sha256(real_cwd.encode('utf-8')).hexdigest()}.json"
    ]
    if thread_id:
        tid_hash = hashlib.sha256(thread_id.encode("utf-8")).hexdigest()
        targets.append(config.ENV_STATE_DIR / f"thread-{tid_hash}.json")
    if issue_id and UUID_RE.fullmatch(issue_id):
        targets.append(config.ENV_STATE_DIR / f"issue-{issue_id.lower()}.json")

    for target in targets:
        write_private_json(target, payload)
        if tracked_files is not None and target not in tracked_files:
            tracked_files.append(target)
    return targets


def cleanup_state_files(files: list[Path]) -> None:
    my_pid = os.getpid()
    for path in files:
        try:
            if not path.exists():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("pid") not in (None, my_pid):
                    continue
            except (OSError, json.JSONDecodeError):
                pass
            path.unlink(missing_ok=True)
        except OSError:
            pass
    files.clear()
