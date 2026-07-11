from __future__ import annotations

import hashlib
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from executor.config import ExecutorConfig
from executor.io import append_ndjson, atomic_write_json, locked, read_json, read_ndjson_tail, sha256_file, utc_now
from executor.plans import build_plan, validate_plan_safety
from executor.router import classify_goal
from server.redact import redact_json, redact_string


GOAL_ID_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789-")
TERMINAL_STATES = {"ARCHIVED", "REJECTED", "FAILED"}
FINAL_DISPLAY_STATES = TERMINAL_STATES | {"COMPLETED", "FILED"}
ALLOWED_TRANSITIONS = {
    "NEEDS_CLARIFICATION": {"PENDING_APPROVAL", "REJECTED"},
    "PENDING_APPROVAL": {"APPROVED", "REJECTED", "DRAFT_FAILED"},
    "APPROVED": {"READY_TO_LAUNCH", "COMPILE_FAILED", "COMPILE_BLOCKED", "REJECTED"},
    "COMPILE_FAILED": {"PENDING_APPROVAL", "APPROVED", "REJECTED"},
    "COMPILE_BLOCKED": {"PENDING_APPROVAL", "APPROVED", "REJECTED"},
    "READY_TO_LAUNCH": {"AWAITING_MANUAL_START", "RUNNING", "REJECTED"},
    "AWAITING_MANUAL_START": {"RUNNING", "STOP_REQUESTED", "REJECTED"},
    "RUNNING": {"PAUSE_REQUESTED", "PAUSED_BY_USER", "STOP_REQUESTED", "PAUSED_AT_GATE", "PAUSED_QUOTA", "PROCESS_EXITED_UNVERIFIED", "CRASHED", "COMPLETED", "FAILED"},
    "PAUSE_REQUESTED": {"PAUSED_BY_USER", "RUNNING", "STOP_REQUESTED", "CRASHED"},
    "PAUSED_BY_USER": {"RUNNING", "RESUME_REQUESTED", "STOP_REQUESTED", "FAILED"},
    "RESUME_REQUESTED": {"RUNNING", "STOP_REQUESTED", "CRASHED"},
    "STOP_REQUESTED": {"STOPPED", "FAILED", "CRASHED"},
    "STOPPED": {"READY_TO_RESUME", "REJECTED"},
    "PAUSED_AT_GATE": {"READY_TO_RESUME", "STOP_REQUESTED", "FAILED"},
    "PAUSED_QUOTA": {"READY_TO_RESUME", "STOP_REQUESTED", "FAILED"},
    "READY_TO_RESUME": {"AWAITING_MANUAL_START", "RUNNING", "FAILED"},
    "PROCESS_EXITED_UNVERIFIED": {"RUNNING", "PAUSED_AT_GATE", "PAUSED_QUOTA", "CRASHED", "COMPLETED", "FAILED"},
    "CRASHED": {"READY_TO_RESUME", "FAILED"},
    "COMPLETED": {"FILED", "ARCHIVED"},
    "FILED": {"ARCHIVED"},
}


def _goal_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"g-{stamp}-{secrets.token_hex(4)}"


def _safe_goal_id(value: str) -> str:
    if not 8 <= len(value) <= 64 or any(char not in GOAL_ID_CHARS for char in value):
        raise ValueError("invalid goal id")
    return value


def _title_ngrams(value: str) -> set[str]:
    normalized = re.sub(r"\s+", "", value.lower())
    return {normalized[index : index + 2] for index in range(max(0, len(normalized) - 1))}


