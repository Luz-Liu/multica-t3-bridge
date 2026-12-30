"""T3 Code CLI wrapper with retry, project bootstrap, and thread polling."""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from . import config

POLL_INTERVAL_SECONDS = 2.0
POLL_INTERVAL_MID_SECONDS = 3.0
POLL_INTERVAL_LONG_SECONDS = 5.0
POLL_PUSH_FALLBACK_SECONDS = 30.0
STOP_PUSH_SETTLE_SECONDS = 0.4
STOP_PUSH_FAST_RECHECK_SECONDS = 1.0
STOP_PUSH_FAST_RECHECKS = 5
POLL_ERROR_BACKOFF_CAP_SECONDS = 8.0
POLL_TRANSIENT_ERROR_BUDGET_SECONDS = 60.0
MAX_CONSECUTIVE_POLL_ERRORS = 5
START_RETRY_BUDGET_SECONDS = 45.0
START_RETRY_BACKOFF_CAP_SECONDS = 5.0


def adaptive_poll_interval(
    elapsed_seconds: float,
    *,
    push_confirmed: bool = False,
) -> float:
    """Return polling interval (`30s` heartbeat when Stop-hook push is live, else `2s -> 3s -> 5s`)."""
    override = os.environ.get("T3_BRIDGE_POLL_INTERVAL", "").strip()
    if override:
        try:
            val = float(override)
            if val > 0:
                return val
        except ValueError:
            pass
    if POLL_INTERVAL_SECONDS < 1.0:
        return POLL_INTERVAL_SECONDS
    if push_confirmed:
        return POLL_PUSH_FALLBACK_SECONDS
    if elapsed_seconds < 15.0:
        return POLL_INTERVAL_SECONDS
    if elapsed_seconds < 120.0:
        return POLL_INTERVAL_MID_SECONDS
    return POLL_INTERVAL_LONG_SECONDS

RUN_ORDINAL_RE = re.compile(r":ordinal:(\d+)$")

PRECONNECT_UNREACHABLE_MARKERS = (
    "could not reach the t3 code server",
    "runningserverunreachableerror",
    "econnrefused",
    "eaddrnotavail",
    "enotfound",
    "connect etimedout",
)

TRANSIENT_T3_ERROR_MARKERS = PRECONNECT_UNREACHABLE_MARKERS + (
    "fetch failed",
    "transport error",
    "econnreset",
    "epipe",
    "socket hang up",
    "etimedout",
    "service unavailable",
    "bad gateway",
)

_active_child: Optional[subprocess.Popen] = None


def terminate_active_child() -> None:
    if _active_child is not None and _active_child.poll() is None:
        try:
            _active_child.terminate()
        except OSError:
            pass


def resolve_t3_command() -> list[str]:
    node_override = os.environ.get("T3_BRIDGE_NODE")
    bin_override = os.environ.get("T3_BRIDGE_BIN")
    if node_override and bin_override:
        return [node_override, bin_override]

    candidates = [
        (
            "/Applications/T3 Code (Beta).app/Contents/MacOS/T3 Code (Beta)",
            "/Applications/T3 Code (Beta).app/Contents/Resources/app.asar",
            "/Applications/T3 Code (Beta).app/Contents/Resources/app.asar/apps/server/dist/bin.mjs",
        ),
        (
            "/Applications/T3 Code.app/Contents/MacOS/T3 Code",
            "/Applications/T3 Code.app/Contents/Resources/app.asar",
            "/Applications/T3 Code.app/Contents/Resources/app.asar/apps/server/dist/bin.mjs",
        ),
    ]
    for node_path, asar_path, bin_path in candidates:
        if os.path.isfile(node_path) and os.path.exists(asar_path):
            return [node_path, bin_path]
    raise RuntimeError(
        "T3 Code application not found in /Applications. "
        "Set T3_BRIDGE_NODE and T3_BRIDGE_BIN if installed elsewhere."
    )


def t3_env() -> dict[str, str]:
    env = os.environ.copy()
    env["ELECTRON_RUN_AS_NODE"] = "1"
    return env


