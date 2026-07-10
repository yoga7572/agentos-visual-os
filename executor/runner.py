from __future__ import annotations

import json
import fcntl
import os
import selectors
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from executor.config import ExecutorConfig
from executor.io import append_ndjson, atomic_write_json, utc_now
from server.redact import redact_json


MAX_STREAM_BYTES = 64 * 1024 * 1024
AUTH_STATUS_TTL_SECONDS = 30


def _claude_argv(claude_bin: str, goal_id: str, compiled_path: Path) -> list[str]:
    prompt = (
        "Run the compiled AgentOS workflow now and report every tool event. "
        f"Call Workflow with scriptPath={compiled_path}. "
        "Do not push, deploy, change global settings, install hooks, or bypass any gate. "
        "When the workflow pauses at a gate, stop and return the pause envelope."
    )
    return [
        claude_bin,
        "-p",
        "--verbose",
        "--output-format",
        "stream-json",
        "--include-partial-messages",
        "--permission-mode",
        "acceptEdits",
        "--name",
        f"agentos-{goal_id}",
        prompt,
    ]


def _project_stream_line(line: str, stream: str) -> dict[str, Any]:
    event: dict[str, Any] = {"ts": utc_now(), "stream": stream, "kind": "runtime_line"}
    try:
        loaded = json.loads(line)
    except json.JSONDecodeError:
        event["kind"] = "runtime_text"
        event["bytes"] = len(line.encode("utf-8"))
        return event
    if not isinstance(loaded, dict):
        return event
    event["event_type"] = str(loaded.get("type", "unknown"))[:80]
    if isinstance(loaded.get("subtype"), str):
        event["subtype"] = loaded["subtype"][:80]
    if isinstance(loaded.get("session_id"), str):
        event["session_id"] = loaded["session_id"][:120]
    message = loaded.get("message")
    if isinstance(message, dict) and isinstance(message.get("content"), list):
        tool_names = []
        for item in message["content"]:
            if isinstance(item, dict) and item.get("type") == "tool_use" and isinstance(item.get("name"), str):
                tool_names.append(item["name"][:120])
        if tool_names:
            event["tool_names"] = tool_names[:20]
        event["content_blocks"] = len(message["content"])
    if isinstance(loaded.get("is_error"), bool):
        event["is_error"] = loaded["is_error"]
    return redact_json(event)


