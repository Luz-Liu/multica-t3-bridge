"""Loopback HTTP server for Antigravity PreInvocation (steer) & Stop (completion push) hooks."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Optional

from . import config, env_bridge


def steer_enabled() -> bool:
    raw = os.environ.get("T3_BRIDGE_STEER", "1").strip().lower()
    return raw not in ("0", "false", "off", "no")


def publish_steer_state(
    thread_id: str,
    proxy_url: str,
    proxy_token: str,
    *,
    tracked_files: Optional[list[Path]] = None,
) -> Optional[Path]:
    if not thread_id or not proxy_url or not proxy_token:
        return None
    env_bridge.ensure_private_dir(config.STATE_ROOT)
    env_bridge.ensure_private_dir(config.STEER_STATE_DIR)
    tid_hash = hashlib.sha256(thread_id.encode("utf-8")).hexdigest()
    target = config.STEER_STATE_DIR / f"thread-{tid_hash}.json"
    payload = json.dumps(
        {
            "pid": os.getpid(),
            "thread_id": thread_id,
            "proxy_url": proxy_url,
            "proxy_token": proxy_token,
        },
        ensure_ascii=False,
    )
    env_bridge.write_private_json(target, payload)
    if tracked_files is not None and target not in tracked_files:
        tracked_files.append(target)
    return target


def ensure_t3_steer_hook(project_target: str, task_workdir: str) -> bool:
    """Install PreInvocation + Stop hooks in T3's project dir (never in Multica's workdir).

    Returns True if `.agents/hooks.json` has both hooks registered.
    """
    if not config.is_path_like(project_target) or not config.STEER_HOOK_BIN.is_file():
        return False
    if os.path.realpath(project_target) == os.path.realpath(task_workdir):
        return False

    hooks_path = Path(project_target) / ".agents" / "hooks.json"
    hook_cmd = str(config.STEER_HOOK_BIN)
    entry = {"type": "command", "command": hook_cmd, "timeout": 10}

    try:
        data: dict = {}
        if hooks_path.is_file():
            loaded = json.loads(hooks_path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                return False
            data = loaded

        hooks_section = data.setdefault("hooks", {})
        if not isinstance(hooks_section, dict):
            return False

        changed = False
        for event_name in ("PreInvocation", "Stop"):
            handlers = hooks_section.setdefault(event_name, [])
            if not isinstance(handlers, list):
                return False
            if not any(
                isinstance(x, dict) and x.get("command") == hook_cmd
                for x in handlers
            ):
                handlers.append(dict(entry))
                changed = True

        if changed or not hooks_path.is_file():
            hooks_path.parent.mkdir(parents=True, exist_ok=True)
            hooks_path.write_text(
                json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        return True
    except (OSError, json.JSONDecodeError):
        return False


class SteerProxyServer:
    """Loopback HTTP server handling:
    - POST /hook : Antigravity PreInvocation (mid-turn steering + hook liveness proof)
    - POST /stop : Antigravity Stop (instant event-driven completion push)
    """

    def __init__(
        self,
        *,
        daemon_url: str = "",
        daemon_token: str = "",
        app_data_dir: Optional[Path] = None,
        stream_json: bool = False,
        on_user_input_step: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.daemon_url = daemon_url
        self.daemon_token = daemon_token
        self.app_data_dir = app_data_dir
        self.stream_json = stream_json
        self._on_user_input_step = on_user_input_step
        self.proxy_token = secrets.token_hex(32)
        self._lock = threading.Lock()
        self._thread_id: str = ""
        self._locked_acp_conv_id: Optional[str] = None
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.url: str = ""

        # Event-driven push state (read by poll_thread_until_done).
        self.stop_event = threading.Event()
        self._hook_confirmed = False
        self._last_stop_fully_idle: Optional[bool] = None
        self._bg_stop_count = 0

    @property
    def hook_confirmed(self) -> bool:
        with self._lock:
            return self._hook_confirmed

    @property
    def last_stop_fully_idle(self) -> Optional[bool]:
        with self._lock:
            return self._last_stop_fully_idle

    def consume_bg_stops(self) -> int:
        """Return and reset the count of parent Stop(fullyIdle=False) events since last check."""
        with self._lock:
            count = self._bg_stop_count
            self._bg_stop_count = 0
            return count

    def start(self) -> None:
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _format: str, *_args: object) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                if self.path not in ("/hook", "/stop"):
                    self.send_response(404)
                    self.end_headers()
                    return
                auth = self.headers.get("Authorization", "")
                expected = f"Bearer {proxy.proxy_token}"
                if not hmac.compare_digest(auth, expected):
                    self.send_response(401)
                    self.end_headers()
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    length = 0
                if length <= 0 or length > 64 * 1024:
                    self.send_response(400)
                    self.end_headers()
                    return
                raw = self.rfile.read(length)
                try:
                    req_obj = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self.send_response(400)
                    self.end_headers()
                    return
                payload = req_obj if isinstance(req_obj, dict) else {}
                if self.path == "/stop":
                    reply = proxy.handle_stop(payload)
                else:
                    reply = proxy.handle_hook(payload)
                body = json.dumps(reply, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{port}/hook"
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="multica-t3-steer-proxy",
            daemon=True,
        )
        self._thread.start()

    def set_thread_id(self, thread_id: str) -> None:
        with self._lock:
            self._thread_id = thread_id

    def _write_transcript_receipt(self, thread_id: str, messages: list[str]) -> None:
        if self.app_data_dir is None:
            return
        transcript_path = (
            self.app_data_dir
            / "brain"
            / thread_id
            / ".system_generated"
            / "logs"
            / "transcript.jsonl"
        )
        transcript_path.parent.mkdir(parents=True, exist_ok=True)
        with open(transcript_path, "a", encoding="utf-8") as fh:
            for msg in messages:
                fh.write(
                    json.dumps({"type": "USER_INPUT", "content": msg}, ensure_ascii=False)
                    + "\n"
                )
            fh.flush()
            os.fsync(fh.fileno())

    def handle_stop(self, req_obj: dict) -> dict:
        acp_conv_id = str(req_obj.get("conversationId") or "").strip()
        if not acp_conv_id:
            return {}

        fully_idle = req_obj.get("fullyIdle")
        with self._lock:
            if not self._thread_id:
                return {}
            if self._locked_acp_conv_id is None:
                self._locked_acp_conv_id = acp_conv_id
            elif self._locked_acp_conv_id != acp_conv_id:
                # Subagent stopping inside the same T3 thread: do not wake parent.
                return {}
            self._hook_confirmed = True
            self._last_stop_fully_idle = (
                fully_idle if isinstance(fully_idle, bool) else None
            )
            if fully_idle is False:
                self._bg_stop_count += 1

        # Only wake immediately when all background tasks are done (`fullyIdle` is not False).
        if fully_idle is not False:
            self.stop_event.set()
        return {}

    def handle_hook(self, req_obj: dict) -> dict:
        acp_conv_id = str(req_obj.get("conversationId") or "").strip()
        if not acp_conv_id:
            return {}

        with self._lock:
            thread_id = self._thread_id
            if not thread_id:
                return {}
            if self._locked_acp_conv_id is None:
                self._locked_acp_conv_id = acp_conv_id
            elif self._locked_acp_conv_id != acp_conv_id:
                # Subagent conversation inside the same T3 thread: do not steal parent steer.
                return {}
            self._hook_confirmed = True

        if not self.daemon_url or not self.daemon_token:
            return {}

        forward_body = json.dumps({"conversationId": thread_id}).encode("utf-8")
        req = urllib.request.Request(
            self.daemon_url,
            data=forward_body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.daemon_token}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                if resp.status != 200:
                    return {}
                raw_reply = resp.read(1024 * 1024).decode("utf-8")
        except (urllib.error.URLError, TimeoutError, OSError, UnicodeDecodeError):
            return {}

        try:
            reply_obj = json.loads(raw_reply)
        except json.JSONDecodeError:
            return {}
        if not isinstance(reply_obj, dict):
            return {}

        inject_steps = reply_obj.get("injectSteps")
        if isinstance(inject_steps, list) and inject_steps:
            user_messages = [
                str(step.get("userMessage"))
                for step in inject_steps
                if isinstance(step, dict)
                and isinstance(step.get("userMessage"), str)
                and step.get("userMessage")
            ]
            if user_messages:
                try:
                    self._write_transcript_receipt(thread_id, user_messages)
                except OSError:
                    pass
                if self.stream_json and self._on_user_input_step is not None:
                    self._on_user_input_step(thread_id)
        return reply_obj

    def close(self) -> None:
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