def run_t3(
    args: list[str],
    *,
    input_text: Optional[str] = None,
    timeout: Optional[float] = None,
) -> tuple[int, str, str]:
    global _active_child
    cmd = resolve_t3_command() + args
    base_dir = os.environ.get("T3_BRIDGE_BASE_DIR", "").strip()
    if base_dir and "--base-dir" not in args:
        cmd.extend(["--base-dir", base_dir])

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=t3_env(),
    )
    _active_child = proc
    try:
        stdout, stderr = proc.communicate(input=input_text, timeout=timeout)
        return proc.returncode, stdout, stderr
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            stdout, stderr = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            stdout, stderr = proc.communicate()
        return 124, stdout, stderr
    finally:
        _active_child = None


def parse_go_duration(raw: str) -> Optional[float]:
    if not raw:
        return None
    total = 0.0
    matched = False
    for val, unit in re.findall(r"(\d+(?:\.\d+)?)(ns|us|µs|ms|s|m|h)", raw.strip()):
        matched = True
        n = float(val)
        if unit == "h":
            total += n * 3600.0
        elif unit == "m":
            total += n * 60.0
        elif unit == "s":
            total += n
        elif unit == "ms":
            total += n / 1000.0
        elif unit in ("us", "µs"):
            total += n / 1_000_000.0
        elif unit == "ns":
            total += n / 1_000_000_000.0
    if not matched or total <= 0:
        return None
    return total


def is_preconnect_t3_unreachable(out: str, err: str) -> bool:
    lower = f"{out}\n{err}".lower()
    return any(marker in lower for marker in PRECONNECT_UNREACHABLE_MARKERS)


def is_transient_t3_error(rc: int, out: str, err: str) -> bool:
    if rc == 124:
        return True
    lower = f"{out}\n{err}".lower()
    return any(marker in lower for marker in TRANSIENT_T3_ERROR_MARKERS)


def _sleep_until(delay: float, deadline: Optional[float]) -> bool:
    if delay <= 0:
        return deadline is None or time.monotonic() < deadline
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        delay = min(delay, remaining)
    time.sleep(delay)
    return deadline is None or time.monotonic() < deadline


def run_t3_with_retry(
    args: list[str],
    *,
    input_text: Optional[str] = None,
    timeout: Optional[float] = None,
    deadline: Optional[float] = None,
    budget_seconds: float = START_RETRY_BUDGET_SECONDS,
    retry_on_timeout: bool = False,
) -> tuple[int, str, str]:
    """Run `t3` with capped exponential backoff on transient server unreachability."""
    retry_deadline = time.monotonic() + budget_seconds
    if deadline is not None:
        retry_deadline = min(retry_deadline, deadline)

    attempt = 0
    while True:
        attempt += 1
        call_timeout = timeout
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return 124, "", "deadline exceeded"
            call_timeout = min(timeout, remaining) if timeout is not None else remaining

        rc, out, err = run_t3(args, input_text=input_text, timeout=call_timeout)
        if rc == 0:
            return rc, out, err

        retryable = (
            is_transient_t3_error(rc, out, err)
            if retry_on_timeout
            else (rc != 124 and is_preconnect_t3_unreachable(out, err))
        )
        if not retryable:
            return rc, out, err

        remaining_budget = retry_deadline - time.monotonic()
        if remaining_budget <= 0:
            return rc, out, err

        backoff = min(
            START_RETRY_BACKOFF_CAP_SECONDS,
            1.0 * (2 ** min(attempt - 1, 3)),
            remaining_budget,
        )
        if not _sleep_until(backoff, retry_deadline):
            return rc, out, err


def ensure_t3_project(
    project_target: str, *, deadline: Optional[float] = None
) -> None:
    rc, out, err = run_t3_with_retry(
        ["thread", "list", "--project", project_target, "--json"],
        timeout=15,
        deadline=deadline,
        retry_on_timeout=True,
    )
    if rc == 0:
        return

    if is_transient_t3_error(rc, out, err):
        detail = err.strip() or out.strip() or f"exit {rc}"
        raise RuntimeError(
            f"T3 Code server unreachable while checking project '{project_target}' (exit {rc}): {detail}"
        )

    if not config.is_path_like(project_target):
        raise RuntimeError(
            f"T3 project '{project_target}' was not found (exit {rc})."
        )

    Path(project_target).mkdir(parents=True, exist_ok=True)
    title = (
        os.environ.get("T3_BRIDGE_PROJECT_TITLE", "").strip()
        or config.DEFAULT_T3_PROJECT_TITLE
    )
    rc, out, err = run_t3_with_retry(
        ["project", "add", project_target, "--title", title],
        timeout=15,
        deadline=deadline,
        retry_on_timeout=False,
    )
    if rc == 0:
        return
    combined = f"{out}\n{err}"
    if "ProjectAlreadyExistsError" in combined or "already exists" in combined:
        return
    raise RuntimeError(f"t3 project add failed (exit {rc}): {combined.strip()}")


