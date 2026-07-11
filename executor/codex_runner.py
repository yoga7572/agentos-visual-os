from __future__ import annotations

import concurrent.futures
import fcntl
import hashlib
import json
import os
import re
import selectors
import shutil
import signal
import socket
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from executor.app_server import CodexAppServer
from executor.config import ExecutorConfig
from executor.dispatcher import BindingRegistry, event_envelope
from executor.document_archive import render_document_archive_report, run_document_archive_move
from executor.durable import mutate_durable
from executor.io import append_ndjson, atomic_write_bytes, atomic_write_json, locked, read_json, sha256_file, utc_now
from executor.process_env import isolated_process_env
from executor.reaper import process_birth_marker, process_identity
from server.redact import redact_json, redact_string


MAX_STREAM_BYTES = 64 * 1024 * 1024
MAX_ARTIFACT_BYTES = 4 * 1024 * 1024
AUTH_STATUS_TTL_SECONDS = 30
SAFE_SANDBOXES = {"read-only", "workspace-write"}
USAGE_KEYS = {"input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens"}


def _codex_argv(
    codex_bin: str,
    *,
    sandbox: str,
    project_root: Path,
    run_root: Path,
    output_path: Path,
    schema_path: Path | None = None,
    model: str | None = None,
) -> list[str]:
    argv = [
        codex_bin,
        "-a",
        "never",
        "exec",
        "--json",
        "--ephemeral",
        "-s",
        sandbox,
        "-C",
        str(project_root),
        "--add-dir",
        str(run_root),
        "-o",
        str(output_path),
    ]
    if model:
        argv.extend(["--model", model])
    if schema_path is not None:
        argv.extend(["--output-schema", str(schema_path)])
    # Reading the prompt from stdin keeps goal text out of the process list.
    argv.append("-")
    return argv


def _project_codex_stream_line(line: str, stream: str, node_id: str) -> dict[str, Any]:
    event: dict[str, Any] = {
        "ts": utc_now(),
        "stream": stream,
        "kind": "codex_runtime",
        "provider": "codex",
        "node_id": node_id,
    }
    if stream != "stdout":
        event["kind"] = "codex_stderr"
        event["bytes"] = len(line.encode("utf-8"))
        return event
    try:
        loaded = json.loads(line)
    except json.JSONDecodeError:
        event["kind"] = "codex_text"
        event["bytes"] = len(line.encode("utf-8"))
        return event
    if not isinstance(loaded, dict):
        return event
    event["event_type"] = str(loaded.get("type", "unknown"))[:80]
    if isinstance(loaded.get("thread_id"), str):
        event["thread_id"] = loaded["thread_id"][:160]
    item = loaded.get("item")
    if isinstance(item, dict):
        if isinstance(item.get("id"), str):
            event["item_id"] = item["id"][:160]
        if isinstance(item.get("type"), str):
            event["item_type"] = item["type"][:80]
        if isinstance(item.get("status"), str):
            event["item_status"] = item["status"][:80]
    usage = loaded.get("usage")
    if isinstance(usage, dict):
        projected_usage = {
            key: value
            for key, value in usage.items()
            if key in USAGE_KEYS and isinstance(value, int) and value >= 0
        }
        if projected_usage:
            event["usage"] = projected_usage
    return redact_json(event)


def _claude_node_argv(claude_bin: str, node: dict[str, Any], run_root: Path, *, read_only: bool) -> list[str]:
    agent = node.get("agent") if isinstance(node.get("agent"), dict) else {}
    argv = [
        claude_bin,
        "-p",
        "--verbose",
        "--output-format",
        "stream-json",
        "--include-partial-messages",
        "--permission-mode",
        "dontAsk" if read_only else "acceptEdits",
        "--name",
        f"agentos-{str(node.get('id', 'node'))[:48]}",
        "--add-dir",
        str(run_root),
    ]
    model = agent.get("model")
    if model in {"haiku", "sonnet", "opus", "fable"}:
        argv.extend(["--model", str(model)])
    effort = agent.get("effort")
    if effort in {"low", "medium", "high", "xhigh", "max"}:
        argv.extend(["--effort", str(effort)])
    if read_only:
        argv.extend(["--tools", "Read,Glob,Grep,WebSearch,WebFetch"])
    return argv


def _node_is_read_only(node: dict[str, Any]) -> bool:
    brief = node.get("brief") if isinstance(node.get("brief"), dict) else {}
    constraints = brief.get("constraints") if isinstance(brief.get("constraints"), list) else []
    return any(
        isinstance(item, str) and ("never edit source files" in item.lower() or "只读" in item)
        for item in constraints
    )


def _last_json_object(text: str) -> dict[str, Any] | None:
    decoder = json.JSONDecoder()
    candidate: dict[str, Any] | None = None
    offset = 0
    while True:
        start = text.find("{", offset)
        if start < 0:
            return candidate
        try:
            value, consumed = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            offset = start + 1
            continue
        if isinstance(value, dict):
            candidate = value
        offset = start + max(consumed, 1)


def _project_claude_stream_line(line: str, stream: str, node_id: str) -> tuple[dict[str, Any], str | None]:
    event: dict[str, Any] = {
        "ts": utc_now(),
        "stream": stream,
        "kind": "claude_runtime",
        "provider": "claude",
        "node_id": node_id,
    }
    if stream != "stdout":
        event["kind"] = "claude_stderr"
        event["bytes"] = len(line.encode("utf-8"))
        return event, None
    try:
        loaded = json.loads(line)
    except json.JSONDecodeError:
        event["kind"] = "claude_text"
        event["bytes"] = len(line.encode("utf-8"))
        return event, None
    if not isinstance(loaded, dict):
        return event, None
    event["event_type"] = str(loaded.get("type", "unknown"))[:80]
    if isinstance(loaded.get("subtype"), str):
        event["subtype"] = loaded["subtype"][:80]
    if isinstance(loaded.get("is_error"), bool):
        event["is_error"] = loaded["is_error"]
    if isinstance(loaded.get("terminal_reason"), str):
        event["terminal_reason"] = loaded["terminal_reason"][:80]
    if isinstance(loaded.get("api_error_status"), (int, str)):
        event["api_error_status"] = loaded["api_error_status"]
    if isinstance(loaded.get("session_id"), str):
        event["session_id"] = loaded["session_id"][:160]
    message = loaded.get("message")
    if isinstance(message, dict) and isinstance(message.get("content"), list):
        tool_names = []
        previews = []
        for item in message["content"]:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "tool_use" and isinstance(item.get("name"), str):
                tool_names.append(item["name"][:120])
            if item.get("type") == "text" and isinstance(item.get("text"), str):
                preview = re.sub(r"\s+", " ", item["text"]).strip()
                if preview:
                    previews.append(preview[:500])
        if tool_names:
            event["tool_names"] = tool_names[:20]
        if previews:
            event["text_preview"] = redact_string(" ".join(previews)[:800])
    usage = loaded.get("usage")
    if isinstance(usage, dict):
        projected = {
            key: value
            for key, value in usage.items()
            if key in {"input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"}
            and isinstance(value, int)
            and value >= 0
        }
        if projected:
            event["usage"] = projected
    final_result = loaded.get("result") if loaded.get("type") == "result" else None
    if isinstance(final_result, str):
        event["result_bytes"] = len(final_result.encode("utf-8"))
    else:
        final_result = None
    return redact_json(event), final_result


def _strict_schema(value: Any) -> Any:
    if isinstance(value, list):
        return [_strict_schema(item) for item in value]
    if not isinstance(value, dict):
        return value
    result = {key: _strict_schema(item) for key, item in value.items()}
    if result.get("type") == "object" and isinstance(result.get("properties"), dict):
        result.setdefault("additionalProperties", False)
        result["required"] = list(result["properties"])
    return result


