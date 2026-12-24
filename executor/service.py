from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from typing import Any

from executor.assets import AssetInventory
from executor.actions import ActionBridge
from executor.codex_runner import CodexJobManager, gate_decision_approved
from executor.companion_memory import CompanionMemoryProposals
from executor.config import ExecutorConfig
from executor.documents import DocumentGovernance
from executor.dispatcher import BindingRegistry
from executor.durable import mutate_durable
from executor.handoff import ArtifactHandoffController
from executor.io import atomic_write_json, create_json_once, read_json, read_ndjson_tail, sha256_file, utc_now
from executor.knowledge import KnowledgeService, WikiStagingWriter
from executor.launchd import LaunchdObserver
from executor.memory import MemoryCardWriter
from executor.notifications import NotificationDispatcher
from executor.plans import ID_RE, validate_plan_safety
from executor.prompting import PromptCoach
from executor.profile_proposals import ProfileProposalStore
from executor.runner import JobManager
from executor.reaper import ProcessReaper
from executor.store import GoalStore
from executor.workflows import WorkflowOperator
from server.redact import redact_string


class ExecutorService:
    def __init__(self, config: ExecutorConfig | None = None) -> None:
        self.config = config or ExecutorConfig.from_env()
        self.knowledge = KnowledgeService(self.config)
        self.store = GoalStore(self.config, knowledge=self.knowledge)
        self.jobs = JobManager(self.config, self.store)
        self.codex_jobs = CodexJobManager(self.config, self.store)
        self.assets = AssetInventory(self.config, self.store)
        self.actions = ActionBridge(self.store, self.assets)
        self.memory = MemoryCardWriter(self.config)
        self.companion_memory = CompanionMemoryProposals(self.config, self.store, self.memory)
        self.profile_proposals = ProfileProposalStore(self.config.profile_root)
        self.codex_jobs.set_completion_hook(self.companion_memory.ensure_for_goal)
        self.wiki_staging = WikiStagingWriter(self.config)
        self.documents = DocumentGovernance(self.config, self.store)
        self.prompt_coach = PromptCoach()
        self.bindings = BindingRegistry()
        self.handoffs = ArtifactHandoffController()
        self.operator = WorkflowOperator(self)
        self.reaper = ProcessReaper(self.config, self.store, self.codex_jobs)
        self.launchd_observer = LaunchdObserver(self.config)
        self.notifications = NotificationDispatcher(self.config, self.store, self.gates)

    def start_background(self) -> None:
        self.reaper.start()
        self.launchd_observer.start()
        self.notifications.start()

    def stop_background(self) -> None:
        self.reaper.stop()
        self.launchd_observer.stop()
        self.notifications.stop()
        self.documents.stop()

    def seal(
        self,
        goal_id: str,
        pointers: dict[str, Any],
        *,
        write_memory_card: bool = True,
        stage_wiki_proposal: bool = False,
    ) -> dict[str, Any]:
        goal = self.store.get(goal_id)
        effective = (goal.get("runtime") or {}).get("effective_state") or goal.get("state")
        if goal.get("state") != "COMPLETED" and effective != "COMPLETED":
            raise ValueError("only a completed goal can be filed")
        merged = dict(pointers)
        automation = "manual-pointers-only"
        if write_memory_card:
            card = self.memory.write(goal, str(pointers.get("retro_summary", "")))
            merged["memory_md_path"] = card["memory_md_path"]
            merged["trellis_mem_key"] = card["memory_key"]
            automation = card["backend"]
            self.store.record_event(
                goal_id,
                actor="system",
                action="memory.card_written",
                artifact_path=Path(card["memory_md_path"]),
                details={"backend": card["backend"], "memory_key": card["memory_key"]},
            )
        if stage_wiki_proposal:
            proposal = self.wiki_staging.write(goal, str(pointers.get("retro_summary", "")))
            wiki_paths = list(merged.get("wiki_page_paths") or [])[:19]
            if proposal["path"] not in wiki_paths:
                wiki_paths.append(proposal["path"])
            merged["wiki_page_paths"] = wiki_paths
            self.store.record_event(
                goal_id,
                actor="human",
                action="wiki.raw_staging_proposed",
                artifact_path=Path(proposal["path"]),
                details={"mode": proposal["mode"], "formal_wiki_write": False},
            )
        return self.store.seal(goal_id, merged, automation=automation)

    def compile(self, goal_id: str, *, override_suppressed: bool = False, rationale: str = "", answers: bool = False) -> dict[str, Any]:
        goal = self.store.get(goal_id, include_plan=True)
        if goal["state"] not in {"APPROVED", "COMPILE_FAILED", "COMPILE_BLOCKED", "READY_TO_RESUME"}:
            raise ValueError("goal must be approved before compile")
        goal_dir = self.store.goal_dir(goal_id)
        plan_path = goal_dir / "plan.json"
        if not plan_path.exists():
            # Direct goals have no plan-graph artifact.
            return self.store.set_state(goal_id, "READY_TO_LAUNCH", actor="system", action="direct.prepared", force=True)
        plan = read_json(plan_path)
        validate_plan_safety(plan, goal_dir=goal_dir, project_root=Path(goal["project_root"]))
        plan_version = int(goal.get("plan_version", 1) or 1)
        meta_path = goal_dir / f"plan.v{plan_version}.meta.json"
        try:
            meta = read_json(meta_path)
        except (OSError, ValueError) as exc:
            self.store.set_state(goal_id, "COMPILE_BLOCKED", actor="system", action="plan.approval_meta_missing", result="blocked", force=True)
            raise ValueError("approved plan metadata is missing or unreadable") from exc
        if meta.get("plan_sha256") != sha256_file(plan_path):
            self.store.set_state(goal_id, "PENDING_APPROVAL", actor="system", action="plan.approval_hash_mismatch", result="blocked", force=True)
            raise ValueError("plan.json changed after approval; approve a new version")
        if not self.config.compiler_path.is_file():
            self.store.set_state(
                goal_id,
                "COMPILE_FAILED",
                actor="system",
                action="plan.compile",
                result="error",
                details={"error_class": "EngineMissing"},
                force=True,
            )
            raise ValueError("plan engine is missing: plan-compile.js not found; set AGENTOS_ENGINE_ROOT to the plan engine")
        run_root = goal_dir / "runs" / plan["runTag"]
        out_path = run_root / ("_compiled.resume.js" if answers else "_compiled.js")
        argv = ["node", str(self.config.compiler_path), str(plan_path), "--out", str(out_path)]
        if answers:
            argv.extend(["--answers", str(run_root / "_gates")])
        try:
            completed = subprocess.run(
                argv,
                cwd=self.config.agentos_root,
                capture_output=True,
                text=True,
                timeout=45,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.store.set_state(
                goal_id,
                "COMPILE_FAILED",
                actor="system",
                action="plan.compile",
                result="error",
                details={"error_class": exc.__class__.__name__},
                force=True,
            )
            raise ValueError(f"compiler unavailable: {exc.__class__.__name__}") from exc
        log = {
            "ts": utc_now(),
            "return_code": completed.returncode,
            "stdout_redacted": redact_string(completed.stdout)[-16000:],
            "stderr_redacted": redact_string(completed.stderr)[-16000:],
            "argv_shape": ["node", "plan-compile.js", "<plan>", "--out", "<compiled>"] + (["--answers", "<gates>"] if answers else []),
        }
        atomic_write_json(goal_dir / ("compile.resume.log.json" if answers else "compile.log.json"), log)
        if completed.returncode != 0 or not out_path.exists():
            self.store.set_state(
                goal_id,
                "COMPILE_FAILED",
                actor="system",
                action="plan.compile",
                result="error",
                details={"return_code": completed.returncode},
                force=True,
            )
            raise ValueError("plan compiler rejected the draft; inspect compile.log.json")

        audit_path = Path(f"{out_path}.gate-audit.json")
        gate_audit = read_json(audit_path) if audit_path.exists() else []
        suppressed = [row for row in gate_audit if isinstance(row, dict) and row.get("suppressed") is True]
        nodes_by_id = {str(node.get("id")): node for node in plan.get("nodes", []) if isinstance(node, dict)}
        gate_rank = {"direction": 1, "m2-approval": 2, "irreversible": 3}
        unmaterialized = []
        for row in gate_audit:
            if not isinstance(row, dict) or row.get("suppressed") is True or row.get("selected") is not True:
                continue
            node = nodes_by_id.get(str(row.get("node_id")))
            gate = node.get("gate") if isinstance(node, dict) and isinstance(node.get("gate"), dict) else None
            if gate is None or gate_rank.get(str(gate.get("type")), 0) < gate_rank.get(str(row.get("severity")), 0):
                unmaterialized.append(row)
        if unmaterialized:
            self.store.set_state(
                goal_id,
                "COMPILE_BLOCKED",
                actor="system",
                action="plan.auto_gate_unmaterialized",
                result="blocked",
                details={"node_ids": sorted({str(row.get("node_id")) for row in unmaterialized})},
                force=True,
            )
            raise ValueError("compile blocked: automatic safety gate must be added to the reviewable plan and re-approved")
        if answers and meta.get("suppressed_override_approved_at"):
            override_suppressed = True
        if suppressed and not override_suppressed:
            self.store.set_state(
                goal_id,
                "COMPILE_BLOCKED",
                actor="system",
                action="plan.compile_suppressed_gate",
                result="blocked",
                details={"suppressed_count": len(suppressed)},
                force=True,
            )
            raise ValueError("compile blocked: gate:null suppressed one or more safety rules")
        if suppressed and (not rationale.strip() or len(rationale.strip()) < 8):
            if not (answers and meta.get("suppressed_override_approved_at")):
                self.store.set_state(
                    goal_id,
                    "COMPILE_BLOCKED",
                    actor="system",
                    action="plan.suppressed_gate_override_invalid",
                    result="blocked",
                    details={"suppressed_count": len(suppressed)},
                    force=True,
                )
                raise ValueError("suppressed gate override requires a concrete rationale")
        if suppressed:
            if rationale.strip():
                meta["suppressed_override_approved_at"] = utc_now()
                meta["suppressed_override_rationale_sha256"] = hashlib.sha256(rationale.strip().encode("utf-8")).hexdigest()
                self.store.record_event(
                    goal_id,
                    actor="human",
                    action="plan.suppressed_gate_override",
                    result="ok",
                    details={"suppressed_count": len(suppressed), "rationale": rationale[:1000]},
                )

        meta["compiled_run_id"] = plan["runTag"]
        meta["compiled_at"] = utc_now()
        meta["compiled_sha256"] = sha256_file(out_path)
        meta["compiled_path"] = str(out_path)
        atomic_write_json(meta_path, meta)
        next_state = "READY_TO_RESUME" if answers else "READY_TO_LAUNCH"
        return self.store.set_state(
            goal_id,
            next_state,
            actor="system",
            action="plan.recompiled" if answers else "plan.compiled",
            details={"compiled_path": str(out_path), "gate_audit_count": len(gate_audit), "suppressed_count": len(suppressed)},
            force=True,
        )

    def dispatch(self, goal_id: str, channel: str) -> dict[str, Any]:
        goal = self.store.get(goal_id, include_plan=True)
        if goal["state"] not in {"READY_TO_LAUNCH", "READY_TO_RESUME"}:
            raise ValueError("goal is not ready to launch")
        goal_dir = self.store.goal_dir(goal_id)
        project_root = Path(goal["project_root"])
        plan = goal.get("plan")
        if plan:
            plan_path = goal_dir / "plan.json"
            run_root = goal_dir / "runs" / plan["runTag"]
            resume_path = run_root / "_compiled.resume.js"
            compiled_path = resume_path if goal["state"] == "READY_TO_RESUME" and resume_path.exists() else run_root / "_compiled.js"
            meta_path = goal_dir / f"plan.v{int(goal.get('plan_version', 1) or 1)}.meta.json"
            meta = read_json(meta_path)
            expected_path = Path(str(meta.get("compiled_path", ""))).resolve(strict=False)
            resolved_compiled = compiled_path.resolve(strict=True)
            if plan_path.is_symlink() or meta.get("plan_sha256") != sha256_file(plan_path):
                self.store.set_state(goal_id, "PENDING_APPROVAL", actor="system", action="run.plan_hash_mismatch", result="blocked", force=True)
                raise ValueError("approved plan changed after compile; approve and compile a new version")
            if (
                compiled_path.is_symlink()
                or not resolved_compiled.is_relative_to(run_root.resolve(strict=True))
                or expected_path != resolved_compiled
                or meta.get("compiled_sha256") != sha256_file(resolved_compiled)
            ):
                self.store.set_state(goal_id, "COMPILE_BLOCKED", actor="system", action="run.compiled_hash_mismatch", result="blocked", force=True)
                raise ValueError("compiled workflow changed after compile; recompile before dispatch")
            invocation = f'Workflow({{ scriptPath: "{compiled_path}" }})'
        else:
            compiled_path = None
            invocation = f"Execute the approved direct goal in {project_root}; use the cockpit audit trail for evidence."
        if channel == "manual":
            envelope = {
                "schema_version": "agentos.manual-launch.v1",
                "goal_id": goal_id,
                "created_at": utc_now(),
                "project_root": str(project_root),
                "invocation": invocation,
                "warning": "Execution has not started. Paste this invocation into a trusted Claude Code session, then mark the goal running.",
                "resume_guarantee": "disk-memo fallback only; workflow_run_id is not guaranteed",
            }
            atomic_write_json(goal_dir / "manual-launch.json", envelope)
            return self.store.set_state(
                goal_id,
                "AWAITING_MANUAL_START",
                actor="human",
                action="run.manual_envelope_created",
                details={"envelope_path": str(goal_dir / "manual-launch.json")},
                force=True,
            )
        if channel == "auto":
            if compiled_path is None:
                raise ValueError("auto channel only supports compiled plan-graph goals")
            self.jobs.start(goal_id, compiled_path=compiled_path, project_root=project_root)
            return self.store.get(goal_id, include_plan=True)
        if channel == "codex":
            if compiled_path is None or not isinstance(plan, dict):
                raise ValueError("codex channel only supports approved plan-graph goals")
            self.codex_jobs.start(
                goal_id,
                plan_path=plan_path,
                expected_plan_sha256=str(meta["plan_sha256"]),
                project_root=project_root,
            )
            return self.store.get(goal_id, include_plan=True)
        raise ValueError("channel must be codex, manual, or auto")

    def mark_running(self, goal_id: str) -> dict[str, Any]:
        goal = self.store.get(goal_id)
        if goal["state"] not in {"AWAITING_MANUAL_START", "READY_TO_LAUNCH", "READY_TO_RESUME", "PROCESS_EXITED_UNVERIFIED"}:
            raise ValueError("goal cannot be marked running from its current state")
        return self.store.set_state(goal_id, "RUNNING", actor="human", action="run.marked_running", force=True)

    def answer_gate(self, goal_id: str, gate_id: str, *, decision: str, rationale: str, answered_by: str) -> dict[str, Any]:
        if not ID_RE.fullmatch(gate_id):
            raise ValueError("gate_id is invalid")
        if answered_by not in {"user", "fable-on-behalf"}:
            raise ValueError("answered_by is invalid")
        if not decision.strip() or len(decision) > 2000:
            raise ValueError("decision must be 1-2000 characters")
        if not rationale.strip() or len(rationale) > 4000:
            raise ValueError("rationale must be 1-4000 characters")
        goal = self.store.get(goal_id, include_plan=True)
        plan = goal.get("plan")
        if not isinstance(plan, dict):
            raise ValueError("goal has no plan")
        run_root = self.store.goal_dir(goal_id) / "runs" / plan["runTag"]
        gates_root = run_root / "_gates"
        question_path = gates_root / f"{gate_id}.question.json"
        try:
            resolved = question_path.resolve(strict=True)
        except OSError as exc:
            raise ValueError("matching question.json does not exist") from exc
        if not resolved.is_relative_to(gates_root.resolve(strict=True)):
            raise ValueError("question path escaped gates root")
        question = read_json(resolved, max_bytes=128 * 1024)
        if not isinstance(question, dict) or question.get("gate_id") != gate_id:
            raise ValueError("question gate_id mismatch")
        answer_path = gates_root / f"{gate_id}.answer.json"
        if answer_path.exists():
            raise ValueError("gate answer is append-only and already exists")
        effective = (goal.get("runtime") or {}).get("effective_state") or goal.get("state")
        if effective != "PAUSED_AT_GATE" and goal.get("state") != "PAUSED_AT_GATE":
            raise ValueError("goal is not paused at a gate")
        option_ids = {
            option.get("id")
            for option in question.get("options", [])
            if isinstance(option, dict) and isinstance(option.get("id"), str)
        }
        if option_ids and decision not in option_ids:
            raise ValueError("decision is not one of the gate options")
        answer = {
            "gate_id": gate_id,
            "decision": redact_string(decision.strip()),
            "rationale": redact_string(rationale.strip()),
            "answered_by": answered_by,
            "answered_at": utc_now(),
        }
        try:
            create_json_once(answer_path, answer)
        except FileExistsError as exc:
            raise ValueError("gate answer is append-only and already exists") from exc
        durable_path = run_root / "_durable.json"
        durable_before = read_json(durable_path) if durable_path.exists() else None
        self.store.record_event(goal_id, actor="human", action="gate.answered", result="ok", artifact_path=answer_path, details={"gate_id": gate_id})
        if question.get("resume_mode") == "inline-jsonrpc":
            if isinstance(durable_before, dict):
                mutate_durable(
                    run_root,
                    {
                        "state": "running",
                        "health": "ok",
                        "pause_kind": None,
                        "pending_gates": [],
                        "heartbeat_at": utc_now(),
                        "next_action": {"kind": "resume_workflow", "reason": "app-server approval answer recorded", "command_hint": ""},
                    },
                    writer="gate-answer",
                )
            return self.store.set_state(
                goal_id,
                "RUNNING",
                actor="system",
                action="codex.app_server_approval_answered",
                details={"gate_id": gate_id, "decision": answer["decision"]},
                force=True,
            )
        if not gate_decision_approved(answer["decision"]):
            if isinstance(durable_before, dict):
                mutate_durable(
                    run_root,
                    {
                        "state": "failed",
                        "health": "ok",
                        "pause_kind": None,
                        "current_nodes": [],
                        "pending_gates": [],
                        "heartbeat_at": utc_now(),
                        "last_error": {"at": utc_now(), "class": "gate_not_approved", "node_id": gate_id},
                        "next_action": {"kind": "done", "reason": "human did not approve the gated node", "command_hint": ""},
                    },
                    writer="gate-rejection",
                )
            terminal = "REJECTED" if str(answer["decision"]).strip().lower() in {"reject", "deny", "stop"} else "FAILED"
            return self.store.set_state(
                goal_id,
                terminal,
                actor="human",
                action="gate.rejected" if terminal == "REJECTED" else "gate.not_approved",
                result="blocked",
                details={"gate_id": gate_id, "decision": answer["decision"]},
                force=True,
            )
        self.store.set_state(goal_id, "READY_TO_RESUME", actor="system", action="gate.answer_recorded", force=True)
        self.compile(goal_id, answers=True)
        if isinstance(durable_before, dict) and durable_path.exists():
            durable_after = read_json(durable_path)
            before_status = durable_before.get("node_status") if isinstance(durable_before.get("node_status"), dict) else {}
            after_status = durable_after.get("node_status") if isinstance(durable_after.get("node_status"), dict) else {}
            before_artifacts = durable_before.get("artifacts") if isinstance(durable_before.get("artifacts"), dict) else {}
            after_artifacts = durable_after.get("artifacts") if isinstance(durable_after.get("artifacts"), dict) else {}
            for node_id, status in before_status.items():
                if status == "done" and node_id in before_artifacts:
                    after_status[node_id] = "done"
                    after_artifacts[node_id] = before_artifacts[node_id]
            patch = {
                "node_status": after_status,
                "artifacts": after_artifacts,
                "last_completed_layer": max(
                    int(durable_before.get("last_completed_layer", -1)),
                    int(durable_after.get("last_completed_layer", -1)),
                ),
                "generation": int(durable_before.get("generation", 1)) + 1,
                "execution_channel": durable_before.get("execution_channel"),
            }
            for key in ("codex_threads", "effective_policies", "provider_sessions", "token_usage", "started_at"):
                if durable_before.get(key):
                    patch[key] = durable_before[key]
            mutate_durable(run_root, patch, writer="gate-resume-merge")
        return self.store.get(goal_id, include_plan=True)

    def control(self, goal_id: str, action: str, rationale: str) -> dict[str, Any]:
        if action not in {"pause", "resume", "stop"}:
            raise ValueError("unsupported control action")
        if not rationale.strip():
            raise ValueError("control rationale is required")
        goal = self.store.get(goal_id)
        effective = (goal.get("runtime") or {}).get("effective_state") or goal.get("state")
        allowed = {
            "pause": {"RUNNING", "PAUSE_REQUESTED"},
            "resume": {"PAUSED_BY_USER", "PAUSE_REQUESTED", "RESUME_REQUESTED"},
            "stop": {
                "RUNNING",
                "PAUSE_REQUESTED",
                "PAUSED_BY_USER",
                "RESUME_REQUESTED",
                "PAUSED_AT_GATE",
                "PAUSED_QUOTA",
                "READY_TO_RESUME",
                "AWAITING_MANUAL_START",
                "PROCESS_EXITED_UNVERIFIED",
            },
        }
        if effective not in allowed[action]:
            raise ValueError(f"cannot {action} goal from {effective}")
        goal_dir = self.store.goal_dir(goal_id)
        control = {"schema_version": "agentos.control.v1", "action": action, "requested_at": utc_now(), "requested_by": "user", "rationale": redact_string(rationale)[:1000]}
        atomic_write_json(goal_dir / "control.json", control)
        owner = self.codex_jobs if self.codex_jobs.status(goal_id) else self.jobs
        owned = owner.status(goal_id)
        if action == "pause":
            state = "PAUSED_BY_USER" if owned and owned["alive"] else "PAUSE_REQUESTED"
        elif action == "resume":
            state = "RUNNING" if owned and owned["alive"] else "RESUME_REQUESTED"
        else:
            state = "STOP_REQUESTED"
        result = self.store.set_state(
            goal_id,
            state,
            actor="human",
            action=f"run.{action}_requested",
            details={"sidecar_owned_process_signalled": bool(owned and owned["alive"]), "cooperative_control_path": str(goal_dir / "control.json")},
            force=True,
        )
        if not owned or not owned["alive"]:
            return result
        acted = owner.control(goal_id, action)
        if acted:
            return result
        return self.store.set_state(
            goal_id,
            "CRASHED",
            actor="system",
            action="run.control_signal_race",
            result="error",
            details={"requested_action": action},
            force=True,
        )

    def prepare_recovery(self, goal_id: str, rationale: str) -> dict[str, Any]:
        if not rationale.strip():
            raise ValueError("recovery rationale is required")
        goal = self.store.get(goal_id, include_plan=True)
        runtime = goal.get("runtime") or {}
        effective = runtime.get("effective_state") or goal.get("state")
        if effective not in {"CRASHED", "PAUSED_QUOTA", "PROCESS_EXITED_UNVERIFIED", "STOPPED"}:
            raise ValueError("goal is not in a recoverable runtime state")
        next_action = runtime.get("next_action") if isinstance(runtime.get("next_action"), dict) else {}
        kind = next_action.get("kind")
        if kind == "done":
            return self.reconcile(goal_id)
        if kind not in {"resume_workflow", "rerun_without_cache"}:
            raise ValueError(f"next_action {kind or 'unknown'} requires inspection or a gate answer")
        return self.store.set_state(
            goal_id,
            "READY_TO_RESUME",
            actor="human",
            action="run.recovery_prepared",
            details={"next_action": kind, "rationale": redact_string(rationale)[:1000]},
            force=True,
        )

    def reconcile(self, goal_id: str) -> dict[str, Any]:
        goal = self.store.get(goal_id)
        runtime = goal.get("runtime")
        effective = (runtime or {}).get("effective_state")
        if effective in {"RUNNING", "PAUSED_AT_GATE", "PAUSED_QUOTA", "CRASHED", "COMPLETED", "FAILED"} and effective != goal["state"]:
            return self.store.set_state(goal_id, effective, actor="system", action="run.reconciled", details={"durable_state": runtime.get("state")}, force=True)
        return self.store.get(goal_id, include_plan=True)

    def complete_direct(self, goal_id: str, evidence_path: str) -> dict[str, Any]:
        goal = self.store.get(goal_id)
        if goal.get("route") != "direct":
            raise ValueError("plan-graph goals require durable completed evidence")
        if goal["state"] not in {"RUNNING", "PROCESS_EXITED_UNVERIFIED"}:
            raise ValueError("direct goal must be running before completion")
        project_root = Path(goal["project_root"]).resolve(strict=True)
        path = Path(evidence_path).expanduser()
        if path.is_symlink():
            raise ValueError("completion evidence cannot be a symlink")
        resolved = path.resolve(strict=True)
        if not resolved.is_file() or not resolved.is_relative_to(project_root):
            raise ValueError("completion evidence must be a file under project_root")
        completed = self.store.set_state(
            goal_id,
            "COMPLETED",
            actor="human",
            action="direct.completed_with_evidence",
            artifact_path=resolved,
            details={"evidence_path": str(resolved), "evidence_sha256": sha256_file(resolved)},
            force=True,
        )
        try:
            self.companion_memory.ensure_for_goal(goal_id)
        except Exception as exc:
            self.store.record_event(
                goal_id,
                actor="system",
                action="companion.memory_draft_failed",
                result="error",
                details={"error_class": exc.__class__.__name__},
            )
        return completed

    def artifacts(self, goal_id: str) -> list[dict[str, Any]]:
        goal_dir = self.store.goal_dir(goal_id)
        rows = []
        for path in goal_dir.rglob("*"):
            try:
                if not path.is_file() or path.is_symlink() or path.name.startswith("."):
                    continue
                relative = path.relative_to(goal_dir)
                if relative.name in {"audit.ndjson", "stream.ndjson"}:
                    continue
                stat = path.stat()
                rows.append({"path": str(relative), "size": stat.st_size, "mtime": stat.st_mtime, "sha256": sha256_file(path), "kind": path.suffix.lstrip(".") or "file"})
            except OSError:
                continue
        rows.sort(key=lambda item: item["mtime"], reverse=True)
        return rows[:500]

    def gates(self, goal_id: str) -> list[dict[str, Any]]:
        goal = self.store.get(goal_id, include_plan=True)
        plan = goal.get("plan") or goal.get("plan_draft")
        if not isinstance(plan, dict):
            return []
        gates_root = self.store.goal_dir(goal_id) / "runs" / plan["runTag"] / "_gates"
        if not gates_root.is_dir():
            return []
        rows = []
        for path in sorted(gates_root.glob("*.question.json")):
            try:
                resolved = path.resolve(strict=True)
                if not resolved.is_relative_to(gates_root.resolve(strict=True)) or path.stat().st_size > 128 * 1024:
                    continue
                value = read_json(path)
                if not isinstance(value, dict) or not isinstance(value.get("gate_id"), str):
                    continue
                options = []
                for option in value.get("options", [])[:20] if isinstance(value.get("options"), list) else []:
                    if isinstance(option, dict) and isinstance(option.get("id"), str) and isinstance(option.get("label"), str):
                        options.append({"id": option["id"][:120], "label": option["label"][:240], "note": str(option.get("note", ""))[:500]})
                answer_path = gates_root / f"{value['gate_id']}.answer.json"
                rows.append(
                    {
                        "gate_id": value["gate_id"][:64],
                        "gate_type": str(value.get("gate_type", "unknown"))[:80],
                        "question": redact_string(str(value.get("question", "")))[:1000],
                        "context_summary": redact_string(str(value.get("context_summary", "")))[:1600],
                        "options": options,
                        "answered": answer_path.exists(),
                    }
                )
            except (OSError, ValueError):
                continue
        return rows

    def artifact_content(self, goal_id: str, relative_path: str) -> dict[str, Any]:
        goal_dir = self.store.goal_dir(goal_id)
        path = (goal_dir / relative_path).resolve(strict=True)
        if not path.is_relative_to(goal_dir.resolve(strict=True)) or not path.is_file():
            raise ValueError("artifact path escaped goal root")
        if path.name in {"audit.ndjson", "stream.ndjson"}:
            raise ValueError("use the events API for event ledgers")
        if path.stat().st_size > 512 * 1024:
            raise ValueError("artifact is too large for inline preview")
        if path.suffix.lower() not in {".json", ".md", ".txt", ".log"}:
            raise ValueError("artifact type is not previewable")
        content = redact_string(path.read_text(encoding="utf-8", errors="replace"))
        return {"path": relative_path, "sha256": sha256_file(path), "content": content}

    def events(self, goal_id: str, limit: int = 300) -> list[dict[str, Any]]:
        rows = self.store.audit_events(goal_id, limit=limit)
        stream_path = self.store.goal_dir(goal_id) / "stream.ndjson"
        if stream_path.exists():
            rows.extend(read_ndjson_tail(stream_path, limit=limit))
        rows.sort(key=lambda item: str(item.get("ts", "")))
        return rows[-limit:]