def extract_json_object(raw: str) -> Optional[dict]:
    text = raw.strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                continue
    return None


def _run_ordinal(run_id: str) -> Optional[int]:
    if not run_id:
        return None
    m = RUN_ORDINAL_RE.search(run_id)
    return int(m.group(1)) if m else None


def _extract_reply_for_run(messages: object, run_id: str) -> str:
    if not isinstance(messages, list):
        return ""
    parts: list[str] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        if msg.get("role") != "assistant":
            continue
        if run_id and msg.get("runId") != run_id:
            continue
        text = str(msg.get("text") or "").strip()
        if text:
            parts.append(text)
    return "\n\n".join(parts)


def _classify_followup_runs(
    messages: object, after_ord: int, up_to_ord: int
) -> tuple[str, Optional[int]]:
    """Inspect `messages` for user-initiated runs in `(after_ord, up_to_ord]`.

    Returns:
        ("user", first_user_ord) - an explicit user message initiated a run in range.
        ("followup", None)       - no user message exists in range and the window
                                   covers `after_ord` (background/system wakeup).
        ("unknown", None)        - cannot determine reliably (non-list, empty/unparseable
                                   runIds, or truncated past `after_ord`).
    """
    if not isinstance(messages, list):
        return "unknown", None
    min_ord: Optional[int] = None
    first_user_ord: Optional[int] = None
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        msg_ord = _run_ordinal(str(msg.get("runId") or ""))
        if msg_ord is None:
            continue
        if min_ord is None or msg_ord < min_ord:
            min_ord = msg_ord
        if msg.get("role") == "user" and after_ord < msg_ord <= up_to_ord:
            if first_user_ord is None or msg_ord < first_user_ord:
                first_user_ord = msg_ord
    if first_user_ord is not None:
        return "user", first_user_ord
    if min_ord is None or (len(messages) >= 50 and min_ord > after_ord):
        return "unknown", None
    return "followup", None


def _extract_reply_up_to_ordinal(
    messages: object,
    fallback_run_id: str,
    *,
    after_ord: int,
    before_ord: int,
) -> str:
    """Return assistant reply for the highest run in `(after_ord, before_ord)` if any, else `fallback_run_id`."""
    if isinstance(messages, list) and before_ord > after_ord + 1:
        best_ord: Optional[int] = None
        best_run_id = ""
        for msg in messages:
            if not isinstance(msg, dict) or msg.get("role") != "assistant":
                continue
            rid = str(msg.get("runId") or "")
            m_ord = _run_ordinal(rid)
            if m_ord is not None and after_ord < m_ord < before_ord:
                if best_ord is None or m_ord > best_ord:
                    best_ord = m_ord
                    best_run_id = rid
        if best_run_id:
            reply = _extract_reply_for_run(messages, best_run_id)
            if reply:
                return reply
    return _extract_reply_for_run(messages, fallback_run_id)


def _extract_json_array(raw: str) -> Optional[list]:
    text = raw.strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
        if isinstance(obj, list):
            return obj
    except json.JSONDecodeError:
        pass
    return None


def _has_pending_background_activity(
    thread_obj: dict,
    thread_id: str,
    project_target: str,
    deadline: Optional[float],
) -> bool:
    """Check whether T3 still has active background tasks/waits that will wake a follow-up run.

    `t3 thread show --json` does not currently include `pendingBackgroundTasks` or
    `blockedOnThreadWait`, whereas `t3 thread list --project <proj> --json` does.
    Query `thread list` only when `thread show` looks finished so normal polling stays fast.
    """
    if "pendingBackgroundTasks" in thread_obj or "blockedOnThreadWait" in thread_obj:
        return bool(
            thread_obj.get("pendingBackgroundTasks")
            or thread_obj.get("blockedOnThreadWait")
        )

    if not project_target or not thread_id:
        return False

    timeout = 10.0
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        timeout = min(timeout, remaining)

    rc, out, _err = run_t3(
        ["thread", "list", "--project", project_target, "--json"],
        timeout=timeout,
    )
    if rc != 0:
        return False

    threads = _extract_json_array(out)
    if threads is None:
        obj = extract_json_object(out)
        if isinstance(obj, dict) and isinstance(obj.get("threads"), list):
            threads = obj["threads"]
    if not threads:
        return False

    for entry in threads:
        if isinstance(entry, dict) and entry.get("threadId") == thread_id:
            return bool(
                entry.get("pendingBackgroundTasks")
                or entry.get("blockedOnThreadWait")
            )
    return False


