"""CLI entrypoint implementing the Multica `antigravity` runtime protocol."""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import shutil
import signal
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

from . import BRIDGE_VERSION, config, env_bridge, hooks, steer, t3_client

ISSUE_KEY_RE = re.compile(r"^([A-Za-z]+-\d+)(?:-[0-9a-fA-F]{6,})?$")
NEW_COMMENT_BLOCK_RE = re.compile(
    r"\[NEW COMMENT\][^\n]*\n+(.*?)(?=\n+The issue is unchanged since your last run|\n+You're resuming the prior session|\n+Post your reply as a comment|\Z)",
    re.DOTALL,
)
COMMENT_ADD_CMD_RE = re.compile(
    r"^\s*(multica issue comment add [^\n]+)$", re.MULTILINE
)
ON_BEHALF_OF_RE = re.compile(
    r"## On Behalf Of\s*\n+([^\n]+)", re.MULTILINE
)


def compact_resume_enabled() -> bool:
    raw = os.environ.get("T3_BRIDGE_COMPACT_RESUME", "1").strip().lower()
    return raw not in ("0", "false", "off", "no")


def compact_resumed_prompt(prompt: str) -> str:
    """Trim repeated stateless-CLI boilerplate from Multica resumed prompts.

    Only activates when Multica explicitly indicates an unchanged-issue resume with
    empty issue-wide delta. Preserves the full `[NEW COMMENT]` body, the exact
    `multica issue comment add ... --parent <id>` command, and requester identity.
    """
    if not prompt or not compact_resume_enabled():
        return prompt
    if "The issue is unchanged since your last run" not in prompt:
        return prompt
    if "this turn's issue-wide delta is empty" not in prompt:
        return prompt

    m_comment = NEW_COMMENT_BLOCK_RE.search(prompt)
    if not m_comment:
        return prompt
    comment_body = m_comment.group(1).strip()
    if not comment_body:
        return prompt

    parts = ["[NEW COMMENT]", comment_body]
    m_cmd = COMMENT_ADD_CMD_RE.search(prompt)
    if m_cmd:
        parts.append(f"[Reply Command]: `{m_cmd.group(1).strip()}`")
    m_behalf = ON_BEHALF_OF_RE.search(prompt)
    if m_behalf:
        parts.append(f"[On Behalf Of]: {m_behalf.group(1).strip()}")
    return "\n\n".join(parts)

_active_state_files: list[Path] = []
_active_temp_dirs: list[Path] = []
_active_proxy: Optional[steer.SteerProxyServer] = None
_active_thread_id: str = ""
_emit_lock = threading.Lock()
_step_counter = 0
_stream_finished = False


def emit(event: dict) -> None:
    line = json.dumps(event, ensure_ascii=False) + "\n"
    sys.stdout.write(line)
    sys.stdout.flush()


def next_step_index_locked() -> int:
    global _step_counter
    idx = _step_counter
    _step_counter += 1
    return idx


def _emit_steer_user_input(thread_id: str) -> None:
    with _emit_lock:
        if _stream_finished:
            return
        step_idx = next_step_index_locked()
        emit(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": thread_id,
                    "step_index": step_idx,
                    "state": "DONE",
                    "step_type": "user_input",
                },
            }
        )


def _cleanup_all() -> None:
    global _active_proxy
    if _active_proxy is not None:
        try:
            _active_proxy.close()
        except Exception:
            pass
        _active_proxy = None
    env_bridge.cleanup_state_files(_active_state_files)
    for path in list(_active_temp_dirs):
        try:
            shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass
    _active_temp_dirs.clear()


def _handle_signal(signum: int, _frame: object) -> None:
    t3_client.terminate_active_child()
    if _active_thread_id:
        print(
            f"[multica-t3-bridge] received signal {signum}; stopped waiting for T3 thread "
            f"{_active_thread_id} (check T3 Code if the turn is still running).",
            file=sys.stderr,
        )
    _cleanup_all()
    sys.exit(128 + signum)


def derive_thread_title(task_workdir: str, issue_id: str) -> str:
    p = Path(task_workdir)
    raw_name = p.parent.name if p.name == "workdir" and p.parent.name else p.name
    if raw_name:
        m = ISSUE_KEY_RE.match(raw_name)
        label = m.group(1).upper() if m else raw_name
    elif issue_id:
        label = f"Multica-{issue_id[:8]}"
    else:
        label = "Multica task"

    agent_name = os.environ.get("MULTICA_AGENT_NAME", "").strip()
    if agent_name:
        return f"{label} · {agent_name}"
    return label


