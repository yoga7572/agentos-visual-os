from __future__ import annotations

import json
import os
import re
import socket
import time
from collections import Counter
from pathlib import Path
from typing import Any

from server.contracts import SourceResult

DEFAULT_AGENTOS_ROOTS = [Path.home() / "agentos-engine"]
LOCAL_PLATFORM_ROOT = Path(__file__).resolve().parents[2] / "var" / "platform"
DEFAULT_SCAN_FILE_LIMIT = 5000
DEFAULT_SCAN_SECONDS = 1.0
INDEX_MAX_DEPTH = 4
FIELD_MAPPING_NOTE = "schema 源码推断，首个活体后复核"
DURABLE_SCHEMA_VERSION = "agentos.durable.v1"
DURABLE_STATES = {"running", "paused", "crashed", "completed", "failed"}
DURABLE_HEALTH = {"ok", "stale_heartbeat", "pid_dead", "pid_alive_but_stale", "unknown"}
DURABLE_PAUSE_KINDS = {"gate", "quota", None}
DURABLE_NODE_STATES = {"pending", "running", "done", "failed", "skipped", "paused_quota"}
DURABLE_NEXT_ACTIONS = {
    "wait_for_answer",
    "recompile_with_answers",
    "resume_workflow",
    "rerun_without_cache",
    "inspect_crash",
    "done",
    "inspect_failure",
}
KEY_FIELDS = {
    "schema_version",
    "plan_id",
    "runTag",
    "runRoot",
    "artifacts_dir",
    "plan_path",
    "plan_sha256",
    "compiler_path",
    "compiler_sha256",
    "compiled_path",
    "compiled_sha256",
    "generation",
    "workflow_run_id",
    "state",
    "health",
    "pause_kind",
    "pid",
    "host",
    "started_at",
    "updated_at",
    "heartbeat_at",
    "heartbeat_ttl_s",
    "current_layer",
    "current_nodes",
    "last_completed_layer",
    "node_status",
    "artifacts",
    "pending_gates",
    "paused_envelope_path",
    "last_error",
    "last_return_envelope",
    "next_action",
}
NODE_SUMMARY_KEYS = ("done", "failed", "running", "pending")
GATE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_GATE_FILE_BYTES = 128 * 1024
MAX_GATE_OPTIONS = 20
PLATFORM_NON_RUNNING_STATES = {
    "NEEDS_CLARIFICATION",
    "PENDING_APPROVAL",
    "APPROVED",
    "COMPILE_FAILED",
    "COMPILE_BLOCKED",
    "READY_TO_LAUNCH",
    "READY_TO_RESUME",
    "AWAITING_MANUAL_START",
    "PROCESS_EXITED_UNVERIFIED",
    "REJECTED",
    "FILED",
    "ARCHIVED",
}


def _roots_from_env() -> list[Path]:
    raw = os.environ.get("AGENTOS_RUNS_ROOTS")
    if not raw:
        roots = list(DEFAULT_AGENTOS_ROOTS)
        if LOCAL_PLATFORM_ROOT.is_dir():
            roots.append(LOCAL_PLATFORM_ROOT)
        return roots
    return [Path(part).expanduser() for part in raw.split(os.pathsep) if part.strip()]


def _read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _safe_stat_mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _iso_from_mtime(path: Path) -> str | None:
    mtime = _safe_stat_mtime(path)
    if mtime is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(mtime))


def _path_text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value
    return None


def _resolved(path: Path) -> Path:
    return path.expanduser().resolve(strict=False)


def _is_under_any_root(resolved_path: Path, resolved_roots: list[Path]) -> bool:
    return any(resolved_path.is_relative_to(root) for root in resolved_roots)


def _json_preview(value: Any, limit: int = 200) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = value
    elif isinstance(value, dict) and isinstance(value.get("message_redacted"), str):
        text = value["message_redacted"]
    else:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return text[:limit]


def _node_summary(node_status: Any) -> dict[str, int]:
    counts = Counter(node_status.values()) if isinstance(node_status, dict) else Counter()
    return {key: int(counts.get(key, 0)) for key in NODE_SUMMARY_KEYS}


def _pending_gate_names(pending_gates: Any) -> list[str]:
    if not isinstance(pending_gates, list):
        return []
    return [str(item) for item in pending_gates if item is not None]


def _bounded_text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text[:limit] if text else None


