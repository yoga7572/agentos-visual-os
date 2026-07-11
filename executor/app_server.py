from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from executor.process_env import isolated_process_env


ApprovalHandler = Callable[[str, dict[str, Any]], str]
EventHandler = Callable[[dict[str, Any]], None]
ProcessHandler = Callable[[subprocess.Popen[str]], None]
APPROVAL_METHODS = {
    "item/commandExecution/requestApproval",
    "item/fileChange/requestApproval",
}


@dataclass
class AppServerResult:
    ok: bool
    thread_id: str | None
    turn_id: str | None
    final_text: str
    return_code: int
    error_class: str | None = None
    error_message: str | None = None


class CodexAppServer:
    """Small v2 JSON-RPC client; app-server owns the interactive approval seam."""

    def __init__(
        self,
        codex_bin: str,
        *,
        project_root: Path,
        run_root: Path,
        sandbox: str,
        model: str | None = None,
        environment: dict[str, str] | None = None,
    ) -> None:
        self.codex_bin = codex_bin
        self.project_root = project_root
        self.run_root = run_root
        self.sandbox = sandbox
        self.model = model
        self.environment = dict(environment) if environment is not None else isolated_process_env()

    @staticmethod
    def _send(process: subprocess.Popen[str], value: dict[str, Any]) -> None:
        if process.stdin is None:
            raise OSError("codex app-server stdin is unavailable")
        process.stdin.write(json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n")
        process.stdin.flush()

    def run_turn(
        self,
        prompt: str,
        *,
        timeout_s: int,
        approval_handler: ApprovalHandler,
        event_handler: EventHandler,
        resume_thread_id: str | None = None,
        process_handler: ProcessHandler | None = None,
    ) -> AppServerResult:
        process = subprocess.Popen(
            [self.codex_bin, "app-server", "--stdio"],
            cwd=self.project_root,
            env=self.environment,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        if process_handler is not None:
            process_handler(process)
        lines: queue.Queue[tuple[str, str | None]] = queue.Queue()

        def read_lines(stream: Any, name: str) -> None:
            try:
                for line in stream:
                    lines.put((name, line))
            finally:
                lines.put((name, None))

        open_streams = 0
        for stream, name in ((process.stdout, "stdout"), (process.stderr, "stderr")):
            if stream is not None:
                open_streams += 1
                threading.Thread(target=read_lines, args=(stream, name), daemon=True).start()
        thread_id = resume_thread_id
        turn_id: str | None = None
        text_parts: list[str] = []
        completed = False
        failed = False
        last_error_message: str | None = None
        request_id = 1
        deadline = time.monotonic() + timeout_s
        try:
            self._send(process, {"id": request_id, "method": "initialize", "params": {"clientInfo": {"name": "agentos", "version": "1.0.0"}, "capabilities": {"experimentalApi": True}}})
            phase = "initialize"
            while open_streams and time.monotonic() <= deadline:
                try:
                    stream_name, line = lines.get(timeout=0.25)
                except queue.Empty:
                    continue
                if line is None:
                    open_streams -= 1
                    continue
                if stream_name == "stderr":
                        event_handler({"kind": "codex_app_server_stderr", "bytes": len(line.encode("utf-8"))})
                        continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    event_handler({"kind": "codex_app_server_text", "bytes": len(line.encode("utf-8"))})
                    continue
                if not isinstance(message, dict):
                    continue
                method = message.get("method")
                params = message.get("params") if isinstance(message.get("params"), dict) else {}
                if "id" in message and isinstance(method, str):
                    if method not in APPROVAL_METHODS:
                        self._send(process, {"id": message["id"], "error": {"code": -32601, "message": "AgentOS client does not implement this server request"}})
                        event_handler({"kind": "codex_server_request_rejected", "event_type": method})
                        continue
                    decision = approval_handler(method, params)
                    self._send(process, {"id": message["id"], "result": {"decision": decision}})
                    event_handler({"kind": "codex_approval_resolved", "event_type": method, "decision": decision})
                    continue
                if message.get("id") == request_id:
                    if "error" in message:
                        failed = True
                        completed = True
                        event_handler({"kind": "codex_app_server_error", "event_type": phase})
                        break
                    result = message.get("result") if isinstance(message.get("result"), dict) else {}
                    if phase == "initialize":
                        request_id += 1
                        if thread_id:
                            phase = "thread_resume"
                            self._send(process, {"id": request_id, "method": "thread/resume", "params": {"threadId": thread_id, "approvalPolicy": "on-request", "approvalsReviewer": "user"}})
                        else:
                            phase = "thread_start"
                            params = {"cwd": str(self.project_root), "runtimeWorkspaceRoots": [str(self.run_root)], "approvalPolicy": "on-request", "approvalsReviewer": "user", "sandbox": self.sandbox, "ephemeral": False}
                            if self.model:
                                params["model"] = self.model
                            self._send(process, {"id": request_id, "method": "thread/start", "params": params})
                    elif phase in {"thread_start", "thread_resume"}:
                        thread = result.get("thread") if isinstance(result.get("thread"), dict) else {}
                        thread_id = str(thread.get("id") or thread_id or "") or None
                        if not thread_id:
                            failed = True
                            completed = True
                            break
                        request_id += 1
                        phase = "turn_start"
                        self._send(process, {"id": request_id, "method": "turn/start", "params": {"threadId": thread_id, "cwd": str(self.project_root), "approvalPolicy": "on-request", "approvalsReviewer": "user", "input": [{"type": "text", "text": prompt}]}})
                    elif phase == "turn_start":
                        turn = result.get("turn") if isinstance(result.get("turn"), dict) else {}
                        turn_id = str(turn.get("id") or "") or None
                        phase = "running"
                    continue
                if isinstance(method, str):
                    projected = {"kind": "codex_app_server", "event_type": method}
                    if isinstance(params.get("threadId"), str):
                        projected["thread_id"] = params["threadId"]
                        thread_id = params["threadId"]
                    if isinstance(params.get("turnId"), str):
                        projected["turn_id"] = params["turnId"]
                        turn_id = params["turnId"]
                    if method == "item/agentMessage/delta" and isinstance(params.get("delta"), str):
                        text_parts.append(params["delta"])
                        projected["text_bytes"] = len(params["delta"].encode("utf-8"))
                        projected["text_preview"] = params["delta"][:500]
                    if method == "turn/completed":
                        turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
                        projected["turn_status"] = str(turn.get("status", "unknown"))[:80]
                        error = turn.get("error") if isinstance(turn.get("error"), dict) else {}
                        if error:
                            projected["error_type"] = str(error.get("errorType") or error.get("type") or "unknown")[:120]
                            projected["error_message"] = str(error.get("message") or "")[:500]
                            last_error_message = projected["error_message"]
                        failed = str(turn.get("status", "completed")) not in {"completed", "done"}
                        completed = True
                    elif method == "error":
                        error = params.get("error") if isinstance(params.get("error"), dict) else params
                        projected["error_type"] = str(error.get("errorType") or error.get("type") or "unknown")[:120]
                        projected["error_message"] = str(error.get("message") or "")[:500]
                        last_error_message = projected["error_message"]
                    event_handler(projected)
                if completed:
                    break
            if not completed and time.monotonic() > deadline:
                return AppServerResult(False, thread_id, turn_id, "".join(text_parts), -1, "timeout", last_error_message)
            return AppServerResult(
                not failed and bool("".join(text_parts).strip()),
                thread_id,
                turn_id,
                "".join(text_parts),
                0 if not failed else 1,
                None if not failed else "codex_turn_failed",
                last_error_message,
            )
        finally:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                    process.wait(timeout=3)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except OSError:
                        pass