def build_effective_prompt(
    prompt: str,
    *,
    task_workdir: str,
    project_target: str,
    is_resume: bool,
    task_tmp_dir: str = "",
    hook_blocks: Optional[list[str]] = None,
) -> str:
    same_dir = config.is_path_like(project_target) and (
        os.path.realpath(task_workdir) == os.path.realpath(project_target)
    )
    if same_dir or not task_workdir:
        return prompt

    extra_blocks = [b for b in (hook_blocks or []) if b.strip()]
    joined_hooks = "\n\n".join(extra_blocks)

    if is_resume:
        tmp_line = (
            f"\n[Multica Task Temp Dir]: `{task_tmp_dir}` (`$TMPDIR`)"
            if task_tmp_dir
            else ""
        )
        hook_part = f"\n\n{joined_hooks}" if joined_hooks else ""
        return f"[Multica Task Workdir]: `{task_workdir}`{tmp_line}{hook_part}\n\n{prompt}"

    lines = [
        "[Multica Task Workspace]",
        f"- Task workdir: `{task_workdir}`",
    ]
    if task_tmp_dir:
        lines.append(
            f"- Isolated temp dir for this run: `{task_tmp_dir}` (exported as `$TMPDIR`)."
        )
    agents_md = Path(task_workdir) / "AGENTS.md"
    if agents_md.is_file():
        lines.append(
            f"- First read `{agents_md}` and follow it as your Multica runtime and agent instructions."
        )
    skills_dir = Path(task_workdir) / ".agents" / "skills"
    if skills_dir.is_dir():
        lines.append(
            f"- Task-scoped skills are in `{skills_dir}` (read relevant `SKILL.md` files from there)."
        )
    lines.append(
        f"- Always `cd \"{task_workdir}\"` before running `multica` CLI, skill scripts, or writing relative files, and put any scratch files under `$TMPDIR` or `{task_workdir}` so concurrent Multica tasks stay isolated."
    )
    header = "\n".join(lines)
    if joined_hooks:
        header = f"{header}\n\n{joined_hooks}"
    return f"{header}\n\n---\n\n{prompt}"


def parse_cli_args(argv: list[str]) -> dict:
    parsed: dict = {
        "prompt": None,
        "model": "",
        "effort": "",
        "conversation": "",
        "output_format": "text",
        "print_timeout": "",
        "log_file": "",
        "add_dirs": [],
    }
    i = 0
    while i < len(argv):
        arg = argv[i]

        def take_value() -> str:
            nonlocal i
            if "=" in arg:
                return arg.split("=", 1)[1]
            if i + 1 < len(argv):
                i += 1
                return argv[i]
            return ""

        key = arg.split("=", 1)[0]
        if key in ("-p", "--print", "--prompt"):
            parsed["prompt"] = take_value()
        elif key == "--model":
            parsed["model"] = take_value()
        elif key == "--effort":
            parsed["effort"] = take_value()
        elif key == "--conversation":
            parsed["conversation"] = take_value()
        elif key == "--output-format":
            parsed["output_format"] = take_value()
        elif key == "--print-timeout":
            parsed["print_timeout"] = take_value()
        elif key == "--log-file":
            parsed["log_file"] = take_value()
        elif key == "--add-dir":
            val = take_value()
            if val:
                parsed["add_dirs"].append(val)
        elif key in (
            "--mode",
            "--agent",
            "--project",
            "--settings",
            "--json-schema",
            "--input-format",
            "--gemini-dir",
            "--app-data-dir",
        ):
            take_value()
        elif key in (
            "--dangerously-skip-permissions",
            "--sandbox",
            "--disable-slash-commands",
            "--continue",
            "-c",
            "--new-project",
        ):
            pass
        i += 1
    return parsed


def _format_model_display(provider: str, model: str) -> str:
    if not model:
        return "t3-project-default"
    return f"{provider}/{model}" if provider != "antigravity" else model


def _configure_resumed_thread_model(
    conversation: str,
    provider: str,
    model: str,
    options: dict[str, str],
    *,
    timeout: float,
    deadline: Optional[float],
    log_file: str = "",
) -> bool:
    cfg_cmd = [
        "thread",
        "configure",
        conversation,
        "--provider",
        provider,
        "--model",
        model,
        "--json",
    ]
    for opt_k, opt_v in options.items():
        cfg_cmd.extend(["--option", f"{opt_k}={opt_v}"])
    rc, out, err = t3_client.run_t3_with_retry(
        cfg_cmd,
        timeout=timeout,
        deadline=deadline,
        retry_on_timeout=False,
    )
    if rc != 0:
        detail = err.strip() or out.strip() or f"exit={rc}"
        warn = (
            f"multica-t3-bridge: warning: thread configure failed for {conversation} "
            f"({provider}/{model}): {detail}; keeping existing thread model"
        )
        print(warn, file=sys.stderr)
        env_bridge.write_log_line(log_file, warn)
        return False
    return True