def _validate_json_schema(value: Any, schema: dict[str, Any], path: str = "$") -> None:
    expected = schema.get("type")
    type_checks = {
        "object": lambda item: isinstance(item, dict),
        "array": lambda item: isinstance(item, list),
        "string": lambda item: isinstance(item, str),
        "integer": lambda item: isinstance(item, int) and not isinstance(item, bool),
        "number": lambda item: isinstance(item, (int, float)) and not isinstance(item, bool),
        "boolean": lambda item: isinstance(item, bool),
        "null": lambda item: item is None,
    }
    if isinstance(expected, str) and expected in type_checks and not type_checks[expected](value):
        raise ValueError(f"JSON artifact schema type mismatch at {path}")
    if isinstance(schema.get("enum"), list) and value not in schema["enum"]:
        raise ValueError(f"JSON artifact enum mismatch at {path}")
    if isinstance(value, dict):
        required = schema.get("required") if isinstance(schema.get("required"), list) else []
        if any(key not in value for key in required):
            raise ValueError(f"JSON artifact missing required property at {path}")
        properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        for key, item in value.items():
            child_schema = properties.get(key)
            if isinstance(child_schema, dict):
                _validate_json_schema(item, child_schema, f"{path}.{key}")
            elif schema.get("additionalProperties") is False:
                raise ValueError(f"JSON artifact has an extra property at {path}")
            elif isinstance(schema.get("additionalProperties"), dict):
                _validate_json_schema(item, schema["additionalProperties"], f"{path}.{key}")
    if isinstance(value, list):
        if isinstance(schema.get("minItems"), int) and len(value) < schema["minItems"]:
            raise ValueError(f"JSON artifact has too few items at {path}")
        if isinstance(schema.get("maxItems"), int) and len(value) > schema["maxItems"]:
            raise ValueError(f"JSON artifact has too many items at {path}")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(value):
                _validate_json_schema(item, item_schema, f"{path}[{index}]")
    if isinstance(value, str):
        if isinstance(schema.get("minLength"), int) and len(value) < schema["minLength"]:
            raise ValueError(f"JSON artifact is too short at {path}")
        if isinstance(schema.get("maxLength"), int) and len(value) > schema["maxLength"]:
            raise ValueError(f"JSON artifact is too long at {path}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(schema.get("minimum"), (int, float)) and value < schema["minimum"]:
            raise ValueError(f"JSON artifact is below minimum at {path}")
        if isinstance(schema.get("maximum"), (int, float)) and value > schema["maximum"]:
            raise ValueError(f"JSON artifact is above maximum at {path}")


def _topological_layers(plan: dict[str, Any]) -> list[list[dict[str, Any]]]:
    nodes = plan.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        raise ValueError("approved plan has no nodes")
    by_id = {str(node.get("id")): node for node in nodes if isinstance(node, dict)}
    if len(by_id) != len(nodes):
        raise ValueError("approved plan has duplicate or invalid node ids")
    remaining = set(by_id)
    completed: set[str] = set()
    layers: list[list[dict[str, Any]]] = []
    while remaining:
        ready = []
        for node_id in sorted(remaining):
            deps = by_id[node_id].get("deps", [])
            if not isinstance(deps, list) or any(not isinstance(dep, str) or dep not in by_id for dep in deps):
                raise ValueError(f"node {node_id} has invalid dependencies")
            if set(deps).issubset(completed):
                ready.append(by_id[node_id])
        if not ready:
            raise ValueError("approved plan dependency graph contains a cycle")
        layers.append(ready)
        ids = {str(node["id"]) for node in ready}
        remaining -= ids
        completed |= ids
    return layers


def _artifact_info(path: Path) -> dict[str, Any]:
    stat = path.stat()
    return {
        "path": str(path),
        "exists": True,
        "size": stat.st_size,
        "sha256": sha256_file(path),
        "mtime": utc_now(),
    }


def _critic_verdict(path: Path, output_format: str) -> str | None:
    if output_format == "json":
        try:
            value = read_json(path, max_bytes=MAX_ARTIFACT_BYTES)
        except (OSError, ValueError):
            return None
        if isinstance(value, dict):
            for key in ("verdict", "status", "result"):
                candidate = value.get(key)
                if isinstance(candidate, str) and candidate.strip() in {"PASS", "FAIL"}:
                    return candidate.strip()
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")[:8192]
    except OSError:
        return None
    first_line = next((line.strip() for line in text.lstrip("\ufeff").splitlines() if line.strip()), "")
    match = re.fullmatch(r"(?:#{1,6}\s*)?(PASS|FAIL)", first_line)
    return match.group(1) if match else None


def gate_decision_approved(value: Any) -> bool:
    return str(value or "").strip().lower() in {"approve", "approved", "allow", "allowed", "proceed", "continue", "yes"}


class CodexJobManager:
    def __init__(self, config: ExecutorConfig, store: Any) -> None:
        self.config = config
        self.store = store
        self._threads: dict[str, threading.Thread] = {}
        self._processes: dict[str, dict[str, subprocess.Popen[str]]] = {}
        self._identities: dict[str, dict[str, dict[str, Any]]] = {}
        self._lock_fds: dict[str, int] = {}
        self._paused: set[str] = set()
        self._stop_requested: set[str] = set()
        self._event_seq: dict[tuple[str, str], int] = {}
        self._mutex = threading.RLock()
        self._auth_mutex = threading.Lock()
        self._auth_cache: dict[str, Any] | None = None
        self._auth_checked_at = 0.0
        self._claude_cache: dict[str, Any] | None = None
        self._claude_checked_at = 0.0
        self.bindings = BindingRegistry()
        self._completion_hook: Any = None

    def set_completion_hook(self, hook: Any) -> None:
        self._completion_hook = hook

    def _notify_completion(self, goal_id: str) -> None:
        if self._completion_hook is None:
            return
        try:
            self._completion_hook(goal_id)
        except Exception as exc:
            self.store.record_event(
                goal_id,
                actor="system",
                action="companion.memory_draft_failed",
                result="error",
                details={"error_class": exc.__class__.__name__},
            )

    def _codex_adapter(self) -> str:
        return self.config.codex_adapter or str(self.bindings.resolve("codex-runner")["adapter"])

    def channel_status(self, *, force: bool = False) -> dict[str, Any]:
        enabled = self.config.codex_channel_enabled
        binary = shutil.which(self.config.codex_bin)
        sandbox_ok = self.config.codex_sandbox in SAFE_SANDBOXES
        adapter = self._codex_adapter()
        adapter_ok = adapter in {"exec", "app-server"}
        base = {
            "enabled": enabled,
            "binary_available": binary is not None,
            "authenticated": False,
            "sandbox": self.config.codex_sandbox,
            "adapter": adapter,
            "ready": False,
        }
        if not enabled:
            return {**base, "reason": "disabled"}
        if binary is None:
            return {**base, "reason": "codex_binary_missing"}
        if not sandbox_ok:
            return {**base, "reason": "unsafe_sandbox_rejected"}
        if not adapter_ok:
            return {**base, "reason": "codex_adapter_invalid"}
        with self._auth_mutex:
            now = time.monotonic()
            if not force and self._auth_cache is not None and now - self._auth_checked_at < AUTH_STATUS_TTL_SECONDS:
                return dict(self._auth_cache)
            try:
                completed = subprocess.run(
                    [binary, "login", "status"],
                    env=self._codex_env(),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                )
                authenticated = completed.returncode == 0
                result = {
                    **base,
                    "authenticated": authenticated,
                    "ready": authenticated,
                    "reason": "ready" if authenticated else "codex_not_authenticated",
                }
            except (OSError, subprocess.TimeoutExpired):
                result = {**base, "reason": "auth_status_unavailable"}
            self._auth_cache = result
            self._auth_checked_at = now
            return dict(result)

    def _uses_reclaude(self) -> bool:
        return Path(self.config.claude_bin).name == "reclaude"

    def _claude_env(self) -> dict[str, str]:
        extra = {}
        if self._uses_reclaude():
            extra["NODE_EXTRA_CA_CERTS"] = str(self.config.reclaude_ca_path)
        return isolated_process_env(extra=extra)

    @staticmethod
    def _codex_env() -> dict[str, str]:
        return isolated_process_env()

    def _reclaude_runtime_status(self) -> dict[str, Any]:
        ca_path = self.config.reclaude_ca_path
        state_path = self.config.reclaude_state_path
        if ca_path.is_symlink() or not ca_path.is_file():
            return {"ready": False, "reason": "reclaude_ca_unavailable"}
        if state_path.is_symlink() or not state_path.is_file():
            return {"ready": False, "reason": "reclaude_state_unavailable"}
        try:
            state = read_json(state_path, max_bytes=256 * 1024)
        except (OSError, ValueError):
            return {"ready": False, "reason": "reclaude_state_unreadable"}
        daemon = state.get("daemon") if isinstance(state.get("daemon"), dict) else {}
        gateway = state.get("gateway") if isinstance(state.get("gateway"), dict) else {}
        pid = daemon.get("pid")
        if daemon.get("running") is not True or not isinstance(pid, int) or pid <= 0:
            return {"ready": False, "reason": "reclaude_daemon_stopped"}
        try:
            os.kill(pid, 0)
        except OSError:
            return {"ready": False, "reason": "reclaude_daemon_pid_dead"}
        if gateway.get("healthy") is not True:
            return {"ready": False, "reason": "reclaude_gateway_unhealthy"}
        return {"ready": True, "reason": "runtime_ready", "daemon_pid": pid}

    def claude_channel_status(self, *, force: bool = False) -> dict[str, Any]:
        binary = shutil.which(self.config.claude_bin)
        base = {
            "adapter": "reclaude" if self._uses_reclaude() else "claude",
            "binary_available": binary is not None,
            "ca_configured": self._uses_reclaude(),
            "daemon_running": False,
            "probe_ok": False,
            "ready": False,
        }
        if binary is None:
            return {**base, "reason": "claude_binary_missing"}
        if not self._uses_reclaude():
            return {**base, "ready": True, "reason": "direct_claude_ready"}
        runtime = self._reclaude_runtime_status()
        if not runtime["ready"]:
            return {**base, "reason": runtime["reason"]}
        base["daemon_running"] = True
        with self._auth_mutex:
            now = time.monotonic()
            if not force and self._claude_cache is not None and now - self._claude_checked_at < AUTH_STATUS_TTL_SECONDS:
                return dict(self._claude_cache)
            try:
                completed = subprocess.run(
                    [binary, "-p", "ping", "--output-format", "json"],
                    cwd=self.config.agentos_root,
                    env=self._claude_env(),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=max(5.0, min(float(self.config.claude_probe_timeout_s), 60.0)),
                    check=False,
                )
                result_event = _last_json_object(completed.stdout)
                probe_ok = (
                    completed.returncode == 0
                    and isinstance(result_event, dict)
                    and result_event.get("type") == "result"
                    and result_event.get("is_error") is False
                )
                result = {
                    **base,
                    "probe_ok": probe_ok,
                    "ready": probe_ok,
                    "reason": "ready" if probe_ok else "reclaude_ping_failed",
                }
            except (OSError, subprocess.TimeoutExpired):
                result = {**base, "reason": "reclaude_ping_unavailable"}
            self._claude_cache = result
            self._claude_checked_at = now
            return dict(result)

    def _live_orphan(self, goal_id: str) -> dict[str, Any] | None:
        job_path = self.store.goal_dir(goal_id) / "codex-job.json"
        if not job_path.exists():
            return None
        try:
            job = read_json(job_path)
        except (OSError, ValueError):
            return None
        if job.get("state") not in {"running", "paused", "stopping"}:
            return None
        for pid in job.get("pids", []):
            if not isinstance(pid, int) or pid <= 0:
                continue
            try:
                os.kill(pid, 0)
                return {"goal_id": goal_id, "pid": pid}
            except OSError:
                continue
        return None

    def start(
        self,
        goal_id: str,
        *,
        plan_path: Path,
        expected_plan_sha256: str,
        project_root: Path,
    ) -> dict[str, Any]:
        channel = self.channel_status(force=True)
        if not channel["ready"]:
            raise ValueError(f"codex channel unavailable: {channel['reason']}")
        if plan_path.is_symlink():
            raise ValueError("approved plan cannot be a symlink")
        raw_plan = plan_path.read_bytes()
        if len(raw_plan) > 2 * 1024 * 1024 or hashlib.sha256(raw_plan).hexdigest() != expected_plan_sha256:
            raise ValueError("approved plan changed before Codex dispatch")
        plan = json.loads(raw_plan.decode("utf-8"))
        if not isinstance(plan, dict):
            raise ValueError("approved plan must be an object")
        providers = {
            "claude" if node.get("agent", {}).get("type") == "claude" else "codex"
            for node in plan.get("nodes", [])
            if isinstance(node, dict)
        }
        if "claude" in providers:
            claude_channel = self.claude_channel_status(force=True)
            if not claude_channel["ready"]:
                raise ValueError(f"claude channel unavailable: {claude_channel['reason']}")
        with self._mutex:
            active = self._threads.get(goal_id)
            if active is not None and active.is_alive():
                raise ValueError("goal already has an active Codex job")
            orphan = self._live_orphan(goal_id)
            if orphan:
                raise ValueError(f"goal has a live orphaned Codex process pid={orphan['pid']}")
            lock_path = self.config.data_root / "locks" / f"codex-{goal_id}.lock"
            lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                os.close(lock_fd)
                raise ValueError("goal Codex channel is occupied by another executor") from exc
            self._lock_fds[goal_id] = lock_fd
            self._processes[goal_id] = {}
            self._identities[goal_id] = {}
            self._paused.discard(goal_id)
            self._stop_requested.discard(goal_id)
            started_at = utc_now()
            job = {
                "schema_version": "agentos.codex-job.v2",
                "goal_id": goal_id,
                "channel": "codex",
                "state": "running",
                "started_at": started_at,
                "executor_pid": os.getpid(),
                "executor_birth_marker": process_birth_marker(os.getpid()),
                "pids": [],
                "processes": [],
                "active_nodes": [],
                "providers": sorted(providers),
            }
            atomic_write_json(self.store.goal_dir(goal_id) / "codex-job.json", job)
            self.store.set_state(
                goal_id,
                "RUNNING",
                actor="human",
                action="run.codex_started",
                details={"channel": "codex", "started_at": started_at},
                force=True,
            )
            thread = threading.Thread(
                target=self._run_goal,
                args=(goal_id, plan, project_root, started_at),
                daemon=True,
                name=f"agentos-codex-{goal_id}",
            )
            self._threads[goal_id] = thread
            thread.start()
            return job

    def _append_stream(self, goal_id: str, event: dict[str, Any]) -> None:
        path = self.store.goal_dir(goal_id) / "stream.ndjson"
        try:
            if path.exists() and path.stat().st_size >= MAX_STREAM_BYTES:
                return
            node_id = str(event.get("node_id") or "run")[:64]
            with self._mutex:
                key = (goal_id, node_id)
                self._event_seq[key] = self._event_seq.get(key, 0) + 1
                seq = self._event_seq[key]
            projected = {"run_id": goal_id, "node_id": node_id, "seq": seq, **event}
            append_ndjson(path, projected)
        except OSError:
            return

    def _write_durable(self, run_root: Path, durable: dict[str, Any], *fields: str, writer: str = "runner") -> None:
        if not fields:
            raise ValueError("durable mutation must declare its fields")
        committed = mutate_durable(run_root, {field: durable[field] for field in fields if field in durable}, writer=writer)
        durable["updated_at"] = committed["updated_at"]
        durable["sidecar_revision"] = committed["sidecar_revision"]

    def _safe_artifact_path(self, node: dict[str, Any], run_root: Path) -> Path:
        path = Path(str(node.get("outputs", {}).get("artifact_path", "")))
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        resolved_parent = path.parent.resolve(strict=True)
        resolved_root = run_root.resolve(strict=True)
        if not resolved_parent.is_relative_to(resolved_root):
            raise ValueError(f"node {node['id']} artifact parent escaped run root")
        target = resolved_parent / path.name
        if target.is_symlink():
            raise ValueError(f"node {node['id']} artifact is a symlink")
        return target

    def _validate_input_paths(self, node: dict[str, Any], run_root: Path) -> None:
        resolved_root = run_root.resolve(strict=True)
        for raw_path in node.get("inputs", []):
            path = Path(str(raw_path))
            if path.is_symlink():
                raise ValueError(f"node {node['id']} input is a symlink")
            resolved = path.resolve(strict=True)
            if not resolved.is_relative_to(resolved_root) or not resolved.is_file() or resolved.stat().st_size == 0:
                raise ValueError(f"node {node['id']} input is missing or invalid")

    def _completed_artifact_valid(self, node: dict[str, Any], run_root: Path, durable: dict[str, Any]) -> bool:
        try:
            target = self._safe_artifact_path(node, run_root)
            if not target.is_file() or target.stat().st_size <= 0 or target.stat().st_size > MAX_ARTIFACT_BYTES:
                return False
            info = durable.get("artifacts", {}).get(node["id"])
            if not isinstance(info, dict):
                return False
            recorded_path = Path(str(info.get("path", ""))).resolve(strict=True)
            if recorded_path != target.resolve(strict=True) or info.get("sha256") != sha256_file(target):
                return False
            output = node.get("outputs") if isinstance(node.get("outputs"), dict) else {}
            if output.get("format") == "json":
                value = read_json(target, max_bytes=MAX_ARTIFACT_BYTES)
                schema = output.get("schema")
                if isinstance(schema, dict):
                    _validate_json_schema(value, schema)
            return True
        except (OSError, ValueError, UnicodeError, json.JSONDecodeError):
            return False

    def _node_prompt(self, plan: dict[str, Any], node: dict[str, Any], run_root: Path) -> str:
        brief = node.get("brief") if isinstance(node.get("brief"), dict) else {}
        constraints = brief.get("constraints") if isinstance(brief.get("constraints"), list) else []
        inputs = node.get("inputs") if isinstance(node.get("inputs"), list) else []
        gate_note = ""
        gate_approved = False
        gate = node.get("gate")
        if isinstance(gate, dict):
            answer_path = run_root / "_gates" / f"{node['id']}.answer.json"
            if answer_path.exists():
                answer = read_json(answer_path, max_bytes=128 * 1024)
                gate_approved = gate_decision_approved(answer.get("decision"))
                gate_note = (
                    "\nHuman gate decision (binding):\n"
                    f"- decision: {answer.get('decision')}\n"
                    f"- rationale: {answer.get('rationale')}\n"
                )
        output = node.get("outputs") if isinstance(node.get("outputs"), dict) else {}
        output_format = str(output.get("format", "md"))
        input_lines = "\n".join(f"- {path}" for path in inputs) or "- none"
        constraint_lines = "\n".join(f"- {item}" for item in constraints) or "- none"
        contract = (
            "Return only one valid JSON value matching the supplied output schema."
            if output_format == "json"
            else "Return only the final Markdown artifact body, without a surrounding code fence or preamble."
        )
        irreversible_boundary = (
            "- The human gate authorizes only the irreversible operation explicitly described by this node; do not expand its scope.\n"
            if gate_approved
            else "- Never deploy, publish, restart services, or perform another irreversible action without an approved gate.\n"
        )
        provider = "Claude Code" if node.get("agent", {}).get("type") == "claude" else "Codex CLI"
        return (
            f"You are executing exactly one node of an approved AgentOS DAG through {provider}.\n"
            "Do the work now; do not merely propose a plan. Read every declared input before acting.\n\n"
            f"Overall goal:\n{plan.get('goal', '')}\n\n"
            f"Node id: {node['id']}\n"
            f"Objective:\n{brief.get('objective', '')}\n\n"
            f"Context:\n{brief.get('context', '')}\n\n"
            f"Constraints:\n{constraint_lines}\n\n"
            f"Success criteria:\n{brief.get('success_criteria', '')}\n\n"
            f"Inputs:\n{input_lines}\n"
            f"{gate_note}\n"
            "Hard platform boundaries:\n"
            f"{irreversible_boundary}"
            "- Never commit, push, modify global configuration, install hooks, or bypass a gate unless that exact action is explicitly named and approved by its own human gate.\n"
            "- Stay within the approved project root and run root. Do not expose credentials in the final response.\n"
            "- Source edits are allowed only when the node objective explicitly requires implementation.\n"
            "- The executor, not you, writes the declared artifact from your final response.\n\n"
            f"Final response contract ({output_format}): {contract}\n"
        )

    def _prepare_output_schema(self, node: dict[str, Any], temp_root: Path) -> Path | None:
        output = node.get("outputs") if isinstance(node.get("outputs"), dict) else {}
        if output.get("format") != "json":
            return None
        schema = output.get("schema")
        if not isinstance(schema, dict):
            schema = {"type": "object"}
        schema_path = temp_root / f"{node['id']}.schema.json"
        atomic_write_json(schema_path, _strict_schema(schema))
        return schema_path

    def _persist_node_output(self, node: dict[str, Any], run_root: Path, message_path: Path) -> dict[str, Any]:
        if message_path.is_symlink() or not message_path.is_file():
            raise ValueError("Codex produced no final message artifact")
        size = message_path.stat().st_size
        if size <= 0 or size > MAX_ARTIFACT_BYTES:
            raise ValueError("Codex final message artifact is empty or oversized")
        raw = message_path.read_bytes()
        target = self._safe_artifact_path(node, run_root)
        output = node.get("outputs") if isinstance(node.get("outputs"), dict) else {}
        if output.get("format") == "json":
            value = json.loads(raw.decode("utf-8"))
            schema = output.get("schema")
            if isinstance(schema, dict):
                _validate_json_schema(value, schema)
            atomic_write_json(target, value)
        else:
            if not raw.strip():
                raise ValueError("Codex returned an empty Markdown artifact")
            atomic_write_bytes(target, raw.rstrip() + b"\n")
        if not target.is_file() or target.stat().st_size <= 0:
            raise ValueError("node artifact did not persist")
        return _artifact_info(target)

    def _persist_degraded_lane(self, node: dict[str, Any], run_root: Path, result: dict[str, Any], policy: str) -> dict[str, Any]:
        output = node.get("outputs") if isinstance(node.get("outputs"), dict) else {}
        if output.get("format") != "md":
            raise ValueError("degraded fan-out lane requires a Markdown artifact")
        target = self._safe_artifact_path(node, run_root)
        error_class = re.sub(r"[^A-Za-z0-9_.-]", "_", str(result.get("error_class") or "node_failed"))[:120]
        return_code = result.get("return_code") if isinstance(result.get("return_code"), int) else "unknown"
        body = (
            "# Lane unavailable\n\n"
            f"- node_id: `{node['id']}`\n"
            f"- policy: `{policy}`\n"
            f"- error_class: `{error_class}`\n"
            f"- return_code: `{return_code}`\n\n"
            "This deterministic placeholder contains no research or review claims. "
            "Downstream synthesis and Critic must preserve this evidence gap.\n"
        )
        atomic_write_bytes(target, body.encode("utf-8"))
        return _artifact_info(target)

    def _lane_error_policy(self, goal_id: str, plan: dict[str, Any]) -> str:
        limits = plan.get("limits") if isinstance(plan.get("limits"), dict) else {}
        if limits.get("degradation") != "degrade_and_continue":
            return "terminate"
        metadata_path = self.store.goal_dir(goal_id) / "operator-run.json"
        try:
            metadata = read_json(metadata_path)
        except (OSError, ValueError):
            return "terminate"
        parameters = metadata.get("parameters") if isinstance(metadata.get("parameters"), dict) else {}
        policy = str(parameters.get("on_lane_error") or "terminate")
        return policy if policy in {"continue", "drop"} else "terminate"

    def _run_claude_node(
        self,
        goal_id: str,
        plan: dict[str, Any],
        node: dict[str, Any],
        project_root: Path,
        run_root: Path,
        timeout_s: int,
    ) -> dict[str, Any]:
        node_id = str(node["id"])
        read_only = _node_is_read_only(node)
        temp_root = run_root / "_claude"
        temp_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        message_path = temp_root / f"{node_id}.{uuid.uuid4().hex}.last-message"
        argv = _claude_node_argv(self.config.claude_bin, node, run_root, read_only=read_only)
        prompt = self._node_prompt(plan, node, run_root)
        self._append_stream(
            goal_id,
            {"ts": utc_now(), "kind": "claude_node_started", "provider": "claude", "node_id": node_id, "read_only": read_only},
        )
        process: subprocess.Popen[str] | None = None
        session_id: str | None = None
        usage: dict[str, int] = {}
        final_result: str | None = None
        result_is_error = False
        timed_out = False
        paused_at: float | None = None
        deadline = time.monotonic() + timeout_s
        try:
            process = subprocess.Popen(
                argv,
                cwd=project_root,
                env=self._claude_env(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
            with self._mutex:
                self._processes.setdefault(goal_id, {})[node_id] = process
                identity = process_identity(process.pid, node_id)
                identity["provider"] = "claude"
                self._identities.setdefault(goal_id, {})[node_id] = identity
                self._write_job_snapshot(goal_id)
                paused_before_spawn = goal_id in self._paused
                stopped_before_spawn = goal_id in self._stop_requested
            if stopped_before_spawn:
                os.killpg(process.pid, signal.SIGTERM)
            elif paused_before_spawn:
                os.killpg(process.pid, signal.SIGSTOP)
            if process.stdin is not None:
                process.stdin.write(prompt)
                process.stdin.close()
            selector = selectors.DefaultSelector()
            if process.stdout is not None:
                selector.register(process.stdout, selectors.EVENT_READ, "stdout")
            if process.stderr is not None:
                selector.register(process.stderr, selectors.EVENT_READ, "stderr")
            while selector.get_map():
                with self._mutex:
                    paused = goal_id in self._paused
                if paused and paused_at is None:
                    paused_at = time.monotonic()
                elif not paused and paused_at is not None:
                    deadline += time.monotonic() - paused_at
                    paused_at = None
                if not paused and time.monotonic() > deadline and process.poll() is None:
                    timed_out = True
                    os.killpg(process.pid, signal.SIGTERM)
                for key, _mask in selector.select(timeout=0.25):
                    line = key.fileobj.readline()
                    if line:
                        event, result_text = _project_claude_stream_line(line, key.data, node_id)
                        if isinstance(event.get("session_id"), str):
                            session_id = event["session_id"]
                        if isinstance(event.get("usage"), dict):
                            usage.update(event["usage"])
                        if result_text is not None:
                            final_result = result_text
                            result_is_error = event.get("is_error") is True
                        self._append_stream(goal_id, event)
                    else:
                        selector.unregister(key.fileobj)
                if timed_out and process.poll() is None:
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
            return_code = process.wait()
            with self._mutex:
                stopped = goal_id in self._stop_requested
            if stopped:
                return {"ok": False, "stopped": True, "return_code": return_code, "node_id": node_id, "provider": "claude", "session_id": session_id, "usage": usage}
            if timed_out:
                return {
                    "ok": False,
                    "error_class": "timeout",
                    "return_code": return_code,
                    "node_id": node_id,
                    "provider": "claude",
                    "session_id": session_id,
                    "usage": usage,
                }
            if result_is_error:
                return {
                    "ok": False,
                    "error_class": "claude_api_error",
                    "return_code": return_code,
                    "node_id": node_id,
                    "provider": "claude",
                    "session_id": session_id,
                    "usage": usage,
                }
            if return_code != 0:
                return {
                    "ok": False,
                    "error_class": "claude_exit",
                    "return_code": return_code,
                    "node_id": node_id,
                    "provider": "claude",
                    "session_id": session_id,
                    "usage": usage,
                }
            if not isinstance(final_result, str) or not final_result.strip():
                return {"ok": False, "error_class": "claude_result_missing", "node_id": node_id, "provider": "claude", "session_id": session_id, "usage": usage}
            raw = final_result.rstrip().encode("utf-8") + b"\n"
            if len(raw) > MAX_ARTIFACT_BYTES:
                return {"ok": False, "error_class": "claude_result_oversized", "node_id": node_id, "provider": "claude", "session_id": session_id, "usage": usage}
            atomic_write_bytes(message_path, raw)
            artifact = self._persist_node_output(node, run_root, message_path)
            self._append_stream(
                goal_id,
                {
                    "ts": utc_now(),
                    "kind": "claude_node_completed",
                    "provider": "claude",
                    "node_id": node_id,
                    "return_code": return_code,
                    "artifact_sha256": artifact["sha256"],
                },
            )
            return {
                "ok": True,
                "return_code": return_code,
                "node_id": node_id,
                "artifact": artifact,
                "provider": "claude",
                "session_id": session_id,
                "usage": usage,
            }
        except (OSError, ValueError, UnicodeError, json.JSONDecodeError) as exc:
            return {"ok": False, "error_class": exc.__class__.__name__, "node_id": node_id, "provider": "claude", "session_id": session_id, "usage": usage}
        finally:
            if process is not None and process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGCONT)
                    os.killpg(process.pid, signal.SIGTERM)
                except OSError:
                    pass
            with self._mutex:
                self._processes.get(goal_id, {}).pop(node_id, None)
                self._identities.get(goal_id, {}).pop(node_id, None)
                self._write_job_snapshot(goal_id)
            try:
                if message_path.exists() and not message_path.is_symlink():
                    message_path.unlink()
            except OSError:
                pass

    def _run_node(
        self,
        goal_id: str,
        plan: dict[str, Any],
        node: dict[str, Any],
        project_root: Path,
        run_root: Path,
        timeout_s: int,
    ) -> dict[str, Any]:
        node_id = str(node["id"])
        with self._mutex:
            if goal_id in self._stop_requested:
                return {"ok": False, "stopped": True, "node_id": node_id}
        agent_type = str(node.get("agent", {}).get("type") or "")
        binding = self.bindings.resolve(agent_type)
        if binding["provider"] == "claude":
            return self._run_claude_node(goal_id, plan, node, project_root, run_root, timeout_s)
        action = node.get("deterministic_action")
        if isinstance(action, dict):
            answer = self._gate_answer(node, run_root) if isinstance(node.get("gate"), dict) else None
            if not answer or not gate_decision_approved(answer.get("decision")):
                return {"ok": False, "error_class": "gate_not_approved", "node_id": node_id}
            self._append_stream(goal_id, {"ts": utc_now(), "kind": "deterministic_node_started", "node_id": node_id})
            report = run_document_archive_move(action, project_root=project_root, goal_dir=self.store.goal_dir(goal_id))
            target = self._safe_artifact_path(node, run_root)
            atomic_write_bytes(target, render_document_archive_report(report).encode("utf-8"))
            artifact = _artifact_info(target)
            self._append_stream(
                goal_id,
                {
                    "ts": utc_now(),
                    "kind": "deterministic_node_completed" if report["success"] else "deterministic_node_failed",
                    "node_id": node_id,
                    "artifact_sha256": artifact["sha256"],
                    "rollback_complete": report["rollback_complete"],
                },
            )
            return {
                "ok": bool(report["success"]),
                "return_code": 0 if report["success"] else 1,
                "node_id": node_id,
                "artifact": artifact,
                "error_class": report.get("error_class") or (None if report["success"] else "deterministic_action_failed"),
            }
        if binding["provider"] != "codex":
            return {"ok": False, "error_class": "provider_binding_unsupported", "node_id": node_id}
        if self._codex_adapter() == "app-server":
            return self._run_codex_app_node(goal_id, plan, node, project_root, run_root, timeout_s)
        temp_root = run_root / "_codex"
        temp_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        message_path = temp_root / f"{node_id}.{uuid.uuid4().hex}.last-message"
        schema_path = self._prepare_output_schema(node, temp_root)
        argv = _codex_argv(
            self.config.codex_bin,
            sandbox="read-only" if _node_is_read_only(node) else self.config.codex_sandbox,
            project_root=project_root,
            run_root=run_root,
            output_path=message_path,
            schema_path=schema_path,
            model=self.config.codex_model,
        )
        prompt = self._node_prompt(plan, node, run_root)
        self._append_stream(goal_id, {"ts": utc_now(), "kind": "codex_node_started", "node_id": node_id})
        process: subprocess.Popen[str] | None = None
        thread_id: str | None = None
        usage: dict[str, int] = {}
        timed_out = False
        paused_at: float | None = None
        deadline = time.monotonic() + timeout_s
        try:
            process = subprocess.Popen(
                argv,
                cwd=project_root,
                env=self._codex_env(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
            with self._mutex:
                self._processes.setdefault(goal_id, {})[node_id] = process
                self._identities.setdefault(goal_id, {})[node_id] = process_identity(process.pid, node_id)
                self._write_job_snapshot(goal_id)
                paused_before_spawn = goal_id in self._paused
                stopped_before_spawn = goal_id in self._stop_requested
            if stopped_before_spawn:
                os.killpg(process.pid, signal.SIGTERM)
            elif paused_before_spawn:
                os.killpg(process.pid, signal.SIGSTOP)
            if process.stdin is not None:
                process.stdin.write(prompt)
                process.stdin.close()
            selector = selectors.DefaultSelector()
            if process.stdout is not None:
                selector.register(process.stdout, selectors.EVENT_READ, "stdout")
            if process.stderr is not None:
                selector.register(process.stderr, selectors.EVENT_READ, "stderr")
            while selector.get_map():
                with self._mutex:
                    paused = goal_id in self._paused
                if paused and paused_at is None:
                    paused_at = time.monotonic()
                elif not paused and paused_at is not None:
                    deadline += time.monotonic() - paused_at
                    paused_at = None
                if not paused and time.monotonic() > deadline and process.poll() is None:
                    timed_out = True
                    os.killpg(process.pid, signal.SIGTERM)
                for key, _mask in selector.select(timeout=0.25):
                    line = key.fileobj.readline()
                    if line:
                        event = _project_codex_stream_line(line, key.data, node_id)
                        if isinstance(event.get("thread_id"), str):
                            thread_id = event["thread_id"]
                        if isinstance(event.get("usage"), dict):
                            usage.update(event["usage"])
                        self._append_stream(goal_id, event)
                    else:
                        selector.unregister(key.fileobj)
                if timed_out and process.poll() is None:
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
            return_code = process.wait()
            with self._mutex:
                stopped = goal_id in self._stop_requested
            if stopped:
                return {"ok": False, "stopped": True, "return_code": return_code, "node_id": node_id, "provider": "codex", "session_id": thread_id, "thread_id": thread_id, "usage": usage}
            if timed_out:
                return {"ok": False, "error_class": "timeout", "return_code": return_code, "node_id": node_id, "provider": "codex", "session_id": thread_id, "thread_id": thread_id, "usage": usage}
            if return_code != 0:
                return {"ok": False, "error_class": "codex_exit", "return_code": return_code, "node_id": node_id, "provider": "codex", "session_id": thread_id, "thread_id": thread_id, "usage": usage}
            artifact = self._persist_node_output(node, run_root, message_path)
            self._append_stream(
                goal_id,
                {
                    "ts": utc_now(),
                    "kind": "codex_node_completed",
                    "node_id": node_id,
                    "return_code": return_code,
                    "artifact_sha256": artifact["sha256"],
                },
            )
            return {
                "ok": True,
                "return_code": return_code,
                "node_id": node_id,
                "artifact": artifact,
                "provider": "codex",
                "session_id": thread_id,
                "thread_id": thread_id,
                "usage": usage,
            }
        except (OSError, ValueError, UnicodeError, json.JSONDecodeError) as exc:
            return {"ok": False, "error_class": exc.__class__.__name__, "node_id": node_id, "provider": "codex", "session_id": thread_id, "thread_id": thread_id, "usage": usage}
        finally:
            if process is not None and process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGCONT)
                    os.killpg(process.pid, signal.SIGTERM)
                except OSError:
                    pass
            with self._mutex:
                self._processes.get(goal_id, {}).pop(node_id, None)
                self._identities.get(goal_id, {}).pop(node_id, None)
                self._write_job_snapshot(goal_id)
            try:
                if message_path.exists() and not message_path.is_symlink():
                    message_path.unlink()
            except OSError:
                pass

    def _runtime_approval(self, goal_id: str, node_id: str, run_root: Path, method: str, params: dict[str, Any]) -> str:
        gate_id = f"{node_id[:42]}-rpc-{uuid.uuid4().hex[:8]}"
        gates_root = run_root / "_gates"
        gates_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        command = str(params.get("command") or "")
        question = {
            "schema_version": "agentos.gate-question.v1",
            "gate_id": gate_id,
            "gate_type": "m2-approval",
            "question": "Codex requests permission during this node. Approve the exact request?",
            "context_summary": (command or str(params.get("reason") or method))[:1600],
            "options": [{"id": "approve", "label": "Approve once"}, {"id": "reject", "label": "Reject"}],
            "asked_at": utc_now(),
            "resume_mode": "inline-jsonrpc",
            "node_id": node_id,
            "request_method": method,
        }
        atomic_write_json(gates_root / f"{gate_id}.question.json", question)
        mutate_durable(
            run_root,
            {
                "state": "paused",
                "health": "ok",
                "pause_kind": "gate",
                "pending_gates": [gate_id],
                "heartbeat_at": utc_now(),
                "next_action": {"kind": "wait_for_answer", "reason": f"Codex app-server approval {gate_id}", "command_hint": ""},
            },
            writer="provider-approval",
        )
        self.store.set_state(
            goal_id,
            "PAUSED_AT_GATE",
            actor="system",
            action="codex.app_server_approval_requested",
            artifact_path=gates_root / f"{gate_id}.question.json",
            details={"gate_id": gate_id, "node_id": node_id, "request_method": method},
            force=True,
        )
        answer_path = gates_root / f"{gate_id}.answer.json"
        while not answer_path.exists():
            with self._mutex:
                if goal_id in self._stop_requested:
                    return "cancel"
            time.sleep(0.2)
        answer = read_json(answer_path, max_bytes=128 * 1024)
        return "accept" if gate_decision_approved(answer.get("decision")) else "decline"

    def _run_codex_app_node(
        self,
        goal_id: str,
        plan: dict[str, Any],
        node: dict[str, Any],
        project_root: Path,
        run_root: Path,
        timeout_s: int,
    ) -> dict[str, Any]:
        node_id = str(node["id"])
        sandbox = "read-only" if _node_is_read_only(node) else self.config.codex_sandbox
        prompt = self._node_prompt(plan, node, run_root)
        self._append_stream(goal_id, {"ts": utc_now(), "kind": "codex_node_started", "provider": "codex", "adapter": "app-server", "node_id": node_id})
        preferred_model = self.config.codex_model or "gpt-5.4"
        app = CodexAppServer(
            self.config.codex_bin,
            project_root=project_root,
            run_root=run_root,
            sandbox=sandbox,
            # 0.144 advertises gpt-5.6-sol as default even when that model is
            # unavailable to the active account; use the known portable lane.
            model=preferred_model,
            environment=self._codex_env(),
        )

        def project_event(raw: dict[str, Any]) -> None:
            session_id = raw.get("thread_id") if isinstance(raw.get("thread_id"), str) else None
            envelope = event_envelope(
                goal_id=goal_id,
                node_id=node_id,
                provider="codex",
                event_type=str(raw.get("event_type") or raw.get("kind") or "unknown"),
                session_id=session_id,
                payload=raw,
            )
            envelope.update({"kind": str(raw.get("kind") or "codex_app_server"), "node_id": node_id, "provider": "codex"})
            if session_id:
                envelope["thread_id"] = session_id
                envelope["session_id"] = session_id
            if isinstance(raw.get("text_preview"), str):
                envelope["text_preview"] = redact_string(raw["text_preview"])
            self._append_stream(goal_id, envelope)

        def register_process(process: subprocess.Popen[str]) -> None:
            with self._mutex:
                self._processes.setdefault(goal_id, {})[node_id] = process
                identity = process_identity(process.pid, node_id)
                identity["provider"] = "codex"
                identity["adapter"] = "app-server"
                self._identities.setdefault(goal_id, {})[node_id] = identity
                self._write_job_snapshot(goal_id)

        try:
            result = app.run_turn(
                prompt,
                timeout_s=timeout_s,
                approval_handler=lambda method, params: self._runtime_approval(goal_id, node_id, run_root, method, params),
                event_handler=project_event,
                process_handler=register_process,
            )
            if (
                not result.ok
                and preferred_model != "gpt-5.4-mini"
                and isinstance(result.error_message, str)
                and "model is not supported" in result.error_message.lower()
            ):
                self._append_stream(
                    goal_id,
                    {
                        "ts": utc_now(),
                        "kind": "codex_model_fallback",
                        "provider": "codex",
                        "adapter": "app-server",
                        "node_id": node_id,
                        "from_model": preferred_model,
                        "to_model": "gpt-5.4-mini",
                        "reason": "account_model_unavailable",
                    },
                )
                app = CodexAppServer(
                    self.config.codex_bin,
                    project_root=project_root,
                    run_root=run_root,
                    sandbox=sandbox,
                    model="gpt-5.4-mini",
                    environment=self._codex_env(),
                )
                result = app.run_turn(
                    prompt,
                    timeout_s=timeout_s,
                    approval_handler=lambda method, params: self._runtime_approval(goal_id, node_id, run_root, method, params),
                    event_handler=project_event,
                    process_handler=register_process,
                )
            with self._mutex:
                stopped = goal_id in self._stop_requested
            if stopped:
                return {
                    "ok": False,
                    "stopped": True,
                    "node_id": node_id,
                    "provider": "codex",
                    "session_id": result.thread_id,
                    "thread_id": result.thread_id,
                    "usage": result.usage,
                    "policy_receipt": result.policy_receipt,
                }
            if not result.ok:
                return {
                    "ok": False,
                    "error_class": result.error_class or "codex_app_server_failed",
                    "return_code": result.return_code,
                    "node_id": node_id,
                    "provider": "codex",
                    "session_id": result.thread_id,
                    "thread_id": result.thread_id,
                    "usage": result.usage,
                    "policy_receipt": result.policy_receipt,
                }
            temp_root = run_root / "_codex"
            temp_root.mkdir(parents=True, exist_ok=True, mode=0o700)
            message_path = temp_root / f"{node_id}.{uuid.uuid4().hex}.last-message"
            atomic_write_bytes(message_path, result.final_text.rstrip().encode("utf-8") + b"\n")
            artifact = self._persist_node_output(node, run_root, message_path)
            try:
                message_path.unlink()
            except OSError:
                pass
            self._append_stream(goal_id, {"ts": utc_now(), "kind": "codex_node_completed", "provider": "codex", "adapter": "app-server", "node_id": node_id, "artifact_sha256": artifact["sha256"], "thread_id": result.thread_id})
            return {
                "ok": True,
                "return_code": 0,
                "node_id": node_id,
                "artifact": artifact,
                "provider": "codex",
                "session_id": result.thread_id,
                "thread_id": result.thread_id,
                "usage": result.usage,
                "policy_receipt": result.policy_receipt,
            }
        except (OSError, ValueError, UnicodeError, json.JSONDecodeError) as exc:
            return {
                "ok": False,
                "error_class": exc.__class__.__name__,
                "node_id": node_id,
                "provider": "codex",
                "usage": {},
                "policy_receipt": {},
            }
        finally:
            with self._mutex:
                self._processes.get(goal_id, {}).pop(node_id, None)
                self._identities.get(goal_id, {}).pop(node_id, None)
                self._write_job_snapshot(goal_id)

    def _write_job_snapshot(self, goal_id: str) -> None:
        path = self.store.goal_dir(goal_id) / "codex-job.json"
        with locked(path.parent / ".job.lock"):
            try:
                previous = read_json(path) if path.exists() else {}
            except (OSError, ValueError):
                previous = {}
            processes = self._processes.get(goal_id, {})
            identities = self._identities.get(goal_id, {})
            live_nodes = sorted(node_id for node_id, process in processes.items() if process.poll() is None)
            state = "stopping" if goal_id in self._stop_requested else "paused" if goal_id in self._paused else "running"
            paused_at = previous.get("paused_at") if state == "paused" else None
            if state == "paused" and not paused_at:
                paused_at = utc_now()
            previous.update(
                {
                    "schema_version": "agentos.codex-job.v2",
                    "goal_id": goal_id,
                    "channel": "codex",
                    "state": state,
                    "executor_pid": os.getpid(),
                    "executor_birth_marker": process_birth_marker(os.getpid()),
                    "pids": [processes[node_id].pid for node_id in live_nodes],
                    "processes": [identities[node_id] for node_id in live_nodes if node_id in identities],
                    "active_nodes": live_nodes,
                    "paused_at": paused_at,
                    "updated_at": utc_now(),
                }
            )
            atomic_write_json(path, previous)

    def _gate_answer(self, node: dict[str, Any], run_root: Path) -> dict[str, Any] | None:
        path = run_root / "_gates" / f"{node['id']}.answer.json"
        if not path.exists():
            return None
        value = read_json(path, max_bytes=128 * 1024)
        return value if isinstance(value, dict) else None

    def _emit_gate(self, goal_id: str, node: dict[str, Any], run_root: Path, durable: dict[str, Any]) -> None:
        gate = node.get("gate") if isinstance(node.get("gate"), dict) else {}
        gates_root = run_root / "_gates"
        gates_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        question_path = gates_root / f"{node['id']}.question.json"
        question = {
            "schema_version": "agentos.gate-question.v1",
            "gate_id": node["id"],
            "gate_type": gate.get("type", "manual"),
            "question": gate.get("question") or f"Approve node {node['id']}?",
            "context_summary": str(node.get("brief", {}).get("objective", ""))[:1600],
            "options": gate.get("options") if isinstance(gate.get("options"), list) else [],
            "asked_at": utc_now(),
        }
        if not question_path.exists():
            atomic_write_json(question_path, question)
        paused = {
            "schema_version": "agentos.paused.v1",
            "paused_at": utc_now(),
            "pause_kind": "gate",
            "pending_gates": [node["id"]],
        }
        atomic_write_json(gates_root / "_paused.json", paused)
        durable.update(
            {
                "state": "paused",
                "health": "ok",
                "pause_kind": "gate",
                "current_nodes": [],
                "pending_gates": [node["id"]],
                "paused_envelope_path": str(gates_root / "_paused.json"),
                "heartbeat_at": utc_now(),
                "next_action": {"kind": "wait_for_answer", "reason": f"gate {node['id']} needs a human decision", "command_hint": ""},
            }
        )
        self._write_durable(
            run_root,
            durable,
            "state",
            "health",
            "pause_kind",
            "current_nodes",
            "pending_gates",
            "paused_envelope_path",
            "heartbeat_at",
            "next_action",
            writer="gate",
        )
        self.store.set_state(
            goal_id,
            "PAUSED_AT_GATE",
            actor="system",
            action="codex.gate_paused",
            artifact_path=question_path,
            details={"gate_id": node["id"]},
            force=True,
        )

    def _finish_stopped(self, goal_id: str, run_root: Path, durable: dict[str, Any]) -> None:
        for node_id, status in list(durable.get("node_status", {}).items()):
            if status == "running":
                durable["node_status"][node_id] = "pending"
        durable.update(
            {
                "state": "running",
                "health": "ok",
                "current_nodes": [],
                "heartbeat_at": utc_now(),
                "next_action": {"kind": "resume_workflow", "reason": "operator stopped the Codex run; completed artifacts are durable", "command_hint": ""},
            }
        )
        self._write_durable(run_root, durable, "state", "health", "current_nodes", "node_status", "heartbeat_at", "next_action", writer="stop")
        self.store.set_state(goal_id, "STOPPED", actor="system", action="codex.run_stopped", force=True)

    def _finish_failed(
        self,
        goal_id: str,
        run_root: Path,
        durable: dict[str, Any],
        *,
        node_id: str | None,
        error_class: str,
        return_code: int | None = None,
    ) -> None:
        durable.update(
            {
                "state": "failed",
                "health": "ok",
                "current_nodes": [],
                "heartbeat_at": utc_now(),
                "last_error": {
                    "at": utc_now(),
                    "node_id": node_id,
                    "class": error_class[:120],
                    "return_code": return_code,
                },
                "next_action": {"kind": "inspect_failure", "reason": "a Codex node or artifact check failed", "command_hint": ""},
            }
        )
        self._write_durable(
            run_root,
            durable,
            "state",
            "health",
            "current_nodes",
            "node_status",
            "artifacts",
            "provider_sessions",
            "codex_threads",
            "token_usage",
            "effective_policies",
            "heartbeat_at",
            "last_error",
            "next_action",
            writer="failure",
        )
        self.store.set_state(
            goal_id,
            "FAILED",
            actor="system",
            action="codex.run_failed",
            result="error",
            details={"node_id": node_id, "error_class": error_class, "return_code": return_code},
            force=True,
        )

    def _run_goal(self, goal_id: str, plan: dict[str, Any], project_root: Path, started_at: str) -> None:
        outcome = "crashed"
        run_root: Path | None = None
        durable: dict[str, Any] | None = None
        try:
            layers = _topological_layers(plan)
            run_root = (Path(str(plan["artifacts_dir"])) / str(plan["runTag"])).resolve(strict=True)
            durable_path = run_root / "_durable.json"
            durable = read_json(durable_path)
            statuses = durable.get("node_status") if isinstance(durable.get("node_status"), dict) else {}
            for node in plan["nodes"]:
                statuses.setdefault(node["id"], "pending")
                if statuses[node["id"]] in {"done", "skipped"}:
                    if not self._completed_artifact_valid(node, run_root, durable):
                        statuses[node["id"]] = "pending"
                elif statuses[node["id"]] in {"running", "failed"}:
                    statuses[node["id"]] = "pending"
            durable.update(
                {
                    "state": "running",
                    "health": "ok",
                    "pause_kind": None,
                    "pid": os.getpid(),
                    "host": socket.gethostname(),
                    "started_at": durable.get("started_at") or started_at,
                    "heartbeat_at": utc_now(),
                    "current_nodes": [],
                    "node_status": statuses,
                    "pending_gates": [],
                    "paused_envelope_path": None,
                    "last_error": None,
                    "execution_channel": "codex",
                    "next_action": {"kind": "resume_workflow", "reason": "Codex DAG execution is active", "command_hint": ""},
                }
            )
            self._write_durable(
                run_root,
                durable,
                "state",
                "health",
                "pause_kind",
                "pid",
                "host",
                "started_at",
                "heartbeat_at",
                "current_nodes",
                "node_status",
                "pending_gates",
                "paused_envelope_path",
                "last_error",
                "execution_channel",
                "next_action",
                writer="run-start",
            )
            concurrency = max(1, min(int(plan.get("limits", {}).get("concurrency", 1)), 8))
            timeout_s = max(10, min(int(plan.get("limits", {}).get("node_timeout_s", 600)), 7200))
            for layer_index, layer in enumerate(layers):
                with self._mutex:
                    stopped = goal_id in self._stop_requested
                if stopped:
                    self._finish_stopped(goal_id, run_root, durable)
                    outcome = "stopped"
                    return
                pending = [node for node in layer if statuses.get(node["id"]) not in {"done", "skipped"}]
                if not pending:
                    durable["last_completed_layer"] = max(int(durable.get("last_completed_layer", -1)), layer_index)
                    continue
                for node in pending:
                    if isinstance(node.get("gate"), dict) and self._gate_answer(node, run_root) is None:
                        self._emit_gate(goal_id, node, run_root, durable)
                        outcome = "paused_at_gate"
                        return
                    answer = self._gate_answer(node, run_root) if isinstance(node.get("gate"), dict) else None
                    if answer and not gate_decision_approved(answer.get("decision")):
                        statuses[node["id"]] = "failed"
                        self._finish_failed(goal_id, run_root, durable, node_id=node["id"], error_class="gate_not_approved")
                        outcome = "failed"
                        return
                    self._validate_input_paths(node, run_root)
                durable.update(
                    {
                        "current_layer": layer_index,
                        "current_nodes": [node["id"] for node in pending],
                        "heartbeat_at": utc_now(),
                    }
                )
                for node in pending:
                    statuses[node["id"]] = "running"
                self._write_durable(run_root, durable, "current_layer", "current_nodes", "heartbeat_at", "node_status", writer="layer-start")
                results: list[dict[str, Any]] = []
                with concurrent.futures.ThreadPoolExecutor(max_workers=min(concurrency, len(pending))) as pool:
                    futures = {
                        pool.submit(self._run_node, goal_id, plan, node, project_root, run_root, timeout_s): node
                        for node in pending
                    }
                    while futures:
                        done, _not_done = concurrent.futures.wait(
                            futures, timeout=1, return_when=concurrent.futures.FIRST_COMPLETED
                        )
                        durable["heartbeat_at"] = utc_now()
                        self._write_durable(run_root, durable, "heartbeat_at", writer="heartbeat")
                        for future in done:
                            node = futures.pop(future)
                            try:
                                result = future.result()
                            except Exception as exc:  # Defensive boundary around worker futures.
                                result = {"ok": False, "node_id": node["id"], "error_class": exc.__class__.__name__}
                            results.append(result)
                with self._mutex:
                    stopped = goal_id in self._stop_requested
                if stopped or any(result.get("stopped") for result in results):
                    self._finish_stopped(goal_id, run_root, durable)
                    outcome = "stopped"
                    return
                for result in results:
                    node_id = result["node_id"]
                    if result.get("artifact"):
                        durable.setdefault("artifacts", {})[node_id] = result["artifact"]
                    if result.get("session_id"):
                        durable.setdefault("provider_sessions", {})[node_id] = {
                            "provider": result.get("provider", "unknown"),
                            "session_id": result["session_id"],
                        }
                    if result.get("thread_id") and result.get("provider") == "codex":
                        durable.setdefault("codex_threads", {})[node_id] = result["thread_id"]
                    if result.get("usage"):
                        durable.setdefault("token_usage", {})[node_id] = result["usage"]
                    if result.get("policy_receipt"):
                        durable.setdefault("effective_policies", {})[node_id] = result["policy_receipt"]
                    if result.get("ok"):
                        statuses[node_id] = "done"
                    else:
                        statuses[node_id] = "failed"
                failures = [result for result in results if not result.get("ok")]
                if failures:
                    policy = self._lane_error_policy(goal_id, plan)
                    by_id = {str(node["id"]): node for node in pending}
                    degradable = policy in {"continue", "drop"} and all(
                        str(failure.get("node_id", "")).startswith("lane_")
                        and isinstance(by_id.get(str(failure.get("node_id"))), dict)
                        and not by_id[str(failure["node_id"])].get("deps")
                        for failure in failures
                    )
                    if degradable:
                        try:
                            for failure in failures:
                                node_id = str(failure["node_id"])
                                artifact = self._persist_degraded_lane(by_id[node_id], run_root, failure, policy)
                                statuses[node_id] = "skipped"
                                durable.setdefault("artifacts", {})[node_id] = artifact
                                self._append_stream(
                                    goal_id,
                                    {
                                        "ts": utc_now(),
                                        "kind": "fanout_lane_degraded",
                                        "node_id": node_id,
                                        "policy": policy,
                                        "error_class": str(failure.get("error_class", "node_failed"))[:120],
                                        "artifact_sha256": artifact["sha256"],
                                    },
                                )
                            self._write_durable(
                                run_root,
                                durable,
                                "node_status",
                                "artifacts",
                                "provider_sessions",
                                "codex_threads",
                                "token_usage",
                                "effective_policies",
                                writer="lane-degradation",
                            )
                        except (OSError, ValueError) as exc:
                            failure = failures[0]
                            self._finish_failed(
                                goal_id,
                                run_root,
                                durable,
                                node_id=failure.get("node_id"),
                                error_class=exc.__class__.__name__,
                            )
                            outcome = "failed"
                            return
                    else:
                        failure = failures[0]
                        self._finish_failed(
                            goal_id,
                            run_root,
                            durable,
                            node_id=failure.get("node_id"),
                            error_class=str(failure.get("error_class", "node_failed")),
                            return_code=failure.get("return_code"),
                        )
                        outcome = "failed"
                        return
                durable["last_completed_layer"] = layer_index
                durable["current_nodes"] = []
                self._write_durable(
                    run_root,
                    durable,
                    "last_completed_layer",
                    "current_nodes",
                    "node_status",
                    "artifacts",
                    "provider_sessions",
                    "codex_threads",
                    "token_usage",
                    "effective_policies",
                    writer="layer-complete",
                )

            if any(statuses.get(node["id"]) not in {"done", "skipped"} for node in plan["nodes"]):
                self._finish_failed(goal_id, run_root, durable, node_id=None, error_class="incomplete_dag")
                outcome = "failed"
                return
            critic_nodes = [node for node in plan["nodes"] if node.get("is_critic") is True]
            if plan.get("critic", {}).get("enabled") is True:
                if not critic_nodes:
                    self._finish_failed(goal_id, run_root, durable, node_id=None, error_class="critic_missing")
                    outcome = "failed"
                    return
                for critic in critic_nodes:
                    artifact = self._safe_artifact_path(critic, run_root)
                    if not artifact.is_file() or artifact.stat().st_size <= 0:
                        self._finish_failed(goal_id, run_root, durable, node_id=critic["id"], error_class="critic_artifact_missing")
                        outcome = "failed"
                        return
                    verdict = _critic_verdict(artifact, str(critic.get("outputs", {}).get("format", "md")))
                    if verdict != "PASS":
                        statuses[critic["id"]] = "failed"
                        self._finish_failed(
                            goal_id,
                            run_root,
                            durable,
                            node_id=critic["id"],
                            error_class="critic_rejected" if verdict == "FAIL" else "critic_verdict_missing",
                        )
                        outcome = "failed"
                        return
            writer_id = next((key for key in statuses if key.startswith("status_writer") and key not in {node["id"] for node in plan["nodes"]}), "status_writer")
            status_snapshot = {node["id"]: statuses[node["id"]] for node in plan["nodes"]}
            status_path = run_root / "_status.json"
            atomic_write_json(status_path, status_snapshot)
            statuses[writer_id] = "done"
            durable.setdefault("artifacts", {})[writer_id] = _artifact_info(status_path)
            durable.update(
                {
                    "state": "completed",
                    "health": "ok",
                    "pause_kind": None,
                    "current_nodes": [],
                    "pending_gates": [],
                    "paused_envelope_path": None,
                    "heartbeat_at": utc_now(),
                    "next_action": {"kind": "done", "reason": "all approved nodes, Critic, and status writer completed", "command_hint": ""},
                }
            )
            self._write_durable(
                run_root,
                durable,
                "state",
                "health",
                "pause_kind",
                "current_nodes",
                "node_status",
                "artifacts",
                "provider_sessions",
                "codex_threads",
                "token_usage",
                "effective_policies",
                "pending_gates",
                "paused_envelope_path",
                "heartbeat_at",
                "next_action",
                writer="run-complete",
            )
            with self._mutex:
                stopped = goal_id in self._stop_requested
            if stopped or self.store.get(goal_id).get("state") == "STOP_REQUESTED":
                self._finish_stopped(goal_id, run_root, durable)
                outcome = "stopped"
                return
            self.store.set_state(
                goal_id,
                "COMPLETED",
                actor="system",
                action="codex.run_completed",
                artifact_path=status_path,
                details={"node_count": len(plan["nodes"]), "critic_count": len(critic_nodes)},
                force=True,
            )
            self._notify_completion(goal_id)
            outcome = "completed"
        except Exception as exc:  # Keep unexpected runner defects observable without persisting messages.
            if run_root is not None and durable is not None:
                durable.update(
                    {
                        "state": "crashed",
                        "health": "unknown",
                        "current_nodes": [],
                        "heartbeat_at": utc_now(),
                        "last_error": {"at": utc_now(), "class": exc.__class__.__name__, "node_id": None},
                        "next_action": {"kind": "inspect_crash", "reason": "Codex DAG orchestrator crashed", "command_hint": ""},
                    }
                )
                self._write_durable(
                    run_root,
                    durable,
                    "state",
                    "health",
                    "current_nodes",
                    "heartbeat_at",
                    "last_error",
                    "next_action",
                    writer="runner-crash",
                )
            try:
                self.store.set_state(
                    goal_id,
                    "CRASHED",
                    actor="system",
                    action="codex.runner_crashed",
                    result="error",
                    details={"error_class": exc.__class__.__name__},
                    force=True,
                )
            except (OSError, ValueError):
                pass
            outcome = "crashed"
        finally:
            self._finalize_job(goal_id, started_at, outcome)

    def _finalize_job(self, goal_id: str, started_at: str, outcome: str) -> None:
        with self._mutex:
            pids = [process.pid for process in self._processes.get(goal_id, {}).values() if process.poll() is None]
            job_path = self.store.goal_dir(goal_id) / "codex-job.json"
            with locked(job_path.parent / ".job.lock"):
                atomic_write_json(
                    job_path,
                    {
                        "schema_version": "agentos.codex-job.v2",
                        "goal_id": goal_id,
                        "channel": "codex",
                        "state": "exited",
                        "executor_pid": os.getpid(),
                        "executor_birth_marker": process_birth_marker(os.getpid()),
                        "started_at": started_at,
                        "ended_at": utc_now(),
                        "outcome": outcome,
                        "pids": pids,
                        "processes": [],
                        "active_nodes": [],
                    },
                )
            lock_fd = self._lock_fds.pop(goal_id, None)
            if lock_fd is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                finally:
                    os.close(lock_fd)
            self._processes.pop(goal_id, None)
            self._identities.pop(goal_id, None)
            self._threads.pop(goal_id, None)
            for key in [key for key in self._event_seq if key[0] == goal_id]:
                self._event_seq.pop(key, None)
            self._paused.discard(goal_id)
            self._stop_requested.discard(goal_id)

    def control(self, goal_id: str, action: str) -> bool:
        with self._mutex:
            processes = [process for process in self._processes.get(goal_id, {}).values() if process.poll() is None]
            thread = self._threads.get(goal_id)
            if thread is None or not thread.is_alive():
                return False
            if action == "pause":
                self._paused.add(goal_id)
                sig = signal.SIGSTOP
            elif action == "resume":
                self._paused.discard(goal_id)
                sig = signal.SIGCONT
            elif action == "stop":
                self._stop_requested.add(goal_id)
                self._paused.discard(goal_id)
                sig = signal.SIGTERM
            else:
                raise ValueError("unsupported control action")
            for process in processes:
                try:
                    if action == "stop":
                        os.killpg(process.pid, signal.SIGCONT)
                    os.killpg(process.pid, sig)
                except OSError:
                    continue
            self._write_job_snapshot(goal_id)
            return True

    def status(self, goal_id: str) -> dict[str, Any] | None:
        with self._mutex:
            thread = self._threads.get(goal_id)
            if thread is None:
                return None
            processes = self._processes.get(goal_id, {})
            return {
                "alive": thread.is_alive(),
                "pids": [process.pid for process in processes.values() if process.poll() is None],
                "active_nodes": sorted(node_id for node_id, process in processes.items() if process.poll() is None),
                "paused": goal_id in self._paused,
                "channel": "codex",
            }