def _wait_or_sleep(
    delay: float,
    deadline: Optional[float],
    stop_event: Optional[threading.Event],
) -> tuple[bool, bool]:
    """Wait up to `delay` seconds, returning `(within_deadline, woke_by_stop_event)`."""
    if stop_event is not None and stop_event.is_set():
        return (deadline is None or time.monotonic() < deadline), True
    if delay <= 0:
        return (deadline is None or time.monotonic() < deadline), False
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, False
        delay = min(delay, remaining)
    if stop_event is not None:
        woke = stop_event.wait(timeout=delay)
        return (deadline is None or time.monotonic() < deadline), woke
    time.sleep(delay)
    return (deadline is None or time.monotonic() < deadline), False


def poll_thread_until_done(
    thread_id: str,
    run_id: str,
    *,
    project_target: str = "",
    deadline: Optional[float],
    stop_event: Optional[threading.Event] = None,
    is_push_confirmed: Optional[Callable[[], bool]] = None,
    consume_bg_stops: Optional[Callable[[], int]] = None,
) -> tuple[str, str, str]:
    """Wait until `run_id` (and any background-task wakeups) finish.

    When Antigravity's `Stop` hook push is live (`stop_event` + `is_push_confirmed`),
    sleeps at 0% CPU on `stop_event` with a 30s fallback heartbeat and wakes within
    milliseconds when the agent finishes.
    """
    current_run_id = run_id
    target_ord = _run_ordinal(current_run_id)
    awaiting_bg_wakeup = False
    bg_grace_checks = 0
    fast_rechecks_left = 0
    consecutive_errors = 0
    transient_errors = 0
    transient_error_since: Optional[float] = None
    poll_started = time.monotonic()

    def _compute_next_sleep() -> float:
        nonlocal fast_rechecks_left
        if fast_rechecks_left > 0:
            fast_rechecks_left -= 1
            return min(STOP_PUSH_FAST_RECHECK_SECONDS, POLL_INTERVAL_SECONDS) if POLL_INTERVAL_SECONDS < 1.0 else STOP_PUSH_FAST_RECHECK_SECONDS
        confirmed = bool(is_push_confirmed and is_push_confirmed())
        return adaptive_poll_interval(
            time.monotonic() - poll_started,
            push_confirmed=confirmed,
        )

    next_sleep = _compute_next_sleep()

    while True:
        within_deadline, woke_by_push = _wait_or_sleep(next_sleep, deadline, stop_event)
        if not within_deadline:
            return "timeout", "", "deadline exceeded"

        if woke_by_push and stop_event is not None:
            stop_event.clear()
            fast_rechecks_left = STOP_PUSH_FAST_RECHECKS
            settle = STOP_PUSH_SETTLE_SECONDS if POLL_INTERVAL_SECONDS >= 1.0 else 0.0
            if settle > 0 and not _sleep_until(settle, deadline):
                return "timeout", "", "deadline exceeded"

        remaining = None
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "timeout", "", "deadline exceeded"

        poll_timeout = min(20.0, remaining) if remaining is not None else 20.0
        rc, out, err = run_t3(
            ["thread", "show", thread_id, "--messages", "50", "--json"],
            timeout=poll_timeout,
        )
        if rc == 124 and deadline is not None and time.monotonic() >= deadline:
            return "timeout", "", "deadline exceeded"
        if rc != 0:
            detail = err.strip() or out.strip() or f"t3 thread show exited {rc}"
            if is_transient_t3_error(rc, out, err):
                now = time.monotonic()
                if transient_error_since is None:
                    transient_error_since = now
                transient_errors += 1
                if now - transient_error_since >= POLL_TRANSIENT_ERROR_BUDGET_SECONDS:
                    return "failed", "", detail
                next_sleep = min(
                    POLL_ERROR_BACKOFF_CAP_SECONDS,
                    POLL_INTERVAL_SECONDS * (2 ** min(transient_errors - 1, 3)),
                )
                continue

            consecutive_errors += 1
            next_sleep = _compute_next_sleep()
            if consecutive_errors >= MAX_CONSECUTIVE_POLL_ERRORS:
                return "failed", "", detail
            continue

        show = extract_json_object(out)
        if not isinstance(show, dict):
            consecutive_errors += 1
            next_sleep = _compute_next_sleep()
            if consecutive_errors >= MAX_CONSECUTIVE_POLL_ERRORS:
                return "failed", "", "invalid JSON from t3 thread show"
            continue

        consecutive_errors = 0
        transient_errors = 0
        transient_error_since = None
        next_sleep = _compute_next_sleep()
        thread = show.get("thread")
        if not isinstance(thread, dict):
            continue

        status = str(thread.get("status") or "")
        latest_run_id = str(thread.get("latestRunId") or "")
        active_run_id = thread.get("activeRunId")
        pending_req = int(thread.get("pendingRequestCount") or 0)
        latest_ord = _run_ordinal(latest_run_id)

        was_awaiting = awaiting_bg_wakeup
        bg_stops = consume_bg_stops() if consume_bg_stops is not None else 0
        if bg_stops > 0:
            awaiting_bg_wakeup = True
            bg_grace_checks = 0

        if current_run_id and latest_run_id != current_run_id:
            if target_ord is not None and latest_ord is not None and latest_ord > target_ord:
                kind, first_user_ord = _classify_followup_runs(
                    show.get("messages"), target_ord, latest_ord
                )
                if kind == "followup" or (awaiting_bg_wakeup and kind == "unknown"):
                    # Background task completed and woke a follow-up run (possibly faster
                    # than our poll interval); track it to completion. Preserve
                    # awaiting_bg_wakeup if the newly adopted run also emitted a bg stop.
                    still_awaiting_bg = (was_awaiting and bg_stops > 0) or (
                        bg_stops > (latest_ord - target_ord)
                    )
                    current_run_id = latest_run_id
                    target_ord = latest_ord
                    awaiting_bg_wakeup = still_awaiting_bg
                    bg_grace_checks = 0
                else:
                    if kind == "user" and first_user_ord is not None:
                        reply = _extract_reply_up_to_ordinal(
                            show.get("messages"),
                            current_run_id,
                            after_ord=target_ord,
                            before_ord=first_user_ord,
                        )
                    else:
                        reply = _extract_reply_for_run(show.get("messages"), current_run_id)
                    return "completed", reply, ""
            else:
                continue

        if active_run_id == current_run_id and current_run_id:
            if status == "waiting" and pending_req > 0:
                return "waiting", _extract_reply_for_run(show.get("messages"), current_run_id), ""
            continue

        if status in ("preparing", "queued", "starting", "running"):
            continue

        if status == "waiting":
            if pending_req > 0:
                return "waiting", _extract_reply_for_run(show.get("messages"), current_run_id), ""
            if _has_pending_background_activity(thread, thread_id, project_target, deadline):
                awaiting_bg_wakeup = True
                bg_grace_checks = 0
                continue
            return "waiting", _extract_reply_for_run(show.get("messages"), current_run_id), ""

        if status in ("completed", "idle"):
            if _has_pending_background_activity(thread, thread_id, project_target, deadline):
                awaiting_bg_wakeup = True
                bg_grace_checks = 0
                continue
            if awaiting_bg_wakeup and bg_grace_checks < 2:
                # Brief grace window in case T3 cleared pendingBackgroundTasks moments
                # before spawning the `Background activity updated` follow-up run.
                bg_grace_checks += 1
                next_sleep = (
                    STOP_PUSH_FAST_RECHECK_SECONDS
                    if POLL_INTERVAL_SECONDS >= 1.0
                    else POLL_INTERVAL_SECONDS
                )
                continue
            reply = _extract_reply_for_run(show.get("messages"), current_run_id)
            return "completed", reply, ""

        reply = _extract_reply_for_run(show.get("messages"), current_run_id)
        detail = str(thread.get("error") or status or "unknown")
        return "failed", reply, f"T3 thread ended with status={status}: {detail}"