def main(argv: list[str]) -> int:
    global _active_proxy, _active_thread_id, _stream_finished

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    if len(argv) >= 1 and argv[0] in ("--version", "-v", "version"):
        print(BRIDGE_VERSION)
        return 0

    if len(argv) >= 1 and argv[0] == "models":
        provider = (os.environ.get("T3_BRIDGE_PROVIDER") or "antigravity").strip()
        for model_id, label in config.discover_models(provider):
            print(f"{model_id}\t{label}")
        return 0

    if len(argv) >= 1 and argv[0] in ("--help", "-h", "help"):
        print(
            "multica-t3-bridge: forwards Multica agent runs to local T3 Code.\n"
            "Subcommands: --version, models, -p <prompt> [--model ...] [--conversation ...]"
        )
        return 0

    # Reject non-run CLI subcommands (e.g. Multica daemon's 10-min `usage` rate-limit probe)
    # before touching T3 Code, so probes never spawn junk T3 threads or burn model quota.
    if len(argv) >= 1 and argv[0] and not argv[0].startswith("-"):
        print(
            f"multica-t3-bridge: unsupported subcommand {argv[0]!r}",
            file=sys.stderr,
        )
        return 1

    parsed = parse_cli_args(argv)
    prompt = parsed["prompt"]
    if prompt is None:
        if not sys.stdin.isatty():
            prompt = sys.stdin.read()
        else:
            print("multica-t3-bridge: missing -p/--print prompt", file=sys.stderr)
            return 2

    if not prompt.strip():
        print("multica-t3-bridge: empty prompt; refusing to start T3 thread", file=sys.stderr)
        return 2

    stream_json = parsed["output_format"] == "stream-json"
    default_provider = (os.environ.get("T3_BRIDGE_PROVIDER") or "antigravity").strip()
    default_model, default_options = config.resolve_model_and_options(
        default_provider, parsed["model"], parsed["effort"]
    )
    provider, model, options = default_provider, default_model, default_options
    fallback_model_display = _format_model_display(default_provider, default_model)
    conversation = env_bridge.resolve_conversation_to_thread_id(parsed["conversation"])
    if conversation:
        m_new_comment = NEW_COMMENT_BLOCK_RE.search(prompt)
        prompt_override_source = (
            m_new_comment.group(1) if m_new_comment else compact_resumed_prompt(prompt)
        )
    else:
        prompt_override_source = prompt
    prompt_model_override = config.parse_prompt_model_override(
        prompt_override_source, default_provider=provider
    )
    if prompt_model_override is not None:
        provider, model, options = prompt_model_override

    model_display = _format_model_display(provider, model)
    timeout = t3_client.parse_go_duration(parsed["print_timeout"])
    log_file = parsed["log_file"].strip()

    cwd = os.path.realpath(os.getcwd())
    if not cwd and parsed["add_dirs"]:
        cwd = os.path.realpath(parsed["add_dirs"][0])

    project_target = config.resolve_target_project()
    issue_id = env_bridge.extract_issue_id(cwd, prompt)

    started = time.monotonic()
    deadline = (started + timeout) if timeout is not None else None
    init_emitted = False
    thread_id = conversation
    _active_thread_id = thread_id
    proxy: Optional[steer.SteerProxyServer] = None

    try:
        task_tmp = Path(tempfile.mkdtemp(prefix="mt3-", dir="/tmp"))
        try:
            os.chmod(task_tmp, 0o700)
        except OSError:
            pass
        _active_temp_dirs.append(task_tmp)
        task_tmp_dir = str(task_tmp)

        daemon_hook_url = os.environ.get("MULTICA_ANTIGRAVITY_HOOK_URL", "").strip()
        daemon_hook_token = os.environ.get("MULTICA_ANTIGRAVITY_HOOK_TOKEN", "").strip()
        want_steer = steer.steer_enabled() and bool(daemon_hook_url and daemon_hook_token)
        want_proxy = want_steer or (provider == "antigravity")
        if want_proxy:
            temp_app_data: Optional[Path] = None
            if want_steer:
                temp_app_data = Path(tempfile.mkdtemp(prefix="multica-t3-appdata-"))
                try:
                    os.chmod(temp_app_data, 0o700)
                except OSError:
                    pass
                _active_temp_dirs.append(temp_app_data)
                env_bridge.write_log_line(log_file, f"CLI app data directory: {temp_app_data}")

            proxy = steer.SteerProxyServer(
                daemon_url=daemon_hook_url if want_steer else "",
                daemon_token=daemon_hook_token if want_steer else "",
                app_data_dir=temp_app_data,
                stream_json=stream_json,
                on_user_input_step=_emit_steer_user_input,
            )
            proxy.start()
            _active_proxy = proxy

        env_bridge.publish_task_env(
            cwd,
            thread_id=conversation,
            issue_id=issue_id,
            task_tmp_dir=task_tmp_dir,
            tracked_files=_active_state_files,
        )

        hook_ctx = {
            "cwd": cwd,
            "project_target": project_target,
            "issue_id": issue_id,
            "task_tmp_dir": task_tmp_dir,
            "prompt": prompt,
            "is_resume": bool(conversation),
            "provider": provider,
            "model": model,
            "conversation": conversation,
        }
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f_proj = pool.submit(
                t3_client.ensure_t3_project, project_target, deadline=deadline
            )
            f_hooks = pool.submit(hooks.run_pre_start_hooks, hook_ctx)
            f_proj.result()
            hook_res = f_hooks.result()

        if hook_res.extra_env:
            env_bridge.publish_task_env(
                cwd,
                thread_id=conversation,
                issue_id=issue_id,
                task_tmp_dir=task_tmp_dir,
                extra_env=hook_res.extra_env,
                tracked_files=_active_state_files,
            )

        hooks_ready = steer.ensure_t3_steer_hook(project_target, cwd)

        body_prompt = (
            hook_res.prompt_replace
            if hook_res.prompt_replace is not None
            else (compact_resumed_prompt(prompt) if conversation else prompt)
        )
        effective_prompt = build_effective_prompt(
            body_prompt,
            task_workdir=cwd,
            project_target=project_target,
            is_resume=bool(conversation),
            task_tmp_dir=task_tmp_dir,
            hook_blocks=hook_res.prompt_blocks,
        )

        start_timeout = min(60.0, timeout) if timeout is not None else 60.0
        if conversation:
            if prompt_model_override is not None and provider and model:
                configured = _configure_resumed_thread_model(
                    conversation,
                    provider,
                    model,
                    options,
                    timeout=min(30.0, start_timeout),
                    deadline=deadline,
                    log_file=log_file,
                )
                if not configured:
                    model_display = fallback_model_display
            rc, out, err = t3_client.run_t3_with_retry(
                ["thread", "send", conversation, "-", "--json"],
                input_text=effective_prompt,
                timeout=start_timeout,
                deadline=deadline,
                retry_on_timeout=False,
            )
        else:
            thread_title = derive_thread_title(cwd, issue_id)
            cmd = [
                "thread",
                "start",
                project_target,
                "-",
                "--title",
                thread_title,
                "--json",
            ]
            if provider and model:
                cmd.extend(["--provider", provider, "--model", model])
                for opt_k, opt_v in options.items():
                    cmd.extend(["--option", f"{opt_k}={opt_v}"])
            elif model:
                cmd.extend(["--model", model])
            rc, out, err = t3_client.run_t3_with_retry(
                cmd,
                input_text=effective_prompt,
                timeout=start_timeout,
                deadline=deadline,
                retry_on_timeout=False,
            )

        start_payload = t3_client.extract_json_object(out) or {}
        if rc != 0:
            duration = round(time.monotonic() - started, 3)
            detail = err.strip() or out.strip() or f"t3 exited with code {rc}"
            err_msg = f"T3 Code start failed (exit={rc}): {detail}"
            if err.strip():
                print(err.strip(), file=sys.stderr)
            if stream_json:
                with _emit_lock:
                    _stream_finished = True
                    emit(
                        {
                            "event": "result",
                            "result": {
                                "conversation_id": thread_id,
                                "status": "TIMEOUT" if rc == 124 else "ERROR",
                                "response": "",
                                "error": err_msg,
                                "duration_seconds": duration,
                                "num_turns": 0,
                            },
                        }
                    )
            else:
                print(err_msg, file=sys.stderr)
            return 1

        thread_id = str(start_payload.get("threadId") or conversation or "")
        run_id = str(start_payload.get("runId") or "")
        if not thread_id:
            raise RuntimeError(f"T3 Code did not return threadId: {out.strip()}")
        _active_thread_id = thread_id

        env_bridge.record_thread_mapping(thread_id, log_file)
        if thread_id != conversation or hook_res.extra_env:
            env_bridge.publish_task_env(
                cwd,
                thread_id=thread_id,
                issue_id=issue_id,
                task_tmp_dir=task_tmp_dir,
                extra_env=hook_res.extra_env,
                tracked_files=_active_state_files,
            )

        if proxy is not None:
            proxy.set_thread_id(thread_id)
            steer.publish_steer_state(
                thread_id,
                proxy.url,
                proxy.proxy_token,
                tracked_files=_active_state_files,
            )

        if stream_json:
            with _emit_lock:
                emit(
                    {
                        "event": "init",
                        "conversation_id": thread_id,
                        "init": {"cwd": cwd, "model": model_display},
                    }
                )
                init_step = next_step_index_locked()
                emit(
                    {
                        "event": "step_update",
                        "step_update": {
                            "conversation_id": thread_id,
                            "step_index": init_step,
                            "state": "DONE",
                            "step_type": "user_input",
                        },
                    }
                )
                init_emitted = True

        outcome, reply, error_detail = t3_client.poll_thread_until_done(
            thread_id,
            run_id,
            project_target=project_target,
            deadline=deadline,
            stop_event=proxy.stop_event if proxy is not None else None,
            is_push_confirmed=(
                (lambda: hooks_ready and proxy is not None and proxy.hook_confirmed)
                if proxy is not None
                else None
            ),
            consume_bg_stops=(proxy.consume_bg_stops if proxy is not None else None),
        )
        duration = round(time.monotonic() - started, 3)

        if outcome == "completed":
            if stream_json:
                with _emit_lock:
                    _stream_finished = True
                    if reply:
                        resp_step = next_step_index_locked()
                        emit(
                            {
                                "event": "step_update",
                                "step_update": {
                                    "conversation_id": thread_id,
                                    "step_index": resp_step,
                                    "state": "DONE",
                                    "step_type": "agent_response",
                                    "text_delta": reply,
                                    "duration_seconds": duration,
                                },
                            }
                        )
                    emit(
                        {
                            "event": "result",
                            "result": {
                                "conversation_id": thread_id,
                                "status": "SUCCESS",
                                "response": reply,
                                "duration_seconds": duration,
                                "num_turns": 1,
                            },
                        }
                    )
            else:
                sys.stdout.write(reply)
                if reply and not reply.endswith("\n"):
                    sys.stdout.write("\n")
                sys.stdout.flush()
            return 0

        if outcome == "timeout":
            status_str = "TIMEOUT"
            err_msg = (
                f"t3 thread {thread_id} timed out after {parsed['print_timeout'] or timeout} "
                f"(the thread may still be running in T3 Code)"
            )
        elif outcome == "waiting":
            status_str = "ERROR"
            err_msg = (
                f"T3 Code thread {thread_id} is waiting for user input/approval. "
                f"Open T3 Code to respond or switch default runtime mode to full-access/auto."
            )
        else:
            status_str = "ERROR"
            err_msg = error_detail or f"T3 Code run failed (outcome={outcome})"

        if stream_json:
            with _emit_lock:
                _stream_finished = True
                if thread_id and not init_emitted:
                    emit(
                        {
                            "event": "init",
                            "conversation_id": thread_id,
                            "init": {"cwd": cwd, "model": model_display},
                        }
                    )
                emit(
                    {
                        "event": "result",
                        "result": {
                            "conversation_id": thread_id,
                            "status": status_str,
                            "response": reply,
                            "error": err_msg,
                            "duration_seconds": duration,
                            "num_turns": 1,
                        },
                    }
                )
        else:
            print(err_msg, file=sys.stderr)
        return 1
    except Exception as exc:
        duration = round(time.monotonic() - started, 3)
        msg = str(exc)
        if stream_json:
            with _emit_lock:
                _stream_finished = True
                if thread_id and not init_emitted:
                    emit(
                        {
                            "event": "init",
                            "conversation_id": thread_id,
                            "init": {"cwd": cwd, "model": model_display},
                        }
                    )
                emit(
                    {
                        "event": "result",
                        "result": {
                            "conversation_id": thread_id,
                            "status": "ERROR",
                            "response": "",
                            "error": msg,
                            "duration_seconds": duration,
                            "num_turns": 0,
                        },
                    }
                )
        else:
            print(msg, file=sys.stderr)
        return 1
    finally:
        _cleanup_all()
