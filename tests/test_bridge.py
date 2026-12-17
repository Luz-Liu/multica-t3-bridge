#!/usr/bin/env python3
"""Automated unit and integration tests for multica-t3-bridge."""

from __future__ import annotations

import hashlib
import http.server
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def load_script_module(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class BridgeTestSuite(unittest.TestCase):
    def test_no_hardcoded_user_paths_or_secrets(self) -> None:
        forbidden = [
            (r"/Users/[a-zA-Z0-9._-]+", "hardcoded /Users/<name> path"),
            (r"(?:gho_|ghp_|xox[bp]-)[A-Za-z0-9_-]{8,}", "hardcoded auth token"),
        ]
        files = [
            REPO_ROOT / "bin" / "multica-t3-bridge",
            REPO_ROOT / "bin" / "multica-t3-env-hook",
            REPO_ROOT / "bin" / "multica-t3-steer-hook",
            REPO_ROOT / "bin" / "multica",
            REPO_ROOT / "shell" / "env.zsh",
            REPO_ROOT / "install.sh",
            REPO_ROOT / "uninstall.sh",
        ]
        for fp in files:
            txt = fp.read_text(encoding="utf-8")
            for pat, desc in forbidden:
                m = re.search(pat, txt, re.IGNORECASE)
                self.assertIsNone(m, f"Found {desc} ({m.group(0) if m else ''}) in {fp.name}")

    def test_bridge_version_and_models(self) -> None:
        bridge = str(REPO_ROOT / "bin" / "multica-t3-bridge")
        r_ver = subprocess.run([bridge, "--version"], text=True, capture_output=True, check=True)
        self.assertRegex(r_ver.stdout.strip(), r"^\d+\.\d+\.\d+$")

        r_mod = subprocess.run([bridge, "models"], text=True, capture_output=True, check=True)
        self.assertIn("gemini-4-neon\t", r_mod.stdout)

    def test_generic_bot_slug_and_tasks_gating(self) -> None:
        mod = load_script_module("bridge_mod", REPO_ROOT / "bin" / "multica-t3-bridge")
        old_env = os.environ.copy()
        try:
            os.environ.pop("BOT_MEMORY_AGENT", None)
            os.environ.pop("T3_BRIDGE_BOT_TASKS_AGENTS", None)
            self.assertEqual(mod.resolve_bot_memory_agent("/tmp/projects/multica-alice"), "alice")
            self.assertEqual(mod.resolve_bot_memory_agent("/tmp/projects/multica-bot_2"), "bot_2")
            self.assertEqual(mod.resolve_bot_memory_agent("/tmp/projects/multica"), "")
            self.assertEqual(mod.resolve_bot_memory_agent("/tmp/projects/multica-shared"), "")

            os.environ["BOT_MEMORY_AGENT"] = "custom-bot"
            self.assertEqual(mod.resolve_bot_memory_agent("/tmp/projects/multica"), "custom-bot")

            os.environ["T3_BRIDGE_BOT_TASKS_AGENTS"] = "alice,bob"
            self.assertTrue(mod._bot_tasks_enabled_for("alice"))
            self.assertFalse(mod._bot_tasks_enabled_for("charlie"))

            os.environ["T3_BRIDGE_BOT_TASKS_AGENTS"] = "*"
            self.assertTrue(mod._bot_tasks_enabled_for("charlie"))

            os.environ["T3_BRIDGE_BOT_TASKS_AGENTS"] = "off"
            self.assertFalse(mod._bot_tasks_enabled_for("alice"))
        finally:
            os.environ.clear()
            os.environ.update(old_env)

    def test_env_hook_and_multica_shim_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_dir = tmp / "state"
            env_dir = state_dir / "env"
            env_dir.mkdir(parents=True)

            thread_id = "mcp:test-thread-123"
            tid_hash = hashlib.sha256(thread_id.encode("utf-8")).hexdigest()
            env_file = env_dir / f"thread-{tid_hash}.json"
            env_file.write_text(
                json.dumps(
                    {
                        "pid": os.getpid(),
                        "thread_id": thread_id,
                        "env": {
                            "MULTICA_TOKEN": "mat_test_token_123",
                            "MULTICA_ISSUE_ID": "11111111-2222-3333-4444-555555555555",
                            "CUSTOM_VAR": "hello world",
                        },
                    }
                ),
                encoding="utf-8",
            )
            os.chmod(env_file, 0o600)

            # 1. env-hook resolves valid 0600 file
            env = os.environ.copy()
            env["MULTICA_T3_BRIDGE_STATE_DIR"] = str(state_dir)
            env["T3CODE_THREAD_ID"] = thread_id
            r = subprocess.run(
                [str(REPO_ROOT / "bin" / "multica-t3-env-hook")],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertIn("export MULTICA_TOKEN=mat_test_token_123", r.stdout)
            self.assertIn("export CUSTOM_VAR='hello world'", r.stdout)

            # 2. env-hook rejects group/world readable file
            os.chmod(env_file, 0o644)
            r_bad = subprocess.run(
                [str(REPO_ROOT / "bin" / "multica-t3-env-hook")],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertEqual(r_bad.stdout.strip(), "")
            os.chmod(env_file, 0o600)

            # 3. multica shim restores MULTICA_* and execs real multica
            fake_real_dir = tmp / "realbin"
            fake_real_dir.mkdir()
            fake_real = fake_real_dir / "multica"
            fake_real.write_text(
                "#!/bin/sh\necho \"TOKEN=$MULTICA_TOKEN ISSUE=$MULTICA_ISSUE_ID ARGS=$*\"\n",
                encoding="utf-8",
            )
            os.chmod(fake_real, 0o755)

            shim_env = env.copy()
            shim_env.pop("MULTICA_TOKEN", None)
            shim_env["PATH"] = f"{REPO_ROOT / 'bin'}{os.pathsep}{fake_real_dir}{os.pathsep}{env.get('PATH', '')}"
            r_shim = subprocess.run(
                [str(REPO_ROOT / "bin" / "multica"), "issue", "get", "abc"],
                env=shim_env,
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertIn("TOKEN=mat_test_token_123", r_shim.stdout)
            self.assertIn("ARGS=issue get abc", r_shim.stdout)

    def test_steer_hook_proxy_roundtrip(self) -> None:
        received = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                received["auth"] = self.headers.get("Authorization")
                received["body"] = json.loads(self.rfile.read(length).decode("utf-8"))
                payload = json.dumps({"userMessage": "steer ok"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, fmt, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                state_dir = Path(td) / "state"
                steer_dir = state_dir / "steer"
                steer_dir.mkdir(parents=True)
                thread_id = "mcp:steer-test"
                tid_hash = hashlib.sha256(thread_id.encode("utf-8")).hexdigest()
                sf = steer_dir / f"thread-{tid_hash}.json"
                sf.write_text(
                    json.dumps(
                        {
                            "pid": os.getpid(),
                            "thread_id": thread_id,
                            "proxy_url": f"http://127.0.0.1:{port}/hook",
                            "proxy_token": "tok-abc",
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
                    input=json.dumps({"conversationId": "conv-1"}),
                    env=env,
                    text=True,
                    capture_output=True,
                    check=True,
                )
                self.assertEqual(json.loads(r.stdout.strip()), {"userMessage": "steer ok"})
                self.assertEqual(received["auth"], "Bearer tok-abc")
                self.assertEqual(received["body"], {"conversationId": "conv-1", "threadId": thread_id})
        finally:
            server.shutdown()
            server.server_close()

    def test_env_zsh_nounset_and_install_uninstall_migration(self) -> None:
        if not shutil.which("zsh"):
            self.skipTest("zsh not installed")

        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td) / "home"
            fake_home.mkdir()
            # Pre-populate a legacy inline ~/.zshenv + fake project + fake real multica
            zshenv = fake_home / ".zshenv"
            zshenv.write_text(
                '. "$HOME/.cargo/env"\n'
                '_multica_t3_load_env() {\n'
                '  [[ -n "$_MULTICA_T3_ENV_LOADED" ]] && return 0\n'
                '}\n'
                '_multica_t3_load_env\n'
                'typeset -ga chpwd_functions\n'
                'if (( ${chpwd_functions[(Ie)_multica_t3_load_env]} == 0 )); then\n'
                '  chpwd_functions+=(_multica_t3_load_env)\n'
                'fi\n'
                'export KEEP_ME=1\n',
                encoding="utf-8",
            )
            proj = fake_home / ".t3" / "projects" / "multica-demo"
            proj.mkdir(parents=True)
            realbin = Path(td) / "realbin"
            realbin.mkdir()
            (realbin / "multica").write_text("#!/bin/sh\necho 0.99.0\n", encoding="utf-8")
            os.chmod(realbin / "multica", 0o755)

            env = os.environ.copy()
            env["HOME"] = str(fake_home)
            env["PATH"] = f"{fake_home / '.local/bin'}{os.pathsep}{realbin}{os.pathsep}{env.get('PATH', '')}"

            # Install
            r = subprocess.run(
                [str(REPO_ROOT / "install.sh"), "--link", "--skip-doctor"],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertIn("Installed multica shim", r.stdout)

            # Verify ~/.zshenv migration preserved existing lines and replaced inline hook with 1-line source
            new_zshenv = zshenv.read_text(encoding="utf-8")
            self.assertIn('. "$HOME/.cargo/env"', new_zshenv)
            self.assertIn("export KEEP_ME=1", new_zshenv)
            self.assertNotIn("_multica_t3_load_env()", new_zshenv)
            self.assertIn("multica-t3-bridge/shell/env.zsh", new_zshenv)

            # Verify hooks.json registered
            hooks = json.loads((proj / ".agents" / "hooks.json").read_text(encoding="utf-8"))
            self.assertEqual(
                hooks["hooks"]["PreInvocation"][0]["command"],
                str(fake_home / ".local/bin/multica-t3-steer-hook"),
            )

            # Verify `zsh -u` sourcing works cleanly on cd and startup
            rz = subprocess.run(
                [
                    "zsh",
                    "-f",
                    "-u",
                    "-c",
                    f'source "{fake_home}/.local/share/multica-t3-bridge/shell/env.zsh" && cd /tmp && echo OK',
                ],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertIn("OK", rz.stdout)

            # Uninstall and verify clean restoration
            subprocess.run(
                [str(REPO_ROOT / "uninstall.sh")],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )
            after_zshenv = zshenv.read_text(encoding="utf-8")
            self.assertIn("export KEEP_ME=1", after_zshenv)
            self.assertNotIn("multica-t3-bridge", after_zshenv)
            self.assertFalse((fake_home / ".local/bin/multica-t3-bridge").exists())
            self.assertFalse((fake_home / ".local/bin/multica").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