def _project_gate_options(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list):
        return []
    options: list[dict[str, str]] = []
    for raw in value[:MAX_GATE_OPTIONS]:
        if not isinstance(raw, dict):
            continue
        option_id = _bounded_text(raw.get("id"), 120)
        label = _bounded_text(raw.get("label"), 240)
        if option_id is None or label is None:
            continue
        item = {"id": option_id, "label": label}
        note = _bounded_text(raw.get("note"), 500)
        if note is not None:
            item["note"] = note
        options.append(item)
    return options


def _gate_items(run_root: Path, pending_gate_names: list[str], errors: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Project only the fields needed by the approval UI from gate questions."""
    resolved_root = _resolved(run_root)
    items: list[dict[str, Any]] = []
    for gate_id in pending_gate_names:
        if not GATE_ID_RE.fullmatch(gate_id):
            errors.append({"error_code": "parse_error", "reason": f"invalid pending gate id: {gate_id[:80]}"})
            continue
        question_path = run_root / "_gates" / f"{gate_id}.question.json"
        try:
            resolved_question = question_path.resolve(strict=True)
            if not resolved_question.is_relative_to(resolved_root):
                raise PermissionError("gate question escaped runRoot")
            if resolved_question.stat().st_size > MAX_GATE_FILE_BYTES:
                raise ValueError("gate question exceeds size limit")
            loaded = _read_json(resolved_question)
        except FileNotFoundError:
            # A durable checkpoint can become visible just before question.json.
            items.append({"gate_id": gate_id, "status": "question_pending", "options": []})
            continue
        except PermissionError as exc:
            errors.append({"error_code": "permission_denied", "path": str(question_path), "reason": str(exc)})
            continue
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            errors.append({"error_code": "parse_error", "path": str(question_path), "reason": f"gate question parse failed: {exc.__class__.__name__}"})
            continue
        if not isinstance(loaded, dict) or loaded.get("gate_id") != gate_id:
            errors.append({"error_code": "schema_drift", "path": str(question_path), "reason": "gate question gate_id mismatch"})
            continue
        items.append(
            {
                "gate_id": gate_id,
                "status": "waiting",
                "gate_type": _bounded_text(loaded.get("gate_type"), 80),
                "question": _bounded_text(loaded.get("question"), 1000),
                "context_summary": _bounded_text(loaded.get("context_summary"), 1600),
                "options": _project_gate_options(loaded.get("options")),
            }
        )
    return items


def _platform_goal_state(run_root: Path) -> str | None:
    """Read the adjacent platform state that disambiguates compile from execute."""
    try:
        goal_path = run_root.parent.parent / "goal.json"
        loaded = _read_json(goal_path)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(loaded, dict) or loaded.get("schema_version") != "agentos.goal.v1":
        return None
    state = loaded.get("state")
    return state if isinstance(state, str) and len(state) <= 80 else None


def _pid_alive(pid: Any) -> bool | None:
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _local_hostnames() -> set[str]:
    names = {socket.gethostname(), socket.getfqdn()}
    try:
        names.add(os.uname().nodename)
    except AttributeError:
        pass
    return {name for name in names if name}


def _panel_health(ledger: dict[str, Any], now_ms: float, local_hostnames: set[str]) -> str:
    if ledger.get("state") != "running":
        return "ok"
    host = ledger.get("host")
    if isinstance(host, str) and host and host not in local_hostnames:
        return "unknown(remote)"
    heartbeat_at = ledger.get("heartbeat_at")
    if not isinstance(heartbeat_at, str) or not heartbeat_at:
        return "unknown"
    try:
        beat_ms = _parse_iso_ms(heartbeat_at)
    except ValueError:
        return "unknown"
    ttl_s = ledger.get("heartbeat_ttl_s")
    if not isinstance(ttl_s, int) or ttl_s <= 0:
        ttl_s = 180
    if now_ms - beat_ms <= ttl_s * 1000:
        return "ok"
    if _pid_alive(ledger.get("pid")) is False:
        return "pid_dead"
    return "stale_heartbeat"


def _parse_iso_ms(value: str) -> float:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        from datetime import datetime

        return datetime.fromisoformat(text).timestamp() * 1000
    except ValueError as exc:
        raise ValueError("bad iso timestamp") from exc


def _schema_errors(ledger: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(ledger, dict):
        return ["_durable.json: must be an object"]
    for field in sorted(KEY_FIELDS):
        if field not in ledger:
            errors.append(f"{field}: is required")
    if ledger.get("schema_version") != DURABLE_SCHEMA_VERSION:
        errors.append("schema_version: must be agentos.durable.v1")
    if "state" in ledger and ledger.get("state") not in DURABLE_STATES:
        errors.append("state: invalid")
    if "health" in ledger and ledger.get("health") not in DURABLE_HEALTH:
        errors.append("health: invalid")
    if "pause_kind" in ledger and ledger.get("pause_kind") not in DURABLE_PAUSE_KINDS:
        errors.append("pause_kind: invalid")
    if "heartbeat_ttl_s" in ledger and (not isinstance(ledger.get("heartbeat_ttl_s"), int) or ledger.get("heartbeat_ttl_s") <= 0):
        errors.append("heartbeat_ttl_s: invalid")
    if "current_layer" in ledger and not isinstance(ledger.get("current_layer"), int):
        errors.append("current_layer: invalid")
    node_status = ledger.get("node_status")
    if "node_status" in ledger and not isinstance(node_status, dict):
        errors.append("node_status: must be an object")
    elif isinstance(node_status, dict):
        for node_id, status in node_status.items():
            if status not in DURABLE_NODE_STATES:
                errors.append(f"node_status.{node_id}: invalid")
    if "pending_gates" in ledger and not isinstance(ledger.get("pending_gates"), list):
        errors.append("pending_gates: must be an array")
    next_action = ledger.get("next_action")
    if "next_action" in ledger and not isinstance(next_action, dict):
        errors.append("next_action: must be an object")
    elif isinstance(next_action, dict) and next_action.get("kind") not in DURABLE_NEXT_ACTIONS:
        errors.append("next_action.kind: invalid")
    return errors


def _gate_summary(run_root: Path, errors: list[dict[str, Any]]) -> dict[str, Any] | None:
    rows: list[Any] = []
    try:
        audit_paths = sorted(run_root.glob("*.gate-audit.json"))
    except OSError as exc:
        errors.append({"error_code": "parse_error", "path": str(run_root), "reason": f"gate audit scan failed: {exc.__class__.__name__}"})
        return None
    for path in audit_paths:
        try:
            loaded = _read_json(path)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            errors.append({"error_code": "parse_error", "path": str(path), "reason": f"gate audit parse failed: {exc.__class__.__name__}"})
            continue
        if isinstance(loaded, list):
            rows.extend(loaded)
        else:
            errors.append({"error_code": "parse_error", "path": str(path), "reason": "gate audit must be an array"})
    if not rows:
        return None
    selected_rules = sorted(
        {
            str(row.get("rule"))
            for row in rows
            if isinstance(row, dict) and row.get("selected") is True and isinstance(row.get("rule"), str)
        }
    )
    suppressed_count = sum(1 for row in rows if isinstance(row, dict) and row.get("suppressed") is True)
    return {"total": len(rows), "suppressed": suppressed_count, "selected_rules": selected_rules}


def _project_durable(ledger: dict[str, Any], durable_path: Path, now_ms: float, local_hostnames: set[str], errors: list[dict[str, Any]]) -> dict[str, Any]:
    pending_gate_names = _pending_gate_names(ledger.get("pending_gates"))
    next_action = ledger.get("next_action") if isinstance(ledger.get("next_action"), dict) else {}
    run_root_text = _path_text(ledger.get("runRoot")) or str(durable_path.parent)
    item: dict[str, Any] = {
        "kind": "durable",
        "runTag": ledger.get("runTag"),
        "plan_id": ledger.get("plan_id"),
        "state": ledger.get("state"),
        "panel_health": _panel_health(ledger, now_ms, local_hostnames),
        "ledger_health": ledger.get("health"),
        "pause_kind": ledger.get("pause_kind"),
        "current_layer": ledger.get("current_layer"),
        "node_status": _node_summary(ledger.get("node_status")),
        "pending_gates_count": len(pending_gate_names),
        "pending_gates": pending_gate_names,
        "gate_items": _gate_items(Path(run_root_text), pending_gate_names, errors),
        "next_action": {
            "kind": next_action.get("kind"),
            "reason": next_action.get("reason"),
        },
        "updated_at": ledger.get("updated_at"),
        "heartbeat_at": ledger.get("heartbeat_at"),
        "runRoot": run_root_text,
    }
    gates = _gate_summary(Path(run_root_text), errors)
    if gates is not None:
        item["gates"] = gates
    last_error = _json_preview(ledger.get("last_error"), 200)
    if last_error:
        item["last_error"] = last_error
    platform_state = _platform_goal_state(Path(run_root_text))
    if platform_state is not None:
        item["platform_state"] = platform_state
        if platform_state in PLATFORM_NON_RUNNING_STATES:
            item["state"] = platform_state.lower()
            item["panel_health"] = "ok"
    return item


def _project_legacy(status_path: Path) -> dict[str, Any]:
    loaded = _read_json(status_path)
    node_status = loaded if isinstance(loaded, dict) else {}
    return {
        "kind": "legacy",
        "runTag": status_path.parent.name,
        "plan_id": None,
        "state": "legacy",
        "panel_health": "unknown(legacy)",
        "ledger_health": None,
        "pause_kind": None,
        "current_layer": None,
        "node_status": _node_summary(node_status),
        "pending_gates_count": 0,
        "pending_gates": [],
        "gate_items": [],
        "next_action": {"kind": None, "reason": "legacy _status.json only"},
        "updated_at": _iso_from_mtime(status_path),
        "heartbeat_at": None,
        "runRoot": str(status_path.parent),
    }


class _Budget:
    def __init__(self, max_files: int, max_seconds: float) -> None:
        self.max_files = max_files
        self.max_seconds = max_seconds
        self.start = time.monotonic()
        self.files_seen = 0
        self.partial = False
        self.reason = ""

    def count_files(self, count: int) -> bool:
        self.files_seen += count
        if self.files_seen > self.max_files:
            self.partial = True
            self.reason = f"scan file limit exceeded: {self.files_seen}>{self.max_files}"
            return False
        return self.within_time()

    def within_time(self) -> bool:
        elapsed = time.monotonic() - self.start
        if elapsed > self.max_seconds:
            self.partial = True
            self.reason = f"scan time limit exceeded: {elapsed:.3f}s>{self.max_seconds:.3f}s"
            return False
        return True

    @property
    def scan_ms(self) -> int:
        return int((time.monotonic() - self.start) * 1000)


class AgentosRunsAdapter:
    id = "agentos-runs"
    interval = 10

    def __init__(
        self,
        roots: list[str | Path] | None = None,
        max_files: int = DEFAULT_SCAN_FILE_LIMIT,
        max_seconds: float = DEFAULT_SCAN_SECONDS,
    ) -> None:
        self.roots = [Path(root).expanduser() for root in (roots if roots is not None else _roots_from_env())]
        self._resolved_roots = [_resolved(root) for root in self.roots]
        self.max_files = max_files
        self.max_seconds = max_seconds

    def _append_outside_root_error(self, path: Path, errors: list[dict[str, Any]], entry_path: Path | None = None) -> None:
        resolved = _resolved(path)
        error: dict[str, Any] = {
            "error_code": "permission_denied",
            "reason": f"runRoot outside configured roots: {resolved}",
        }
        if entry_path is not None:
            error["path"] = str(entry_path)
        errors.append(error)

    def _is_configured_root_path(self, path: Path) -> bool:
        return _is_under_any_root(_resolved(path), self._resolved_roots)

    def collect(self) -> SourceResult:
        budget = _Budget(self.max_files, self.max_seconds)
        items: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        seen_durables: set[str] = set()
        local_hostnames = _local_hostnames()
        now_ms = time.time() * 1000

        for root in self.roots:
            if not budget.within_time():
                break
            if not root.exists() or not root.is_dir():
                errors.append({"error_code": "permission_denied", "path": str(root), "reason": "root not readable"})
                continue
            self._collect_indexes(root, budget, seen_durables, items, errors, now_ms, local_hostnames)
            if budget.partial:
                break
            self._collect_legacy(root, budget, items, errors)
            if budget.partial:
                break

        if budget.partial:
            errors.append({"error_code": "truncated", "reason": budget.reason})

        data = {
            "items": items,
            "count": len(items),
            "roots": [str(root) for root in self.roots],
            "scan_ms": budget.scan_ms,
            "files_seen": budget.files_seen,
            "field_mapping_note": FIELD_MAPPING_NOTE,
        }
        if errors:
            data["errors"] = errors

        if budget.partial:
            return SourceResult.truncated("agentos run scan truncated", data=data)
        if errors:
            code = "schema_drift" if any(item.get("error_code") == "schema_drift" for item in errors) else "parse_error"
            return SourceResult(status="degraded", error_code=code, reason="one or more agentos run entries failed to parse", partial=True, data=data)
        if not items:
            return SourceResult.empty("no agentos runs discovered", data=data)
        return SourceResult(status="ok", reason="agentos runs collected", data=data)

    def _collect_indexes(
        self,
        root: Path,
        budget: _Budget,
        seen_durables: set[str],
        items: list[dict[str, Any]],
        errors: list[dict[str, Any]],
        now_ms: float,
        local_hostnames: set[str],
    ) -> None:
        root_depth = len(root.resolve(strict=False).parts)
        for dirpath, dirnames, filenames in os.walk(root):
            current = Path(dirpath)
            depth = len(current.resolve(strict=False).parts) - root_depth
            if depth >= INDEX_MAX_DEPTH:
                dirnames[:] = []
            if not budget.count_files(len(filenames)):
                break
            if current.name == "_runs":
                for filename in sorted(filenames):
                    if not filename.endswith(".json"):
                        continue
                    self._collect_index_file(current / filename, seen_durables, items, errors, now_ms, local_hostnames)
            if budget.partial:
                break

    def _collect_index_file(
        self,
        index_path: Path,
        seen_durables: set[str],
        items: list[dict[str, Any]],
        errors: list[dict[str, Any]],
        now_ms: float,
        local_hostnames: set[str],
    ) -> None:
        try:
            index = _read_json(index_path)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            errors.append({"error_code": "parse_error", "path": str(index_path), "reason": f"index parse failed: {exc.__class__.__name__}"})
            return
        if not isinstance(index, dict):
            errors.append({"error_code": "parse_error", "path": str(index_path), "reason": "index must be an object"})
            return
        durable_text = _path_text(index.get("durable_path"))
        run_root_text = _path_text(index.get("runRoot"))
        run_root_path = Path(run_root_text) if run_root_text else None
        durable_path = Path(durable_text) if durable_text else (run_root_path / "_durable.json" if run_root_path else None)
        if durable_path is None:
            errors.append({"error_code": "parse_error", "path": str(index_path), "reason": "index missing durable_path/runRoot"})
            return
        for candidate in (path for path in (run_root_path, durable_path) if path is not None):
            if not self._is_configured_root_path(candidate):
                self._append_outside_root_error(candidate, errors, index_path)
                return
        key = str(_resolved(durable_path))
        if key in seen_durables:
            return
        seen_durables.add(key)
        try:
            ledger = _read_json(durable_path)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            errors.append({"error_code": "parse_error", "path": str(durable_path), "reason": f"durable parse failed: {exc.__class__.__name__}"})
            return
        schema_errors = _schema_errors(ledger)
        if schema_errors:
            errors.append({"error_code": "schema_drift", "path": str(durable_path), "reason": "; ".join(schema_errors[:5])})
            return
        ledger_run_root_text = _path_text(ledger.get("runRoot"))
        if ledger_run_root_text and not self._is_configured_root_path(Path(ledger_run_root_text)):
            self._append_outside_root_error(Path(ledger_run_root_text), errors, index_path)
            return
        items.append(_project_durable(ledger, durable_path, now_ms, local_hostnames, errors))

    def _collect_legacy(self, root: Path, budget: _Budget, items: list[dict[str, Any]], errors: list[dict[str, Any]]) -> None:
        for records_rel in (Path("records"), Path("mission-route") / "records"):
            records_dir = root / records_rel
            if not budget.within_time() or not records_dir.is_dir():
                continue
            try:
                children = sorted(records_dir.iterdir(), key=lambda path: path.name)
            except OSError as exc:
                errors.append({"error_code": "permission_denied", "path": str(records_dir), "reason": f"records unreadable: {exc.__class__.__name__}"})
                continue
            for child in children:
                if not child.is_dir():
                    continue
                status_path = child / "_status.json"
                if not status_path.exists():
                    continue
                if not budget.count_files(1):
                    return
                if not self._is_configured_root_path(status_path):
                    self._append_outside_root_error(status_path, errors, status_path)
                    continue
                try:
                    items.append(_project_legacy(status_path))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                    errors.append({"error_code": "parse_error", "path": str(status_path), "reason": f"legacy status parse failed: {exc.__class__.__name__}"})