class GoalStore:
    def __init__(self, config: ExecutorConfig, *, knowledge: Any | None = None) -> None:
        self.config = config
        self.knowledge = knowledge
        self.root = config.data_root
        self.goals_root = self.root / "goals"
        self.audit_root = self.root / "audit"
        self.index_path = self.root / "index" / "goals.json"
        self.goals_root.mkdir(parents=True, exist_ok=True, mode=0o700)

    def _wiki_context(self, query: str) -> dict[str, Any]:
        unavailable = {"status": "unavailable", "mode": "disabled", "results": []}
        if not self.config.wiki_goal_context_enabled or self.knowledge is None:
            return unavailable
        try:
            status = self.knowledge.status()
            if not status.get("qmd_available") or not status.get("vault_available"):
                return {**unavailable, "mode": "qmd-or-vault-unavailable"}
            result = self.knowledge.search_wiki(query, limit=3, timeout_s=8)
        except (OSError, ValueError):
            return {**unavailable, "mode": "search-failed"}
        return {
            "status": "ready",
            "mode": result.get("mode", "unknown"),
            "collection": result.get("collection"),
            "results": list(result.get("results") or [])[:3],
        }

    def goal_dir(self, goal_id: str) -> Path:
        goal_id = _safe_goal_id(goal_id)
        path = self.goals_root / goal_id
        resolved_root = self.goals_root.resolve(strict=True)
        resolved = path.resolve(strict=False)
        if not resolved.is_relative_to(resolved_root):
            raise ValueError("goal path escaped goals root")
        return path

    def _goal_path(self, goal_id: str) -> Path:
        return self.goal_dir(goal_id) / "goal.json"

    def _audit(self, goal_id: str, *, actor: str, action: str, risk: str, result: str, artifact_path: Path | None = None, details: dict[str, Any] | None = None) -> None:
        event: dict[str, Any] = {
            "ts": utc_now(),
            "actor": actor,
            "action": action,
            "goal_id": goal_id,
            "risk": risk,
            "result": result,
        }
        if artifact_path is not None and artifact_path.exists() and artifact_path.is_file():
            event["artifact_path"] = redact_string(str(artifact_path))
            event["sha256"] = sha256_file(artifact_path)
        if details:
            event["details"] = redact_json(details)
        day = event["ts"][:10]
        append_ndjson(self.goal_dir(goal_id) / "audit.ndjson", event)
        append_ndjson(self.audit_root / f"{day}.ndjson", event)

    def create(self, raw_goal: str, project_root: str | Path | None = None) -> dict[str, Any]:
        if not isinstance(raw_goal, str) or not raw_goal.strip():
            raise ValueError("goal is required")
        raw_bytes = raw_goal.encode("utf-8")
        if len(raw_bytes) > 32 * 1024:
            raise ValueError("goal exceeds 32 KiB")
        project = self.config.validate_project_root(project_root)
        goal_id = _goal_id()
        goal_dir = self.goal_dir(goal_id)
        redacted = redact_string(raw_goal.strip())
        envelope = classify_goal(redacted)
        envelope["wiki_context"] = self._wiki_context(redacted)
        target_grams = _title_ngrams(redacted)
        candidates = []
        try:
            indexed = read_json(self.index_path).get("goals", []) if self.index_path.exists() else []
        except (OSError, ValueError):
            indexed = []
        previous_goals = indexed if isinstance(indexed, list) else []
        for previous in previous_goals:
            if not isinstance(previous, dict):
                continue
            previous_grams = _title_ngrams(str(previous.get("redacted_title", "")))
            union = target_grams | previous_grams
            score = len(target_grams & previous_grams) / len(union) if union else 0
            if score >= 0.12:
                candidates.append(
                    {
                        "goal_id": previous.get("goal_id"),
                        "redacted_title": previous.get("redacted_title"),
                        "state": previous.get("state"),
                        "route": previous.get("route"),
                        "similarity": round(score, 3),
                    }
                )
        candidates.sort(key=lambda item: item["similarity"], reverse=True)
        envelope["candidates"] = candidates[:5]
        state = "NEEDS_CLARIFICATION" if envelope["open_questions"] else "PENDING_APPROVAL"
        run_tag = goal_id
        now = utc_now()
        goal = {
            "schema_version": "agentos.goal.v1",
            "goal_id": goal_id,
            "redacted_title": redacted[:240],
            "raw_sha256": hashlib.sha256(raw_bytes).hexdigest(),
            "state": state,
            "route": envelope["route"],
            "risk": envelope["risk"],
            "runTag": run_tag,
            "project_root": str(project),
            "created_by": "user",
            "created_at": now,
            "updated_at": now,
            "revision": 1,
            "plan_version": 0,
        }
        plan = build_plan(
            self.config,
            envelope=envelope,
            redacted_goal=redacted,
            goal_id=goal_id,
            run_tag=run_tag,
            goal_dir=goal_dir,
            project_root=project,
        )
        if plan is not None:
            validate_plan_safety(plan, goal_dir=goal_dir, project_root=project)
            goal_dir.mkdir(mode=0o700)
            atomic_write_json(goal_dir / "plan.draft.json", plan)
            envelope["template"] = str(self.config.template_path(envelope["template_kind"]))
        else:
            goal_dir.mkdir(mode=0o700)
            envelope["template"] = None
        atomic_write_json(goal_dir / "envelope.json", envelope)
        atomic_write_json(goal_dir / "goal.json", goal)
        self._audit(goal_id, actor="human", action="goal.created", risk=goal["risk"], result="ok", artifact_path=goal_dir / "goal.json")
        self._rebuild_index()
        return self.get(goal_id, include_plan=True)

    def get(self, goal_id: str, *, include_plan: bool = False) -> dict[str, Any]:
        goal = read_json(self._goal_path(goal_id))
        result = dict(goal)
        goal_dir = self.goal_dir(goal_id)
        envelope_path = goal_dir / "envelope.json"
        if envelope_path.exists():
            result["envelope"] = read_json(envelope_path)
        if include_plan:
            draft_path = goal_dir / "plan.draft.json"
            plan_path = goal_dir / "plan.json"
            if draft_path.exists():
                result["plan_draft"] = read_json(draft_path)
                result["plan_sha256"] = sha256_file(draft_path)
            if plan_path.exists():
                result["plan"] = read_json(plan_path)
        result["runtime"] = self.runtime_projection(goal_id)
        seal_path = goal_dir / "seal.json"
        if seal_path.exists():
            result["seal"] = read_json(seal_path)
        return result

    def list(self) -> list[dict[str, Any]]:
        rows = []
        for path in sorted(self.goals_root.glob("*/goal.json"), key=lambda item: item.lstat().st_mtime, reverse=True):
            try:
                goal = read_json(path)
                goal["runtime"] = self.runtime_projection(goal["goal_id"])
                rows.append(goal)
            except (OSError, ValueError, KeyError):
                continue
        return rows

    def runtime_projection(self, goal_id: str) -> dict[str, Any] | None:
        goal = read_json(self._goal_path(goal_id))
        run_root = self.goal_dir(goal_id) / "runs" / goal["runTag"]
        durable_path = run_root / "_durable.json"
        if not durable_path.exists():
            return None
        try:
            durable = read_json(durable_path)
        except (OSError, ValueError):
            return {"state": "unreadable", "durable_path": str(durable_path)}
        state = durable.get("state")
        effective = {
            "running": "RUNNING",
            "crashed": "CRASHED",
            "completed": "COMPLETED",
            "failed": "FAILED",
        }.get(state)
        if state == "paused":
            effective = "PAUSED_AT_GATE" if durable.get("pause_kind") == "gate" else "PAUSED_QUOTA"
        # The compiler initializes a running ledger before Workflow starts.
        # Do not present compile-only state as live execution.
        if goal.get("state") in FINAL_DISPLAY_STATES:
            effective = goal.get("state")
        elif state == "running" and goal.get("state") != "RUNNING":
            effective = goal.get("state")
        node_status = durable.get("node_status") if isinstance(durable.get("node_status"), dict) else {}
        counts = {name: sum(1 for value in node_status.values() if value == name) for name in ("pending", "running", "done", "failed", "skipped")}
        next_action = durable.get("next_action") if isinstance(durable.get("next_action"), dict) else {}
        last_error = durable.get("last_error") if isinstance(durable.get("last_error"), dict) else None
        return {
            "state": state,
            "effective_state": effective,
            "health": durable.get("health"),
            "heartbeat_at": durable.get("heartbeat_at"),
            "execution_channel": durable.get("execution_channel"),
            "current_layer": durable.get("current_layer"),
            "current_nodes": durable.get("current_nodes") if isinstance(durable.get("current_nodes"), list) else [],
            "last_completed_layer": durable.get("last_completed_layer"),
            "pause_kind": durable.get("pause_kind"),
            "pending_gates": durable.get("pending_gates") if isinstance(durable.get("pending_gates"), list) else [],
            "node_counts": counts,
            "node_status": node_status,
            "codex_threads": durable.get("codex_threads") if isinstance(durable.get("codex_threads"), dict) else {},
            "provider_sessions": durable.get("provider_sessions") if isinstance(durable.get("provider_sessions"), dict) else {},
            "token_usage": durable.get("token_usage") if isinstance(durable.get("token_usage"), dict) else {},
            "effective_policies": durable.get("effective_policies") if isinstance(durable.get("effective_policies"), dict) else {},
            "last_error": {
                "at": last_error.get("at"),
                "node_id": last_error.get("node_id"),
                "class": last_error.get("class"),
                "return_code": last_error.get("return_code"),
            } if last_error else None,
            "next_action": {"kind": next_action.get("kind"), "reason": next_action.get("reason")},
            "run_root": str(run_root),
            "execution_evidence": "durable+platform-state" if goal.get("state") == "RUNNING" else "compile-ledger-only" if state == "running" else "durable",
        }

    def update_plan(self, goal_id: str, plan: dict[str, Any], expected_sha256: str) -> dict[str, Any]:
        goal_dir = self.goal_dir(goal_id)
        goal = read_json(goal_dir / "goal.json")
        draft_path = goal_dir / "plan.draft.json"
        if not draft_path.exists() or sha256_file(draft_path) != expected_sha256:
            raise ValueError("plan draft changed; refresh before saving")
        project = Path(goal["project_root"])
        validate_plan_safety(plan, goal_dir=goal_dir, project_root=project)
        with locked(goal_dir / ".goal.lock"):
            atomic_write_json(draft_path, plan)
            self._touch(goal, "PENDING_APPROVAL", force=True)
            atomic_write_json(goal_dir / "goal.json", goal)
        self._audit(goal_id, actor="human", action="plan.updated", risk=goal["risk"], result="ok", artifact_path=draft_path)
        self._rebuild_index()
        return self.get(goal_id, include_plan=True)

    def approve(self, goal_id: str) -> dict[str, Any]:
        goal_dir = self.goal_dir(goal_id)
        goal = read_json(goal_dir / "goal.json")
        draft_path = goal_dir / "plan.draft.json"
        with locked(goal_dir / ".goal.lock"):
            if draft_path.exists():
                plan = read_json(draft_path)
                validate_plan_safety(plan, goal_dir=goal_dir, project_root=Path(goal["project_root"]))
                atomic_write_json(goal_dir / "plan.json", plan)
                version = int(goal.get("plan_version", 0)) + 1
                atomic_write_json(goal_dir / f"plan.v{version}.json", plan)
                meta = {
                    "schema_version": "agentos.plan-meta.v1",
                    "version": version,
                    "plan_sha256": sha256_file(goal_dir / "plan.json"),
                    "approved_by_user": True,
                    "approved_at": utc_now(),
                    "compiled_run_id": None,
                }
                atomic_write_json(goal_dir / f"plan.v{version}.meta.json", meta)
                goal["plan_version"] = version
            self._touch(goal, "APPROVED")
            atomic_write_json(goal_dir / "goal.json", goal)
        artifact = goal_dir / "plan.json" if (goal_dir / "plan.json").exists() else goal_dir / "envelope.json"
        self._audit(goal_id, actor="human", action="plan.approved", risk=goal["risk"], result="ok", artifact_path=artifact)
        self._rebuild_index()
        return self.get(goal_id, include_plan=True)

    def clarify(self, goal_id: str, answer: str) -> dict[str, Any]:
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError("clarification answer is required")
        goal_dir = self.goal_dir(goal_id)
        with locked(goal_dir / ".goal.lock"):
            goal = read_json(goal_dir / "goal.json")
            if goal["state"] != "NEEDS_CLARIFICATION":
                raise ValueError("goal is not waiting for clarification")
            combined = f"{goal['redacted_title']}；补充：{redact_string(answer.strip())}"
            envelope = classify_goal(combined)
            previous_envelope = read_json(goal_dir / "envelope.json")
            envelope["candidates"] = previous_envelope.get("candidates", [])
            envelope["wiki_context"] = self._wiki_context(combined)
            if envelope["open_questions"]:
                raise ValueError("clarification is still insufficient")
            project = Path(goal["project_root"])
            plan = build_plan(
                self.config,
                envelope=envelope,
                redacted_goal=combined[:2000],
                goal_id=goal_id,
                run_tag=goal["runTag"],
                goal_dir=goal_dir,
                project_root=project,
            )
            if plan is not None:
                validate_plan_safety(plan, goal_dir=goal_dir, project_root=project)
                atomic_write_json(goal_dir / "plan.draft.json", plan)
                envelope["template"] = str(self.config.template_path(envelope["template_kind"]))
            else:
                envelope["template"] = None
            atomic_write_json(goal_dir / "envelope.json", envelope)
            goal["route"] = envelope["route"]
            goal["risk"] = envelope["risk"]
            self._touch(goal, "PENDING_APPROVAL")
            atomic_write_json(goal_dir / "goal.json", goal)
        self._audit(goal_id, actor="human", action="goal.clarified", risk=goal["risk"], result="ok", artifact_path=goal_dir / "envelope.json")
        self._rebuild_index()
        return self.get(goal_id, include_plan=True)

    def set_state(self, goal_id: str, state: str, *, actor: str, action: str, result: str = "ok", artifact_path: Path | None = None, details: dict[str, Any] | None = None, force: bool = False) -> dict[str, Any]:
        goal_dir = self.goal_dir(goal_id)
        with locked(goal_dir / ".goal.lock"):
            goal = read_json(goal_dir / "goal.json")
            self._touch(goal, state, force=force)
            atomic_write_json(goal_dir / "goal.json", goal)
        self._audit(goal_id, actor=actor, action=action, risk=goal["risk"], result=result, artifact_path=artifact_path or goal_dir / "goal.json", details=details)
        self._rebuild_index()
        return self.get(goal_id, include_plan=True)

    def reject(self, goal_id: str, rationale: str) -> dict[str, Any]:
        return self.set_state(goal_id, "REJECTED", actor="human", action="goal.rejected", details={"rationale": rationale})

    def seal(self, goal_id: str, pointers: dict[str, Any], *, automation: str = "manual-pointers-only") -> dict[str, Any]:
        goal_dir = self.goal_dir(goal_id)
        goal = read_json(goal_dir / "goal.json")
        runtime = self.runtime_projection(goal_id)
        if goal["state"] != "COMPLETED" and (runtime or {}).get("effective_state") != "COMPLETED":
            raise ValueError("only a completed goal can be filed")
        seal = {
            "schema_version": "agentos.seal.v1",
            "sealed_at": utc_now(),
            "trellis_mem_key": redact_string(str(pointers["trellis_mem_key"]))[:500] if pointers.get("trellis_mem_key") else None,
            "memory_md_path": redact_string(str(pointers["memory_md_path"]))[:2000] if pointers.get("memory_md_path") else None,
            "wiki_page_paths": [redact_string(str(path))[:2000] for path in pointers.get("wiki_page_paths", [])[:20]],
            "retro_summary": redact_string(str(pointers.get("retro_summary", "")))[:2000],
            "automation": automation,
        }
        atomic_write_json(goal_dir / "seal.json", seal)
        return self.set_state(goal_id, "FILED", actor="human", action="goal.filed", details={"seal_path": str(goal_dir / "seal.json")}, force=True)

    def archive(self, goal_id: str) -> dict[str, Any]:
        goal = read_json(self._goal_path(goal_id))
        if goal["state"] not in {"COMPLETED", "FILED"}:
            raise ValueError("only completed or filed goals can be archived")
        return self.set_state(goal_id, "ARCHIVED", actor="human", action="goal.archived")

    def audit_events(self, goal_id: str, limit: int = 200) -> list[dict[str, Any]]:
        path = self.goal_dir(goal_id) / "audit.ndjson"
        if not path.exists():
            return []
        return read_ndjson_tail(path, limit=max(1, min(limit, 1000)))

    def record_event(
        self,
        goal_id: str,
        *,
        actor: str,
        action: str,
        result: str = "ok",
        artifact_path: Path | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        goal = read_json(self._goal_path(goal_id))
        self._audit(
            goal_id,
            actor=actor,
            action=action,
            risk=goal["risk"],
            result=result,
            artifact_path=artifact_path,
            details=details,
        )

    def _touch(self, goal: dict[str, Any], state: str, *, force: bool = False) -> None:
        current = goal["state"]
        if current in TERMINAL_STATES and current != state:
            raise ValueError(f"terminal goal cannot transition from {current}")
        if not force and state != current and state not in ALLOWED_TRANSITIONS.get(current, set()):
            raise ValueError(f"invalid goal transition: {current} -> {state}")
        goal["state"] = state
        goal["updated_at"] = utc_now()
        goal["revision"] = int(goal.get("revision", 0)) + 1

    def _rebuild_index(self) -> None:
        rows = []
        for path in self.goals_root.glob("*/goal.json"):
            try:
                goal = read_json(path)
                rows.append({key: goal.get(key) for key in ("goal_id", "redacted_title", "state", "route", "risk", "runTag", "created_at", "updated_at")})
            except (OSError, ValueError):
                continue
        rows.sort(key=lambda row: str(row.get("updated_at", "")), reverse=True)
        atomic_write_json(self.index_path, {"schema_version": "agentos.goals-index.v1", "rebuilt_at": utc_now(), "goals": rows})
