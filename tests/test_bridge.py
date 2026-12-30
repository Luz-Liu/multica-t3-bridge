#!/usr/bin/env python3
"""Automated unit and integration tests for multica-t3-bridge."""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from multica_t3_bridge import cli as bridge_cli  # noqa: E402
from multica_t3_bridge import config as bridge_config  # noqa: E402
from multica_t3_bridge import env_bridge, hooks, steer, t3_client  # noqa: E402


class BridgeTestSuite(unittest.TestCase):
    def test_no_hardcoded_user_paths_secrets_or_private_coupling(self) -> None:
        forbidden = [
            (r"/Users/[a-zA-Z0-9._-]+", "hardcoded /Users/<name> path"),
            (r"(?:gho_|ghp_|xox[bp]-)[A-Za-z0-9_-]{8,}", "hardcoded auth token"),
            (r"multica-bot-memory|bot-tasks|slack-workflow|reply-blocks\.json", "private business extension coupling"),
        ]
        files = [
            REPO_ROOT / "bin" / "multica-t3-bridge",
            REPO_ROOT / "bin" / "multica-t3-env-hook",
            REPO_ROOT / "bin" / "multica-t3-steer-hook",
            REPO_ROOT / "bin" / "multica",
            REPO_ROOT / "shell" / "env.zsh",
            REPO_ROOT / "install.sh",
            REPO_ROOT / "uninstall.sh",
        ] + sorted((REPO_ROOT / "src" / "multica_t3_bridge").glob("*.py"))

        for fp in files:
            txt = fp.read_text(encoding="utf-8")
            for pat, desc in forbidden:
                m = re.search(pat, txt, re.IGNORECASE)
                self.assertIsNone(m, f"Found {desc} ({m.group(0) if m else ''}) in {fp.name}")

    def test_bridge_version_and_dynamic_models(self) -> None:
        bridge = str(REPO_ROOT / "bin" / "multica-t3-bridge")
        r_ver = subprocess.run([bridge, "--version"], text=True, capture_output=True, check=True)
        self.assertRegex(r_ver.stdout.strip(), r"^\d+\.\d+\.\d+$")

        # Non-run probe subcommands (e.g. Multica 10-min `usage` probe) and empty prompts
        # must exit non-zero immediately without spawning a T3 thread.
        r_usage = subprocess.run(
            [bridge, "usage", "--json"],
            input="",
            text=True,
            capture_output=True,
        )
        self.assertEqual(r_usage.returncode, 1)
        self.assertIn("unsupported subcommand", r_usage.stderr)

        r_empty = subprocess.run(
            [bridge, "--output-format", "stream-json"],
            input="   \n",
            text=True,
            capture_output=True,
        )
        self.assertEqual(r_empty.returncode, 2)
        self.assertIn("empty prompt", r_empty.stderr)

        with tempfile.TemporaryDirectory() as td:
            caches = Path(td) / "caches"
            caches.mkdir(parents=True)
            (caches / "codex.json").write_text(
                json.dumps(
                    {
                        "models": [
                            {
                                "slug": "gpt-6-luna",
                                "name": "GPT-6 Luna",
                                "capabilities": {
                                    "optionDescriptors": [
                                        {
                                            "id": "reasoningEffort",
                                            "role": "reasoning",
                                            "options": [
                                                {"id": "low", "label": "Low"},
                                                {"id": "high", "label": "High"},
                                                {"id": "xhigh", "label": "Extra"},
                                            ],
                                        }
                                    ]
                                },
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            env = os.environ.copy()
            env["T3_BRIDGE_BASE_DIR"] = td
            env["T3_BRIDGE_PROVIDER"] = "codex"
            r_mod = subprocess.run([bridge, "models"], env=env, text=True, capture_output=True, check=True)
            self.assertIn("gpt-6-luna\tGPT-6 Luna (High)", r_mod.stdout)
            self.assertIn("gpt-6-luna-xhigh\tGPT-6 Luna (Extra)", r_mod.stdout)

    def test_multi_provider_options_resolution(self) -> None:
        old_base = os.environ.get("T3_BRIDGE_BASE_DIR")
        old_opts = os.environ.get("T3_BRIDGE_OPTIONS")
        try:
            with tempfile.TemporaryDirectory() as td:
                caches = Path(td) / "caches"
                caches.mkdir(parents=True)
                (caches / "claudeAgent.json").write_text(
                    json.dumps(
                        {
                            "models": [
                                {
                                    "slug": "claude-opus-5-5",
                                    "name": "Claude Opus 5.5",
                                    "capabilities": {
                                        "optionDescriptors": [
                                            {"id": "effort", "role": "reasoning", "options": []}
                                        ]
                                    },
                                }
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
                os.environ["T3_BRIDGE_BASE_DIR"] = td
                os.environ["T3_BRIDGE_OPTIONS"] = "fastMode=true"
                model, opts = bridge_config.resolve_model_and_options(
                    "claudeAgent", "claude-opus-5-5-xhigh", ""
                )
                self.assertEqual(model, "claude-opus-5-5")
                self.assertEqual(opts, {"effort": "xhigh", "fastMode": "true"})
        finally:
            if old_base is None:
                os.environ.pop("T3_BRIDGE_BASE_DIR", None)
            else:
                os.environ["T3_BRIDGE_BASE_DIR"] = old_base
            if old_opts is None:
                os.environ.pop("T3_BRIDGE_OPTIONS", None)
            else:
                os.environ["T3_BRIDGE_OPTIONS"] = old_opts

    def test_empty_model_defers_to_t3_project_default(self) -> None:
        saved = {
            k: os.environ.get(k)
            for k in ("T3_BRIDGE_MODEL", "T3_BRIDGE_EFFORT", "T3_BRIDGE_THOUGHT_LEVEL", "T3_BRIDGE_OPTIONS")
        }
        try:
            for k in saved:
                os.environ.pop(k, None)
            # 未指定模型时应返回空，让 `t3 thread start` 继承 T3 Project 默认配置
            self.assertEqual(
                bridge_config.resolve_model_and_options("antigravity", "", ""),
                ("", {}),
            )
            # 显式传入模型时仍按原规则解析 model 与 effort
            model, opts = bridge_config.resolve_model_and_options(
                "antigravity", "gemini-4-neon-xhigh", ""
            )
            self.assertEqual(model, "gemini-4-neon")
            self.assertEqual(opts, {"thought_level": "xhigh"})
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_prompt_model_override_directive(self) -> None:
        old_base = os.environ.get("T3_BRIDGE_BASE_DIR")
        try:
            with tempfile.TemporaryDirectory() as td:
                caches = Path(td) / "caches"
                caches.mkdir(parents=True)
                (caches / "codex.json").write_text(
                    json.dumps(
                        {
                            "models": [
                                {
                                    "slug": "gpt-6.3-astra",
                                    "name": "GPT-6.3 Astra",
                                    "capabilities": {
                                        "optionDescriptors": [
                                            {"id": "reasoningEffort", "role": "reasoning", "options": []}
                                        ]
                                    },
                                }
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
                os.environ["T3_BRIDGE_BASE_DIR"] = td

                # Explicit provider + effort
                res = bridge_config.parse_prompt_model_override(
                    "<!-- t3-model: codex/gpt-6.3-astra effort=xhigh -->\n请排查这个 bug"
                )
                self.assertEqual(res, ("codex", "gpt-6.3-astra", {"reasoningEffort": "xhigh"}))

                # Blockquoted comment form (Multica [NEW COMMENT]) + suffix shorthand + auto provider inference
                res2 = bridge_config.parse_prompt_model_override(
                    "[NEW COMMENT]\n> <!-- t3-model: gpt-6.3-astra-high -->\n> 用高配复核一下"
                )
                self.assertEqual(res2, ("codex", "gpt-6.3-astra", {"reasoningEffort": "high"}))

                # Inline backtick mention inside docs must NOT trigger override
                res_inline = bridge_config.parse_prompt_model_override(
                    "Use `<!-- t3-model: codex/gpt-6.3-astra effort=xhigh -->` when needed."
                )
                self.assertIsNone(res_inline)

                # Last directive wins when multiple standalone directives exist
                res_last = bridge_config.parse_prompt_model_override(
                    "<!-- t3-model: codex/gpt-6.3-astra effort=high -->\n"
                    "> <!-- t3-model: antigravity/gemini-4-carbon effort=medium -->\n"
                )
                self.assertEqual(res_last, ("antigravity", "gemini-4-carbon", {"thought_level": "medium"}))

                # Multica initial prompt embeds issue JSON with Go-escaped \u003c / \u003e
                multica_initial_prompt = (
                    "You are running as a local coding agent for a Multica workspace.\n\n"
                    "```json\n"
                    '{"id":"01a2b3d7","identifier":"BD-4061","description":"\\u003c!-- t3-model: codex/gpt-6.3-astra effort=high --\\u003e\\n请排查这个 bug"}\n'
                    "```\n"
                )
                res_json = bridge_config.parse_prompt_model_override(multica_initial_prompt)
                self.assertEqual(res_json, ("codex", "gpt-6.3-astra", {"reasoningEffort": "high"}))

                # Fenced non-JSON code block example inside description must NOT trigger override
                multica_doc_example_prompt = (
                    "```json\n"
                    '{"id":"01a2b3d7","description":"示例：\\n```markdown\\n\\u003c!-- t3-model: codex/gpt-6.3-astra effort=high --\\u003e\\n```"}\n'
                    "```\n"
                )
                self.assertIsNone(bridge_config.parse_prompt_model_override(multica_doc_example_prompt))

                # Malformed directives with empty provider or empty model must be rejected
                self.assertIsNone(
                    bridge_config.parse_prompt_model_override(
                        "<!-- t3-model: /gpt-6.3-astra effort=high -->"
                    )
                )
                self.assertIsNone(
                    bridge_config.parse_prompt_model_override("<!-- t3-model: codex/ -->")
                )
                self.assertIsNone(
                    bridge_config.parse_prompt_model_override("<!-- t3-model: / -->")
                )
        finally:
            if old_base is None:
                os.environ.pop("T3_BRIDGE_BASE_DIR", None)
            else:
                os.environ["T3_BRIDGE_BASE_DIR"] = old_base

    def test_resumed_thread_configure_failure_warns_and_returns_false(self) -> None:
        import io
        from contextlib import redirect_stderr

        captured_cmds: list[list[str]] = []

        def fake_run_with_retry(cmd: list[str], **_kwargs: object) -> tuple[int, str, str]:
            captured_cmds.append(cmd)
            return 1, "", "unknown model: codex/nonexistent"

        orig = t3_client.run_t3_with_retry
        stderr_buf = io.StringIO()
        try:
            t3_client.run_t3_with_retry = fake_run_with_retry
            with redirect_stderr(stderr_buf):
                ok = bridge_cli._configure_resumed_thread_model(
                    "mcp:11111111-2222-3333-4444-555555555555",
                    "codex",
                    "nonexistent",
                    {"reasoningEffort": "high"},
                    timeout=10.0,
                    deadline=None,
                )
        finally:
            t3_client.run_t3_with_retry = orig

        self.assertFalse(ok)
        self.assertEqual(len(captured_cmds), 1)
        self.assertIn("--option", captured_cmds[0])
        self.assertIn("reasoningEffort=high", captured_cmds[0])
        self.assertIn("thread configure failed", stderr_buf.getvalue())
        self.assertIn("unknown model: codex/nonexistent", stderr_buf.getvalue())

    def test_pre_start_hooks_parallel_and_fail_open(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            hooks_dir = Path(td) / "hooks.d"
            hooks_dir.mkdir()

            h1 = hooks_dir / "10-json.py"
            h1.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "ctx = json.loads(sys.stdin.read())\n"
                "print(json.dumps({'prompt_prepend': f'HOOK1:{ctx[\"issue_id\"]}', 'prompt_replace': 'CLEANED_PROMPT', 'env': {'CUSTOM_HOOK_VAR': 'ok'}}))\n",
                encoding="utf-8",
            )
            h1.chmod(0o755)

            h2 = hooks_dir / "20-plain.sh"
            h2.write_text("#!/bin/sh\necho 'HOOK2:plain'\n", encoding="utf-8")
            h2.chmod(0o755)

            h3 = hooks_dir / "30-broken.sh"
            h3.write_text("#!/bin/sh\necho 'ignored' >&2\nexit 1\n", encoding="utf-8")
            h3.chmod(0o755)

            old_hooks_dir = bridge_config.HOOKS_DIR
            old_cfg_file = bridge_config.LOCAL_CONFIG_FILE
            try:
                bridge_config.HOOKS_DIR = hooks_dir
                bridge_config.LOCAL_CONFIG_FILE = Path(td) / "config.json"
                res = hooks.run_pre_start_hooks(
                    {
                        "cwd": td,
                        "project_target": td,
                        "issue_id": "issue-123",
                        "task_tmp_dir": td,
                        "prompt": "hi",
                        "is_resume": False,
                        "provider": "antigravity",
                        "model": "gemini-4-neon",
                        "conversation": "",
                    }
                )
            finally:
                bridge_config.HOOKS_DIR = old_hooks_dir
                bridge_config.LOCAL_CONFIG_FILE = old_cfg_file

            self.assertEqual(res.prompt_blocks, ["HOOK1:issue-123", "HOOK2:plain"])
            self.assertEqual(res.prompt_replace, "CLEANED_PROMPT")
            self.assertEqual(res.extra_env, {"CUSTOM_HOOK_VAR": "ok"})

    def test_compact_resumed_prompt(self) -> None:
        raw = (
            "You are running as a local coding agent for a Multica workspace.\n\n"
            "Your assigned issue ID is: 01a281b0-86ed-78ce-9095-2c5ecf4c62e2\n\n"
            "[NEW COMMENT] A user just left a new comment. Focus on THIS comment:\n\n"
            "> Please run the unit tests and report back.\n\n"
            "The issue is unchanged since your last run — the server compared title and description.\n\n"
            "You're resuming the prior session, and the triggering comment is already included above. "
            "No other new comments on this issue since your last run — this turn's issue-wide delta is empty.\n\n"
            "Post your reply as a comment — always use the trigger comment ID below.\n\n"
            "Write the body file first (rules: ## Comment Formatting above):\n\n"
            "    multica issue comment add 01a281b0-86ed-78ce-9095-2c5ecf4c62e2 --parent 01a28322-a4c4-7e94-b934-94ffb90838c2 --content-file ./reply.md --output table && rm ./reply.md\n\n"
            "Keep the `&&`...\n\n"
            "## On Behalf Of\n\n"
            "You are acting on behalf of **Alice** (alice@example.com). Apply any person-specific rules.\n"
        )
        old = os.environ.get("T3_BRIDGE_COMPACT_RESUME")
        try:
            os.environ.pop("T3_BRIDGE_COMPACT_RESUME", None)
            compact = bridge_cli.compact_resumed_prompt(raw)
            self.assertIn("Please run the unit tests and report back.", compact)
            self.assertIn("--parent 01a28322-a4c4-7e94-b934-94ffb90838c2", compact)
            self.assertIn("Alice", compact)
            self.assertNotIn("Comment Formatting", compact)
            self.assertLess(len(compact), len(raw) * 0.5)

            os.environ["T3_BRIDGE_COMPACT_RESUME"] = "0"
            self.assertEqual(bridge_cli.compact_resumed_prompt(raw), raw)
        finally:
            if old is None:
                os.environ.pop("T3_BRIDGE_COMPACT_RESUME", None)
            else:
                os.environ["T3_BRIDGE_COMPACT_RESUME"] = old

    def test_env_allowlist_and_shim_roundtrip(self) -> None:
        old_allow = os.environ.get("T3_BRIDGE_ENV_ALLOWLIST")
        try:
            os.environ["T3_BRIDGE_ENV_ALLOWLIST"] = "TEAM_*,SAFE_FLAG"
            self.assertTrue(env_bridge.should_forward_env_key("MULTICA_ISSUE_ID"))
            self.assertTrue(env_bridge.should_forward_env_key("TEAM_PROJECT"))
            self.assertTrue(env_bridge.should_forward_env_key("SAFE_FLAG"))
            self.assertFalse(env_bridge.should_forward_env_key("UNRELATED_SECRET"))
        finally:
            if old_allow is None:
                os.environ.pop("T3_BRIDGE_ENV_ALLOWLIST", None)
            else:
                os.environ["T3_BRIDGE_ENV_ALLOWLIST"] = old_allow

        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td) / "state"
            env_dir = state_dir / "env"
            env_dir.mkdir(parents=True)
            workdir = Path(td) / "multica_workspaces" / "task-1"
            (workdir / ".multica").mkdir(parents=True)
            (workdir / ".multica" / "daemon_task_context.json").write_text("{}", encoding="utf-8")
            real_wd = os.path.realpath(str(workdir))

            state_file = env_dir / f"{hashlib.sha256(real_wd.encode()).hexdigest()}.json"
            state_file.write_text(
                json.dumps(
                    {
                        "pid": os.getpid(),
                        "workdir": real_wd,
                        "env": {
                            "MULTICA_ISSUE_ID": "11111111-2222-3333-4444-555555555555",
                            "MULTICA_AGENT_NAME": "test-bot",
                        },
                    }
                ),
                encoding="utf-8",
            )
            os.chmod(state_file, 0o600)

            env = os.environ.copy()
            env["MULTICA_T3_BRIDGE_STATE_DIR"] = str(state_dir)
            env.pop("MULTICA_ISSUE_ID", None)
            env.pop("MULTICA_AGENT_NAME", None)

            r_hook = subprocess.run(
                [str(REPO_ROOT / "bin" / "multica-t3-env-hook")],
                cwd=real_wd,
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertIn("export MULTICA_ISSUE_ID=11111111-2222-3333-4444-555555555555", r_hook.stdout)

            fake_real = Path(td) / "real-multica"
            fake_real.write_text(
                "#!/bin/sh\necho \"ISSUE=$MULTICA_ISSUE_ID AGENT=$MULTICA_AGENT_NAME ARGS=$*\"\n",
                encoding="utf-8",
            )
            fake_real.chmod(0o755)
            env["MULTICA_REAL_BIN"] = str(fake_real)

            r_shim = subprocess.run(
                [str(REPO_ROOT / "bin" / "multica"), "issue", "get"],
                cwd=real_wd,
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertIn("ISSUE=11111111-2222-3333-4444-555555555555", r_shim.stdout)
            self.assertIn("AGENT=test-bot", r_shim.stdout)
            self.assertIn("ARGS=issue get", r_shim.stdout)

    def test_steer_hook_proxy_roundtrip(self) -> None:
        received: list[dict] = []

        class DaemonHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: object) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                n = int(self.headers.get("Content-Length", "0"))
                received.append(json.loads(self.rfile.read(n).decode("utf-8")))
                body = json.dumps({"injectSteps": [{"userMessage": "pivot now"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        daemon = http.server.ThreadingHTTPServer(("127.0.0.1", 0), DaemonHandler)
        t = threading.Thread(target=daemon.serve_forever, daemon=True)
        t.start()

        with tempfile.TemporaryDirectory() as td:
            app_data = Path(td) / "appdata"
            state_dir = Path(td) / "state"
            steer_dir = state_dir / "steer"
            steer_dir.mkdir(parents=True)

            proxy = steer.SteerProxyServer(
                daemon_url=f"http://127.0.0.1:{daemon.server_address[1]}/hook",
                daemon_token="secret-daemon-tok",
                app_data_dir=app_data,
                stream_json=False,
            )
            proxy.start()
            try:
                thread_id = "mcp:aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
                proxy.set_thread_id(thread_id)
                tid_hash = hashlib.sha256(thread_id.encode()).hexdigest()
                sf = steer_dir / f"thread-{tid_hash}.json"
                sf.write_text(
                    json.dumps(
                        {
                            "pid": os.getpid(),
                            "thread_id": thread_id,
                            "proxy_url": proxy.url,
                            "proxy_token": proxy.proxy_token,
                        }
                    ),
                    encoding="utf-8",
                )
                os.chmod(sf, 0o600)

                env = os.environ.copy()
                env["MULTICA_T3_BRIDGE_STATE_DIR"] = str(state_dir)
                env["T3CODE_THREAD_ID"] = thread_id

                r = subprocess.run(
                    [str(REPO_ROOT / "bin" / "multica-t3-steer-hook")],
                    input=json.dumps({"conversationId": "acp-parent-1"}),
                    env=env,
                    text=True,
                    capture_output=True,
                    check=True,
                )
                self.assertEqual(json.loads(r.stdout), {"injectSteps": [{"userMessage": "pivot now"}]})
                self.assertEqual(received, [{"conversationId": thread_id}])

                r_sub = subprocess.run(
                    [str(REPO_ROOT / "bin" / "multica-t3-steer-hook")],
                    input=json.dumps({"conversationId": "acp-subagent-2"}),
                    env=env,
                    text=True,
                    capture_output=True,
                    check=True,
                )
                self.assertEqual(json.loads(r_sub.stdout), {})
                self.assertTrue(proxy.hook_confirmed)
                self.assertFalse(proxy.stop_event.is_set())

                # Subagent Stop must NOT wake parent.
                r_sub_stop = subprocess.run(
                    [str(REPO_ROOT / "bin" / "multica-t3-steer-hook")],
                    input=json.dumps({"hookEventName": "Stop", "conversationId": "acp-subagent-2", "fullyIdle": True}),
                    env=env,
                    text=True,
                    capture_output=True,
                    check=True,
                )
                self.assertEqual(json.loads(r_sub_stop.stdout), {})
                self.assertFalse(proxy.stop_event.is_set())

                # Parent Stop with fullyIdle=False (background tasks still running) must NOT wake early.
                r_busy_stop = subprocess.run(
                    [str(REPO_ROOT / "bin" / "multica-t3-steer-hook")],
                    input=json.dumps({"hookEventName": "Stop", "conversationId": "acp-parent-1", "fullyIdle": False}),
                    env=env,
                    text=True,
                    capture_output=True,
                    check=True,
                )
                self.assertEqual(json.loads(r_busy_stop.stdout), {})
                self.assertFalse(proxy.stop_event.is_set())

                # Parent Stop with fullyIdle=True MUST wake immediately, while preserving bg-stop signal!
                r_idle_stop = subprocess.run(
                    [str(REPO_ROOT / "bin" / "multica-t3-steer-hook")],
                    input=json.dumps({"hookEventName": "Stop", "conversationId": "acp-parent-1", "fullyIdle": True, "terminationReason": "NO_TOOL_CALL"}),
                    env=env,
                    text=True,
                    capture_output=True,
                    check=True,
                )
                self.assertEqual(json.loads(r_idle_stop.stdout), {})
                self.assertTrue(proxy.stop_event.is_set())
                self.assertEqual(proxy.consume_bg_stops(), 1)
                self.assertEqual(proxy.consume_bg_stops(), 0)
            finally:
                proxy.close()
                daemon.shutdown()
                daemon.server_close()

    def test_install_copy_mode_and_env_zsh_path_fix(self) -> None:
        with tempfile.TemporaryDirectory() as fake_home:
            home = Path(fake_home)
            legacy = (
                '. "$HOME/.cargo/env"\n'
                "_multica_t3_load_env() {\n"
                '  [[ -n "$_MULTICA_T3_ENV_LOADED" ]] && return 0\n'
                "}\n"
                "_multica_t3_load_env\n"
                "typeset -ga chpwd_functions\n"
                "if (( ${chpwd_functions[(Ie)_multica_t3_load_env]} == 0 )); then\n"
                "  chpwd_functions+=(_multica_t3_load_env)\n"
                "fi\n"
                'export EXTRA_KEEP="yes"\n'
            )
            zshenv = home / ".zshenv"
            zshenv.write_text(legacy, encoding="utf-8")
            os.chmod(zshenv, 0o600)

            env = os.environ.copy()
            env["HOME"] = fake_home

            subprocess.run(
                [str(REPO_ROOT / "install.sh"), "--copy", "--no-multica-shim", "--skip-doctor"],
                env=env,
                check=True,
                capture_output=True,
            )

            # Verify --copy mode standalone binary executes without repo in PYTHONPATH.
            copied_bridge = home / ".local" / "bin" / "multica-t3-bridge"
            self.assertFalse(copied_bridge.is_symlink())
            r_ver = subprocess.run([str(copied_bridge), "--version"], env=env, text=True, capture_output=True, check=True)
            self.assertRegex(r_ver.stdout.strip(), r"^\d+\.\d+\.\d+$")

            # Verify ~/.zshenv migration + mode preservation.
            self.assertEqual(stat.S_IMODE(zshenv.stat().st_mode), 0o600)
            migrated = zshenv.read_text(encoding="utf-8")
            self.assertIn("# >>> multica-t3-bridge >>>", migrated)
            self.assertIn('export EXTRA_KEEP="yes"', migrated)
            self.assertNotIn("chpwd_functions+=(_multica_t3_load_env)", migrated)

            # Verify env.zsh under `zsh -f -u`, PATH prepend, and no duplicate PATH entries.
            ws = home / "multica_workspaces" / "t1"
            ws.mkdir(parents=True)
            (home / ".local" / "state" / "multica-t3-bridge" / "env").mkdir(parents=True)
            r_zsh = subprocess.run(
                [
                    "zsh",
                    "-f",
                    "-u",
                    "-c",
                    f'export PATH="/usr/bin:/bin"; cd "{ws}"; '
                    f'source "{home}/.local/share/multica-t3-bridge/shell/env.zsh"; '
                    f'unset _MULTICA_T3_ENV_LOADED; '
                    f'source "{home}/.local/share/multica-t3-bridge/shell/env.zsh"; '
                    f'echo "$PATH"',
                ],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )
            out_path = r_zsh.stdout.strip()
            self.assertTrue(out_path.startswith(f"{fake_home}/.local/bin:"))
            self.assertEqual(out_path.split(":").count(f"{fake_home}/.local/bin"), 1)

            # Verify clean uninstall.
            subprocess.run(
                [str(REPO_ROOT / "uninstall.sh")],
                env=env,
                check=True,
                capture_output=True,
            )
            cleaned = zshenv.read_text(encoding="utf-8")
            self.assertNotIn("multica-t3-bridge", cleaned)
            self.assertIn('export EXTRA_KEEP="yes"', cleaned)
            self.assertFalse((home / ".local" / "share" / "multica-t3-bridge" / "lib" / "multica_t3_bridge").exists())

    def test_poll_waits_for_background_task_followup_run(self) -> None:
        tid = "mcp:11111111-2222-3333-4444-555555555555"
        run1 = f"run:thread:{tid}:ordinal:1"
        run2 = f"run:thread:{tid}:ordinal:2"

        show_responses = iter(
            [
                {
                    "thread": {"threadId": tid, "status": "completed", "latestRunId": run1, "activeRunId": None, "pendingRequestCount": 0},
                    "messages": [{"role": "assistant", "runId": run1, "text": "Please hold on..."}],
                },
                {
                    "thread": {"threadId": tid, "status": "running", "latestRunId": run2, "activeRunId": run2, "pendingRequestCount": 0},
                    "messages": [{"role": "assistant", "runId": run1, "text": "Please hold on..."}],
                },
                {
                    "thread": {"threadId": tid, "status": "completed", "latestRunId": run2, "activeRunId": None, "pendingRequestCount": 0},
                    "messages": [
                        {"role": "assistant", "runId": run1, "text": "Please hold on..."},
                        {"role": "assistant", "runId": run2, "text": "Final answer after background task"},
                    ],
                },
            ]
        )
        list_responses = iter(
            [
                [{"threadId": tid, "pendingBackgroundTasks": [{"id": "bg-1"}], "blockedOnThreadWait": False}],
                [{"threadId": tid, "pendingBackgroundTasks": [], "blockedOnThreadWait": False}],
            ]
        )

        def fake_run_t3(args: list[str], **_kwargs: object) -> tuple[int, str, str]:
            if args[:2] == ["thread", "show"]:
                return 0, json.dumps(next(show_responses)), ""
            if args[:2] == ["thread", "list"]:
                return 0, json.dumps(next(list_responses)), ""
            raise AssertionError(f"unexpected args: {args}")

        orig_run = t3_client.run_t3
        orig_interval = t3_client.POLL_INTERVAL_SECONDS
        try:
            t3_client.run_t3 = fake_run_t3
            t3_client.POLL_INTERVAL_SECONDS = 0.001
            outcome, reply, err = t3_client.poll_thread_until_done(
                tid, run1, project_target="/tmp/fake-proj", deadline=None
            )
        finally:
            t3_client.run_t3 = orig_run
            t3_client.POLL_INTERVAL_SECONDS = orig_interval

        self.assertEqual(outcome, "completed")
        self.assertEqual(reply, "Final answer after background task")
        self.assertEqual(err, "")

    def test_adaptive_poll_interval(self) -> None:
        old = os.environ.get("T3_BRIDGE_POLL_INTERVAL")
        try:
            os.environ.pop("T3_BRIDGE_POLL_INTERVAL", None)
            self.assertEqual(t3_client.adaptive_poll_interval(0.0), 2.0)
            self.assertEqual(t3_client.adaptive_poll_interval(30.0), 3.0)
            self.assertEqual(t3_client.adaptive_poll_interval(180.0), 5.0)
            self.assertEqual(t3_client.adaptive_poll_interval(0.0, push_confirmed=True), 30.0)

            os.environ["T3_BRIDGE_POLL_INTERVAL"] = "1.5"
            self.assertEqual(t3_client.adaptive_poll_interval(180.0, push_confirmed=True), 1.5)
        finally:
            if old is None:
                os.environ.pop("T3_BRIDGE_POLL_INTERVAL", None)
            else:
                os.environ["T3_BRIDGE_POLL_INTERVAL"] = old

    def test_stop_hook_push_wakes_poll_immediately(self) -> None:
        import time

        tid = "mcp:22222222-3333-4444-5555-666666666666"
        run1 = f"run:thread:{tid}:ordinal:1"
        stop_ev = threading.Event()
        show_calls = 0

        def fake_run_t3(args: list[str], **_kwargs: object) -> tuple[int, str, str]:
            nonlocal show_calls
            if args[:2] == ["thread", "show"]:
                show_calls += 1
                return 0, json.dumps({
                    "thread": {"threadId": tid, "status": "completed", "latestRunId": run1, "activeRunId": None, "pendingRequestCount": 0},
                    "messages": [{"role": "assistant", "runId": run1, "text": "Instant push reply"}],
                }), ""
            if args[:2] == ["thread", "list"]:
                return 0, json.dumps([{"threadId": tid, "pendingBackgroundTasks": [], "blockedOnThreadWait": False}]), ""
            raise AssertionError(f"unexpected args: {args}")

        def trigger_stop() -> None:
            time.sleep(0.05)
            stop_ev.set()

        orig_run = t3_client.run_t3
        orig_settle = t3_client.STOP_PUSH_SETTLE_SECONDS
        try:
            t3_client.run_t3 = fake_run_t3
            t3_client.STOP_PUSH_SETTLE_SECONDS = 0.0
            t = threading.Thread(target=trigger_stop, daemon=True)
            t.start()
            t0 = time.monotonic()
            outcome, reply, err = t3_client.poll_thread_until_done(
                tid,
                run1,
                project_target="/tmp/fake-proj",
                deadline=None,
                stop_event=stop_ev,
                is_push_confirmed=lambda: True,
            )
            elapsed = time.monotonic() - t0
        finally:
            t3_client.run_t3 = orig_run
            t3_client.STOP_PUSH_SETTLE_SECONDS = orig_settle

        self.assertEqual(outcome, "completed")
        self.assertEqual(reply, "Instant push reply")
        self.assertEqual(err, "")
        self.assertEqual(show_calls, 1)
        self.assertLess(elapsed, 1.0)  # Woke immediately instead of sleeping 30s!

    def test_poll_tracks_fast_background_followup_before_heartbeat(self) -> None:
        """Background task completes and wakes a follow-up run before the next poll."""
        tid = "mcp:33333333-4444-5555-6666-777777777777"
        run4 = f"run:thread:{tid}:ordinal:4"
        run5 = f"run:thread:{tid}:ordinal:5"
        run6 = f"run:thread:{tid}:ordinal:6"

        orig_run = t3_client.run_t3
        orig_interval = t3_client.POLL_INTERVAL_SECONDS

        # Case 1: Truncated messages (>=50 items, min_ord > run4) isolates consume_bg_stops:
        # without bg-stop signal, returns run4; with bg-stop signal, tracks run5 to completion.
        truncated_run5_msgs = [
            {"role": "assistant", "runId": run5, "text": f"step {i}"} for i in range(50)
        ]

        def fake_run_t3_truncated(args: list[str], **_kwargs: object) -> tuple[int, str, str]:
            if args[:2] == ["thread", "show"]:
                return 0, json.dumps({
                    "thread": {"threadId": tid, "status": "completed", "latestRunId": run5, "activeRunId": None, "pendingRequestCount": 0},
                    "messages": truncated_run5_msgs,
                }), ""
            if args[:2] == ["thread", "list"]:
                return 0, json.dumps([{"threadId": tid, "pendingBackgroundTasks": [], "blockedOnThreadWait": False}]), ""
            raise AssertionError(f"unexpected args: {args}")

        try:
            t3_client.run_t3 = fake_run_t3_truncated
            t3_client.POLL_INTERVAL_SECONDS = 0.001
            bg_stops = iter([1, 0])
            outcome, reply, err = t3_client.poll_thread_until_done(
                tid, run4, project_target="/tmp/fake-proj", deadline=None,
                consume_bg_stops=lambda: next(bg_stops, 0),
            )
            self.assertEqual(outcome, "completed")
            self.assertIn("step 49", reply)
            self.assertEqual(err, "")

            # Without bg-stop signal and truncated messages, do not blindly adopt run5.
            outcome2, reply2, _ = t3_client.poll_thread_until_done(
                tid, run4, project_target="/tmp/fake-proj", deadline=None,
            )
            self.assertEqual(outcome2, "completed")
            self.assertEqual(reply2, "")
        finally:
            t3_client.run_t3 = orig_run
            t3_client.POLL_INTERVAL_SECONDS = orig_interval

        # Case 2: Chained bg stops (Run 4 stopped + Run 5 also stopped with bg task #2 before poll)
        # must keep awaiting_bg_wakeup=True across the Run 4 -> Run 5 transition so grace window catches Run 6.
        chained_bg_stops = iter([2, 0, 0])
        chained_shows = iter(
            [
                {
                    "thread": {"threadId": tid, "status": "completed", "latestRunId": run5, "activeRunId": None, "pendingRequestCount": 0},
                    "messages": [
                        {"role": "user", "runId": run4, "text": "go"},
                        {"role": "assistant", "runId": run4, "text": "bg1 started"},
                        {"role": "assistant", "runId": run5, "text": "bg2 started"},
                    ],
                },
                {
                    "thread": {"threadId": tid, "status": "completed", "latestRunId": run6, "activeRunId": None, "pendingRequestCount": 0},
                    "messages": [
                        {"role": "user", "runId": run4, "text": "go"},
                        {"role": "assistant", "runId": run4, "text": "bg1 started"},
                        {"role": "assistant", "runId": run5, "text": "bg2 started"},
                        {"role": "assistant", "runId": run6, "text": "All done after bg2"},
                    ],
                },
            ]
        )

        def fake_run_t3_chained(args: list[str], **_kwargs: object) -> tuple[int, str, str]:
            if args[:2] == ["thread", "show"]:
                return 0, json.dumps(next(chained_shows)), ""
            if args[:2] == ["thread", "list"]:
                return 0, json.dumps([{"threadId": tid, "pendingBackgroundTasks": [], "blockedOnThreadWait": False}]), ""
            raise AssertionError(f"unexpected args: {args}")

        try:
            t3_client.run_t3 = fake_run_t3_chained
            t3_client.POLL_INTERVAL_SECONDS = 0.001
            outcome, reply, err = t3_client.poll_thread_until_done(
                tid, run4, project_target="/tmp/fake-proj", deadline=None,
                consume_bg_stops=lambda: next(chained_bg_stops, 0),
            )
        finally:
            t3_client.run_t3 = orig_run
            t3_client.POLL_INTERVAL_SECONDS = orig_interval

        self.assertEqual(outcome, "completed")
        self.assertEqual(reply, "All done after bg2")
        self.assertEqual(err, "")

        # Case 3: No Stop hook (non-Antigravity / missed hook), Run 5 already completed without a user message.
        def fake_run_t3_no_hook(args: list[str], **_kwargs: object) -> tuple[int, str, str]:
            if args[:2] == ["thread", "show"]:
                return 0, json.dumps({
                    "thread": {"threadId": tid, "status": "completed", "latestRunId": run5, "activeRunId": None, "pendingRequestCount": 0},
                    "messages": [
                        {"role": "user", "runId": run4, "text": "authorized"},
                        {"role": "assistant", "runId": run4, "text": "Uploading screenshots, please wait..."},
                        {"role": "assistant", "runId": run5, "text": "Published without Stop hook"},
                    ],
                }), ""
            if args[:2] == ["thread", "list"]:
                return 0, json.dumps([{"threadId": tid, "pendingBackgroundTasks": [], "blockedOnThreadWait": False}]), ""
            raise AssertionError(f"unexpected args: {args}")

        try:
            t3_client.run_t3 = fake_run_t3_no_hook
            t3_client.POLL_INTERVAL_SECONDS = 0.001
            outcome, reply, err = t3_client.poll_thread_until_done(
                tid, run4, project_target="/tmp/fake-proj", deadline=None
            )
        finally:
            t3_client.run_t3 = orig_run
            t3_client.POLL_INTERVAL_SECONDS = orig_interval

        self.assertEqual(outcome, "completed")
        self.assertEqual(reply, "Published without Stop hook")
        self.assertEqual(err, "")

    def test_poll_does_not_hijack_external_user_run_or_empty_messages(self) -> None:
        """External user runs and empty message windows must not hijack unrelated runs."""
        tid = "mcp:44444444-5555-6666-7777-888888888888"
        run4 = f"run:thread:{tid}:ordinal:4"
        run5 = f"run:thread:{tid}:ordinal:5"
        run6 = f"run:thread:{tid}:ordinal:6"

        orig_run = t3_client.run_t3
        orig_interval = t3_client.POLL_INTERVAL_SECONDS

        # Subcase 1: Human starts Run 5 immediately after Run 4 -> return Run 4's reply.
        def fake_human_run5(args: list[str], **_kwargs: object) -> tuple[int, str, str]:
            if args[:2] == ["thread", "show"]:
                return 0, json.dumps({
                    "thread": {"threadId": tid, "status": "running", "latestRunId": run5, "activeRunId": run5, "pendingRequestCount": 0},
                    "messages": [
                        {"role": "user", "runId": run4, "text": "original task"},
                        {"role": "assistant", "runId": run4, "text": "Run 4 final answer"},
                        {"role": "user", "runId": run5, "text": "manual follow-up in T3 UI"},
                    ],
                }), ""
            raise AssertionError(f"unexpected args: {args}")

        # Subcase 2: Run 4 -> bg Run 5 completes -> human starts Run 6 before poll -> return Run 5's reply!
        def fake_bg_then_human_run6(args: list[str], **_kwargs: object) -> tuple[int, str, str]:
            if args[:2] == ["thread", "show"]:
                return 0, json.dumps({
                    "thread": {"threadId": tid, "status": "running", "latestRunId": run6, "activeRunId": run6, "pendingRequestCount": 0},
                    "messages": [
                        {"role": "user", "runId": run4, "text": "original task"},
                        {"role": "assistant", "runId": run4, "text": "Waiting on bg..."},
                        {"role": "assistant", "runId": run5, "text": "Run 5 completed answer"},
                        {"role": "user", "runId": run6, "text": "human follow-up"},
                    ],
                }), ""
            raise AssertionError(f"unexpected args: {args}")

        # Subcase 3: Empty messages list with no bg-stop signal -> must NOT hijack Run 5.
        def fake_empty_msgs(args: list[str], **_kwargs: object) -> tuple[int, str, str]:
            if args[:2] == ["thread", "show"]:
                return 0, json.dumps({
                    "thread": {"threadId": tid, "status": "running", "latestRunId": run5, "activeRunId": run5, "pendingRequestCount": 0},
                    "messages": [],
                }), ""
            raise AssertionError(f"unexpected args: {args}")

        try:
            t3_client.POLL_INTERVAL_SECONDS = 0.001

            t3_client.run_t3 = fake_human_run5
            outcome, reply, err = t3_client.poll_thread_until_done(
                tid, run4, project_target="/tmp/fake-proj", deadline=None
            )
            self.assertEqual((outcome, reply, err), ("completed", "Run 4 final answer", ""))

            t3_client.run_t3 = fake_bg_then_human_run6
            outcome, reply, err = t3_client.poll_thread_until_done(
                tid, run4, project_target="/tmp/fake-proj", deadline=None
            )
            self.assertEqual((outcome, reply, err), ("completed", "Run 5 completed answer", ""))

            t3_client.run_t3 = fake_empty_msgs
            outcome, reply, err = t3_client.poll_thread_until_done(
                tid, run4, project_target="/tmp/fake-proj", deadline=None
            )
            self.assertEqual((outcome, reply, err), ("completed", "", ""))
        finally:
            t3_client.run_t3 = orig_run
            t3_client.POLL_INTERVAL_SECONDS = orig_interval


if __name__ == "__main__":
    unittest.main(verbosity=2)
