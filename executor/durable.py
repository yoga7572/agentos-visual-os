from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any, Mapping

from executor.io import append_ndjson, atomic_write_json, locked, read_json, sha256_bytes, utc_now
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
DURABLE_SCHEMA_FIELDS = {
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
MUTABLE_FIELDS = {
    "artifacts",
    "codex_threads",
    "current_layer",
    "current_nodes",
    "execution_channel",
    "effective_policies",
    "generation",
    "health",
    "heartbeat_at",
    "host",
    "last_completed_layer",
    "last_error",
    "last_return_envelope",
    "next_action",
    "node_status",
    "pause_kind",
    "paused_envelope_path",
    "pending_gates",
    "pid",
    "provider_sessions",
    "started_at",
    "state",
    "token_usage",
    "workflow_run_id",
}
MERGE_FIELDS = {"artifacts", "codex_threads", "effective_policies", "node_status", "provider_sessions", "token_usage"}
WRITER_RE = re.compile(r"^[a-z0-9_.-]{1,80}$")


def _redact_durable_secret(value: str) -> str:
    value = re.sub(r"://([^:/@\s]+):[^@\s]+@", r"://\1:[REDACTED]@", value)
    value = re.sub(r"\bBearer\s+[A-Za-z0-9._~+/=:-]+", "Bearer [REDACTED]", value, flags=re.IGNORECASE)
    value = re.sub(
        r"\bAuthorization\s*:\s*(?:Bearer\s*)?[A-Za-z0-9._~+/=:-]+",
        "Authorization: [REDACTED]",
        value,
        flags=re.IGNORECASE,
    )
    value = re.sub(
        r"\b(password|token|api[_-]?key|secret|cookie)\s*[:=]\s*[^\s,;\"'}]+",
        lambda match: f"{match.group(1)}=[REDACTED]",
        value,
        flags=re.IGNORECASE,
    )
    value = re.sub(r"\bsk-[A-Za-z0-9_-]+\b", "[REDACTED]", value)
    return re.sub(r"\bghp_[A-Za-z0-9_]+\b", "[REDACTED]", value)


def _contains_unredacted_secret(value: Any) -> bool:
    if isinstance(value, str):
        return _redact_durable_secret(value) != value
    if isinstance(value, list):
        return any(_contains_unredacted_secret(item) for item in value)
    if isinstance(value, dict):
        return any(_contains_unredacted_secret(item) for item in value.values())
    return False


def validate_durable_ledger(ledger: Any) -> list[str]:
    if not isinstance(ledger, dict):
        return ["_durable.json: must be an object"]
    errors = [f"{field}: is required" for field in sorted(DURABLE_SCHEMA_FIELDS - ledger.keys())]
    if ledger.get("schema_version") != DURABLE_SCHEMA_VERSION:
        errors.append("schema_version: must be agentos.durable.v1")
    if ledger.get("state") not in DURABLE_STATES:
        errors.append("state: invalid")
    if ledger.get("health") not in DURABLE_HEALTH:
        errors.append("health: invalid")
    if ledger.get("pause_kind") not in DURABLE_PAUSE_KINDS:
        errors.append("pause_kind: invalid")
    if type(ledger.get("generation")) is not int or ledger["generation"] < 1:
        errors.append("generation: invalid")
    if type(ledger.get("heartbeat_ttl_s")) is not int or ledger["heartbeat_ttl_s"] <= 0:
        errors.append("heartbeat_ttl_s: invalid")
    for field in ("current_layer", "last_completed_layer"):
        if type(ledger.get(field)) is not int:
            errors.append(f"{field}: invalid")
    for field in ("current_nodes", "pending_gates"):
        if not isinstance(ledger.get(field), list):
            errors.append(f"{field}: invalid")
    statuses = ledger.get("node_status")
    if not isinstance(statuses, dict):
        errors.append("node_status: invalid")
    else:
        errors.extend(
            f"node_status.{node_id}: invalid status {status}"
            for node_id, status in statuses.items()
            if status not in DURABLE_NODE_STATES
        )
    for field in ("artifacts", "last_return_envelope", "next_action"):
        if not isinstance(ledger.get(field), dict):
            errors.append(f"{field}: invalid")
    action = ledger.get("next_action")
    if isinstance(action, dict) and action.get("kind") not in DURABLE_NEXT_ACTIONS:
        errors.append("next_action.kind: invalid")
    for field in ("last_error", "next_action"):
        if _contains_unredacted_secret(ledger.get(field)):
            errors.append(f"{field}: contains unredacted secret material")
    return errors


def mutate_durable(run_root: Path, patch: Mapping[str, Any], *, writer: str) -> dict[str, Any]:
    """Serialize sidecar mutations as fresh-read, scoped-patch, validate, atomic-write."""
    if not WRITER_RE.fullmatch(writer):
        raise ValueError("durable writer is invalid")
    unknown = set(patch) - MUTABLE_FIELDS
    if unknown:
        raise ValueError(f"durable patch contains non-mutable fields: {', '.join(sorted(unknown))}")
    durable_path = run_root / "_durable.json"
    with locked(run_root / "_durable.sidecar.lock"):
        current = read_json(durable_path)
        if current.get("schema_version") != DURABLE_SCHEMA_VERSION:
            raise ValueError("unknown durable schema; sidecar mutation refused")
        next_ledger = copy.deepcopy(current)
        for field, value in patch.items():
            if field in MERGE_FIELDS and isinstance(value, dict):
                merged = copy.deepcopy(current.get(field)) if isinstance(current.get(field), dict) else {}
                merged.update(copy.deepcopy(value))
                next_ledger[field] = merged
            else:
                next_ledger[field] = copy.deepcopy(value)
        next_ledger["updated_at"] = utc_now()
        next_ledger["sidecar_revision"] = int(current.get("sidecar_revision", 0)) + 1
        errors = validate_durable_ledger(next_ledger)
        if errors:
            raise ValueError("durable mutation refused: " + "; ".join(errors))
        atomic_write_json(durable_path, next_ledger)
        if set(patch) != {"heartbeat_at"}:
            payload = atomic_payload(next_ledger)
            append_ndjson(
                run_root / "_durable.history.jsonl",
                {
                    "schema_version": "agentos.durable-mutation.v1",
                    "revision": next_ledger["sidecar_revision"],
                    "writer": writer,
                    "committed_at": next_ledger["updated_at"],
                    "ledger_sha256": sha256_bytes(payload),
                    "ledger": next_ledger,
                },
            )
        return next_ledger


def atomic_payload(ledger: Mapping[str, Any]) -> bytes:
    return (json.dumps(ledger, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