class JobManager:
    def __init__(self, config: ExecutorConfig, store: Any) -> None:
        self.config = config
        self.store = store
        self._jobs: dict[str, subprocess.Popen[str]] = {}
        self._lock_fds: dict[str, int] = {}
        self._mutex = threading.Lock()
        self._auth_mutex = threading.Lock()
        self._auth_cache: dict[str, Any] | None = None
        self._auth_checked_at = 0.0

    def auto_status(self, *, force: bool = False) -> dict[str, Any]:
        enabled = self.config.auto_channel_enabled
        binary = shutil.which(self.config.claude_bin)
        config_dir = self.config.data_root / "runtime" / "claude-config"
        base = {
            "enabled": enabled,
            "binary_available": binary is not None,
            "config_dir_present": config_dir.is_dir(),
            "authenticated": False,
            "ready": False,
        }
        if not enabled:
            return {**base, "reason": "disabled"}
        if binary is None:
            return {**base, "reason": "claude_binary_missing"}
        if not config_dir.is_dir():
            return {**base, "reason": "isolated_config_missing"}

        with self._auth_mutex:
            now = time.monotonic()
            if not force and self._auth_cache is not None and now - self._auth_checked_at < AUTH_STATUS_TTL_SECONDS:
                return dict(self._auth_cache)
            env = os.environ.copy()
            env["CLAUDE_CONFIG_DIR"] = str(config_dir)
            try:
                completed = subprocess.run(
                    [binary, "auth", "status", "--json"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                payload = json.loads(completed.stdout) if completed.stdout.strip() else {}
                authenticated = completed.returncode == 0 and isinstance(payload, dict) and payload.get("loggedIn") is True
                result = {
                    **base,
                    "authenticated": authenticated,
                    "ready": authenticated,
                    "reason": "ready" if authenticated else "isolated_config_not_authenticated",
                }
            except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
                result = {**base, "reason": "auth_status_unavailable"}
            self._auth_cache = result
            self._auth_checked_at = now
            return dict(result)

    def _live_orphan(self) -> dict[str, Any] | None:
        for job_path in self.config.data_root.glob("goals/*/job.json"):
            try:
                job = json.loads(job_path.read_text(encoding="utf-8"))
                pid = job.get("pid")
                if job.get("state") == "running" and isinstance(pid, int) and pid > 0:
                    os.kill(pid, 0)
                    return {"goal_id": job.get("goal_id"), "pid": pid}
            except (OSError, ValueError, json.JSONDecodeError):
                continue
        return None

    def start(self, goal_id: str, *, compiled_path: Path, project_root: Path) -> dict[str, Any]:
        if not self.config.auto_channel_enabled:
            raise ValueError("auto channel is disabled; use the manual launch envelope")
        auto_status = self.auto_status(force=True)
        if not auto_status["ready"]:
            raise ValueError(f"auto channel unavailable: {auto_status['reason']}; authenticate the isolated Claude config first")
        with self._mutex:
            if goal_id in self._jobs and self._jobs[goal_id].poll() is None:
                raise ValueError("goal already has an active auto job")
            orphan = self._live_orphan()
            if orphan:
                raise ValueError(f"auto channel has a live orphaned job for {orphan.get('goal_id')}")
            lock_path = self.config.data_root / "locks" / "auto-channel.lock"
            lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                os.close(lock_fd)
                raise ValueError("auto channel is occupied by another goal") from exc
            argv = _claude_argv(self.config.claude_bin, goal_id, compiled_path)
            env = os.environ.copy()
            claude_config_dir = self.config.data_root / "runtime" / "claude-config"
            env["CLAUDE_CONFIG_DIR"] = str(claude_config_dir)
            process: subprocess.Popen[str] | None = None
            try:
                process = subprocess.Popen(
                    argv,
                    cwd=project_root,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                    start_new_session=True,
                )
                self._jobs[goal_id] = process
                self._lock_fds[goal_id] = lock_fd
                job = {"goal_id": goal_id, "pid": process.pid, "started_at": utc_now(), "channel": "auto-stream", "state": "running"}
                atomic_write_json(self.store.goal_dir(goal_id) / "job.json", job)
                # Publish RUNNING before the watcher can observe a fast CLI exit.
                self.store.set_state(
                    goal_id,
                    "RUNNING",
                    actor="human",
                    action="run.auto_started",
                    details=job,
                    force=True,
                )
                thread = threading.Thread(target=self._watch, args=(goal_id, process, job["started_at"]), daemon=True)
                thread.start()
                return job
            except Exception:
                self._jobs.pop(goal_id, None)
                self._lock_fds.pop(goal_id, None)
                if process is not None and process.poll() is None:
                    try:
                        os.killpg(process.pid, signal.SIGTERM)
                        process.wait(timeout=2)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
                os.close(lock_fd)
                raise

    def _watch(self, goal_id: str, process: subprocess.Popen[str], started_at: str) -> None:
        stream_path = self.store.goal_dir(goal_id) / "stream.ndjson"
        stream_capped = False
        selector = selectors.DefaultSelector()
        if process.stdout is not None:
            selector.register(process.stdout, selectors.EVENT_READ, "stdout")
        if process.stderr is not None:
            selector.register(process.stderr, selectors.EVENT_READ, "stderr")
        while selector.get_map():
            for key, _mask in selector.select(timeout=0.5):
                line = key.fileobj.readline()
                if line:
                    if not stream_capped and stream_path.exists() and stream_path.stat().st_size >= MAX_STREAM_BYTES:
                        append_ndjson(stream_path, {"ts": utc_now(), "kind": "stream_capped", "max_bytes": MAX_STREAM_BYTES})
                        stream_capped = True
                    if not stream_capped:
                        append_ndjson(stream_path, _project_stream_line(line, key.data))
                else:
                    selector.unregister(key.fileobj)
        return_code = process.wait()
        atomic_write_json(
            self.store.goal_dir(goal_id) / "job.json",
            {"goal_id": goal_id, "pid": process.pid, "started_at": started_at, "ended_at": utc_now(), "channel": "auto-stream", "state": "exited", "return_code": return_code},
        )
        runtime = self.store.runtime_projection(goal_id)
        effective = (runtime or {}).get("effective_state")
        platform_state = self.store.get(goal_id).get("state")
        if platform_state == "STOP_REQUESTED":
            final_state = "STOPPED"
        elif effective in {"COMPLETED", "PAUSED_AT_GATE", "PAUSED_QUOTA", "CRASHED", "FAILED"}:
            final_state = effective
        elif return_code == 0:
            final_state = "PROCESS_EXITED_UNVERIFIED"
        else:
            final_state = "CRASHED"
        try:
            self.store.set_state(
                goal_id,
                final_state,
                actor="system",
                action="auto.process_exited",
                result="ok" if return_code == 0 else "error",
                details={"return_code": return_code, "durable_effective_state": effective},
                force=True,
            )
        finally:
            with self._mutex:
                lock_fd = self._lock_fds.pop(goal_id, None)
                if lock_fd is not None:
                    os.close(lock_fd)
                self._jobs.pop(goal_id, None)

    def control(self, goal_id: str, action: str) -> bool:
        with self._mutex:
            process = self._jobs.get(goal_id)
            if process is None or process.poll() is not None:
                return False
            if action == "pause":
                os.killpg(process.pid, signal.SIGSTOP)
            elif action == "resume":
                os.killpg(process.pid, signal.SIGCONT)
            elif action == "stop":
                os.killpg(process.pid, signal.SIGCONT)
                os.killpg(process.pid, signal.SIGTERM)
            else:
                raise ValueError("unsupported control action")
            return True

    def status(self, goal_id: str) -> dict[str, Any] | None:
        with self._mutex:
            process = self._jobs.get(goal_id)
            if process is None:
                return None
            return {"pid": process.pid, "alive": process.poll() is None, "return_code": process.poll()}
