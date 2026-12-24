# ruff: noqa: E402
from __future__ import annotations

import asyncio
import json
import os
import sys
from collections import deque
from contextlib import asynccontextmanager
from typing import Any, Literal

sys.dont_write_bytecode = True

from fastapi import FastAPI, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from executor.service import ExecutorService
from executor.remote import allowed_origins, client_is_trusted, execution_capacity, remote_access_status, trusted_write_networks
from executor.dispatcher import cursor_status
from server.redact import redact_json


PANEL_PORT = os.environ.get("AVOS_PORT", "6890")
EXECUTOR_PORT = os.environ.get("AGENTOS_EXECUTOR_PORT", "6891")
MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _select_unseen_events(rows: list[dict[str, Any]], seen_order: deque[str], seen_keys: set[str], *, max_seen: int = 2000) -> list[dict[str, Any]]:
    unseen = []
    for row in rows:
        key = json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        if key in seen_keys:
            continue
        unseen.append(row)
        if len(seen_order) >= max_seen:
            seen_keys.discard(seen_order.popleft())
        seen_order.append(key)
        seen_keys.add(key)
    return unseen


class StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GoalCreate(StrictRequest):
    goal: str = Field(min_length=1, max_length=32768)
    project_root: str | None = None


class PlanUpdate(StrictRequest):
    expected_sha256: str = Field(min_length=64, max_length=64)
    plan: dict[str, Any]


class CompileRequest(StrictRequest):
    override_suppressed: bool = False
    rationale: str = Field(default="", max_length=4000)


class DispatchRequest(StrictRequest):
    channel: str = "codex"


class GateAnswer(StrictRequest):
    decision: str = Field(min_length=1, max_length=2000)
    rationale: str = Field(min_length=1, max_length=4000)
    answered_by: str = "user"


class ControlRequest(StrictRequest):
    action: str
    rationale: str = Field(min_length=1, max_length=1000)


class CompleteRequest(StrictRequest):
    evidence_path: str = Field(min_length=1, max_length=4000)


class RecoveryRequest(StrictRequest):
    rationale: str = Field(min_length=1, max_length=1000)


class RejectRequest(StrictRequest):
    rationale: str = Field(min_length=1, max_length=2000)


class ClarifyRequest(StrictRequest):
    answer: str = Field(min_length=1, max_length=4000)


class SealRequest(StrictRequest):
    trellis_mem_key: str | None = None
    memory_md_path: str | None = None
    wiki_page_paths: list[str] = Field(default_factory=list, max_length=20)
    retro_summary: str = Field(default="", max_length=2000)
    write_memory_card: bool = True
    stage_wiki_proposal: bool = False


class CapabilityActionRequest(StrictRequest):
    kind: str = Field(min_length=1, max_length=80)
    target: str = Field(min_length=1, max_length=240)
    objective: str = Field(min_length=1, max_length=4000)
    project_root: str | None = None


class PromptCoachRequest(StrictRequest):
    goal: str = Field(min_length=2, max_length=32768)


class ArchiveProposalRequest(StrictRequest):
    project_root: str = Field(min_length=1, max_length=4000)
    relative_paths: list[str] = Field(min_length=1, max_length=200)


class DocumentIndexRequest(StrictRequest):
    project_root: str = Field(min_length=1, max_length=4000)


class WorkflowRunRequest(StrictRequest):
    template_id: str = Field(min_length=2, max_length=64)
    parameters: dict[str, Any] = Field(default_factory=dict)
    # Empty or missing means this repository, as in GoalCreate.
    project_root: str | None = Field(default=None, max_length=4000)
    approve_plan: bool = False


class NodeReviewRequest(StrictRequest):
    prompt: str = Field(min_length=1, max_length=4000)


class MemoryDraftRequest(StrictRequest):
    goal_id: str = Field(min_length=7, max_length=64)


class MemoryEditedItem(StrictRequest):
    id: str = Field(min_length=14, max_length=14)
    text: str = Field(min_length=8, max_length=1000)


class MemoryApprovalRequest(StrictRequest):
    approved_by: Literal["user"] = "user"
    edited_items: list[MemoryEditedItem] | None = Field(default=None, min_length=1, max_length=12)


class CompanionRejectRequest(StrictRequest):
    rationale: str = Field(min_length=8, max_length=2000)
    rejected_by: Literal["user"] = "user"


class ProfileProposalRequest(StrictRequest):
    field: str = Field(min_length=3, max_length=32)
    key: str = Field(min_length=2, max_length=64)
    value: str = Field(default="", max_length=1000)
    source: str = Field(min_length=3, max_length=500)
    reason: str = Field(min_length=8, max_length=1000)
    op: Literal["add", "update", "deprecate"] = "add"


class ProfileApprovalRequest(StrictRequest):
    approved_by: Literal["user"] = "user"


def create_app(service: ExecutorService | None = None) -> FastAPI:
    executor = service or ExecutorService()
    origins = allowed_origins(executor.config, panel_port=PANEL_PORT, executor_port=EXECUTOR_PORT)
    write_networks = trusted_write_networks(executor.config)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        executor.start_background()
        try:
            yield
        finally:
            executor.stop_background()

    app = FastAPI(title="AgentOS Executor Sidecar", version="3.0.0", lifespan=lifespan)
    app.state.executor = executor
    app.add_middleware(
        CORSMiddleware,
        allow_origins=sorted(origins),
        allow_methods=["GET", "POST", "PUT", "OPTIONS"],
        allow_headers=["Content-Type", "X-AgentOS-Intent"],
    )

    @app.middleware("http")
    async def write_boundary(request: Request, call_next):
        if request.method in MUTATING_METHODS:
            client_host = request.client.host if request.client else ""
            if not client_is_trusted(client_host, write_networks):
                return JSONResponse({"detail": "executor accepts writes only from loopback or an explicitly trusted tunnel network"}, status_code=403)
            origin = request.headers.get("origin")
            if origin and origin not in origins:
                return JSONResponse({"detail": "origin is not allowed"}, status_code=403)
            if request.headers.get("x-agentos-intent") != "cockpit-v1":
                return JSONResponse({"detail": "missing write-intent header"}, status_code=403)
            content_type = request.headers.get("content-type", "")
            if request.method in {"POST", "PUT", "PATCH"} and "application/json" not in content_type:
                return JSONResponse({"detail": "writes require application/json"}, status_code=415)
        return await call_next(request)

    @app.exception_handler(ValueError)
    async def value_error_handler(_request: Request, exc: ValueError):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    def payload(value: Any) -> JSONResponse:
        return JSONResponse(redact_json(value))

    @app.get("/health")
    def health():
        codex_channel = executor.codex_jobs.channel_status()
        auto_channel = executor.jobs.auto_status()
        claude_channel = executor.codex_jobs.claude_channel_status()
        return payload(
            {
                "status": "ok",
                "write_root": str(executor.config.data_root),
                "auto_channel_enabled": executor.config.auto_channel_enabled,
                "auto_channel": auto_channel,
                "codex_channel_enabled": executor.config.codex_channel_enabled,
                "codex_channel": codex_channel,
                "execution_channels": {"codex": codex_channel, "claude": claude_channel},
                "runtime_bindings": executor.bindings.public_status(),
                "cursor_channel": cursor_status(),
                "default_execution_channel": "codex",
                "reaper": executor.reaper.status(),
                "launchd_observer": executor.launchd_observer.status(),
                "memory_writer": executor.memory.status(),
                "wiki_staging": executor.wiki_staging.status(),
                "knowledge": executor.knowledge.status(),
                "notifications": executor.notifications.status(),
                "remote_access": remote_access_status(executor.config),
                "execution_capacity": execution_capacity(),
                "engine_available": executor.config.compiler_path.is_file(),
                "boundary": "separate-process-sidecar",
            }
        )

    @app.get("/api/cockpit")
    def cockpit():
        goals = executor.store.list()
        waiting = []
        running = []
        completed = []
        for goal in goals:
            effective = (goal.get("runtime") or {}).get("effective_state") or goal.get("state")
            if effective in {
                "NEEDS_CLARIFICATION",
                "PENDING_APPROVAL",
                "PAUSED_AT_GATE",
                "PAUSED_QUOTA",
                "PAUSED_BY_USER",
                "RESUME_REQUESTED",
                "STOP_REQUESTED",
                "STOPPED",
                "COMPILE_FAILED",
                "COMPILE_BLOCKED",
                "PROCESS_EXITED_UNVERIFIED",
                "CRASHED",
            }:
                waiting.append(goal)
            if effective in {"RUNNING", "PAUSE_REQUESTED"}:
                running.append(goal)
            if effective in {"COMPLETED", "FILED", "ARCHIVED"}:
                completed.append(goal)
        return payload({"goals": goals, "waiting": waiting, "running": running, "completed": completed[:20]})

    @app.post("/api/goals")
    def create_goal(body: GoalCreate):
        return payload(executor.store.create(body.goal, body.project_root))

    @app.get("/api/goals")
    def list_goals():
        return payload(executor.store.list())

    @app.get("/api/goals/{goal_id}")
    def get_goal(goal_id: str):
        return payload(executor.store.get(goal_id, include_plan=True))

    @app.put("/api/goals/{goal_id}/plan")
    def update_plan(goal_id: str, body: PlanUpdate):
        return payload(executor.store.update_plan(goal_id, body.plan, body.expected_sha256))

    @app.post("/api/goals/{goal_id}/approve")
    def approve(goal_id: str):
        return payload(executor.store.approve(goal_id))

    @app.post("/api/goals/{goal_id}/clarify")
    def clarify(goal_id: str, body: ClarifyRequest):
        return payload(executor.store.clarify(goal_id, body.answer))

    @app.post("/api/goals/{goal_id}/compile")
    def compile_goal(goal_id: str, body: CompileRequest):
        return payload(executor.compile(goal_id, override_suppressed=body.override_suppressed, rationale=body.rationale))

    @app.post("/api/goals/{goal_id}/dispatch")
    def dispatch(goal_id: str, body: DispatchRequest):
        return payload(executor.dispatch(goal_id, body.channel))

    @app.post("/api/goals/{goal_id}/mark-running")
    def mark_running(goal_id: str):
        return payload(executor.mark_running(goal_id))

    @app.post("/api/goals/{goal_id}/control")
    def control(goal_id: str, body: ControlRequest):
        return payload(executor.control(goal_id, body.action, body.rationale))

    @app.post("/api/goals/{goal_id}/reconcile")
    def reconcile(goal_id: str):
        return payload(executor.reconcile(goal_id))

    @app.post("/api/goals/{goal_id}/prepare-recovery")
    def prepare_recovery(goal_id: str, body: RecoveryRequest):
        return payload(executor.prepare_recovery(goal_id, body.rationale))

    @app.post("/api/goals/{goal_id}/complete")
    def complete(goal_id: str, body: CompleteRequest):
        return payload(executor.complete_direct(goal_id, body.evidence_path))

    @app.post("/api/goals/{goal_id}/reject")
    def reject(goal_id: str, body: RejectRequest):
        return payload(executor.store.reject(goal_id, body.rationale))

    @app.post("/api/goals/{goal_id}/seal")
    def seal(goal_id: str, body: SealRequest):
        values = body.model_dump()
        write_memory_card = values.pop("write_memory_card")
        stage_wiki_proposal = values.pop("stage_wiki_proposal")
        return payload(
            executor.seal(
                goal_id,
                values,
                write_memory_card=write_memory_card,
                stage_wiki_proposal=stage_wiki_proposal,
            )
        )

    @app.post("/api/goals/{goal_id}/archive")
    def archive(goal_id: str):
        return payload(executor.store.archive(goal_id))

    @app.get("/api/goals/{goal_id}/gates")
    def gates(goal_id: str):
        return payload(executor.gates(goal_id))

    @app.post("/api/goals/{goal_id}/gates/{gate_id}/answer")
    def answer_gate(goal_id: str, gate_id: str, body: GateAnswer):
        return payload(executor.answer_gate(goal_id, gate_id, decision=body.decision, rationale=body.rationale, answered_by=body.answered_by))

    @app.get("/api/goals/{goal_id}/artifacts")
    def artifacts(goal_id: str):
        return payload(executor.artifacts(goal_id))

    @app.get("/api/goals/{goal_id}/artifact")
    def artifact(goal_id: str, path: str):
        return payload(executor.artifact_content(goal_id, path))

    @app.get("/api/goals/{goal_id}/events")
    def events(goal_id: str, limit: int = 300):
        return payload(executor.events(goal_id, max(1, min(limit, 1000))))

    @app.get("/api/goals/{goal_id}/stream")
    async def stream(goal_id: str, request: Request):
        async def event_source():
            seen_order: deque[str] = deque()
            seen_keys: set[str] = set()
            while not await request.is_disconnected():
                rows = executor.events(goal_id, 500)
                unseen = _select_unseen_events(rows, seen_order, seen_keys)
                for row in unseen:
                    yield f"event: progress\ndata: {json.dumps(redact_json(row), ensure_ascii=False)}\n\n"
                if not unseen:
                    yield ": keepalive\n\n"
                await asyncio.sleep(1)

        return StreamingResponse(event_source(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/api/assets")
    def assets():
        return payload(executor.assets.collect())

    @app.get("/api/companion/memory-proposals")
    def memory_proposals():
        return payload(executor.companion_memory.list())

    @app.post("/api/companion/memory-proposals/draft")
    def draft_memory_proposal(body: MemoryDraftRequest):
        return payload(executor.companion_memory.ensure_for_goal(body.goal_id) or {"status": "not_applicable"})

    @app.post("/api/companion/memory-proposals/{proposal_id}/approve")
    def approve_memory_proposal(proposal_id: str, body: MemoryApprovalRequest):
        edited = [item.model_dump() for item in body.edited_items] if body.edited_items is not None else None
        return payload(executor.companion_memory.approve(proposal_id, edited_items=edited, approved_by=body.approved_by))

    @app.post("/api/companion/memory-proposals/{proposal_id}/reject")
    def reject_memory_proposal(proposal_id: str, body: CompanionRejectRequest):
        return payload(
            executor.companion_memory.reject(
                proposal_id,
                rationale=body.rationale,
                rejected_by=body.rejected_by,
            )
        )

    @app.get("/api/companion/profile-proposals")
    def profile_proposals():
        return payload(executor.profile_proposals.list())

    @app.post("/api/companion/profile-proposals")
    def create_profile_proposal(body: ProfileProposalRequest):
        return payload(executor.profile_proposals.create(**body.model_dump()))

    @app.post("/api/companion/profile-proposals/{proposal_id}/approve")
    def approve_profile_proposal(proposal_id: str, body: ProfileApprovalRequest):
        return payload(executor.profile_proposals.approve(proposal_id, approved_by=body.approved_by))

    @app.post("/api/companion/profile-proposals/{proposal_id}/reject")
    def reject_profile_proposal(proposal_id: str, body: CompanionRejectRequest):
        return payload(
            executor.profile_proposals.reject(
                proposal_id,
                rationale=body.rationale,
                rejected_by=body.rejected_by,
            )
        )

    @app.post("/api/actions/goals")
    def create_capability_action(body: CapabilityActionRequest):
        return payload(
            executor.actions.create_goal(
                kind=body.kind,
                target=body.target,
                objective=body.objective,
                project_root=body.project_root,
            )
        )

    @app.get("/api/operator/templates")
    def operator_templates():
        return payload(executor.operator.catalog())

    @app.post("/api/operator/runs")
    def operator_run(body: WorkflowRunRequest):
        return payload(
            executor.operator.create_run(
                template_id=body.template_id,
                parameters=body.parameters,
                project_root=body.project_root,
                approve_plan=body.approve_plan,
            )
        )

    @app.get("/api/operator/runs")
    def operator_runs():
        return payload(executor.operator.list_runs())

    @app.get("/api/operator/runs/{goal_id}")
    def operator_run_metadata(goal_id: str):
        value = executor.operator.metadata(goal_id)
        if value is None:
            raise ValueError("goal is not an operator template run")
        return payload(value)

    @app.get("/api/operator/runs/{goal_id}/nodes/{node_id}/session")
    def operator_node_session(goal_id: str, node_id: str, limit: int = Query(300, ge=1, le=1000)):
        return payload(executor.operator.node_events(goal_id, node_id, limit=limit))

    @app.post("/api/operator/runs/{goal_id}/nodes/{node_id}/review")
    def operator_node_review(goal_id: str, node_id: str, body: NodeReviewRequest):
        return payload(executor.operator.review_node(goal_id, node_id, body.prompt))

    @app.get("/api/knowledge/search")
    def knowledge_search(q: str = Query(..., min_length=2, max_length=500), limit: int = Query(8, ge=1, le=20)):
        return payload(executor.knowledge.search_wiki(q, limit=limit))

    @app.get("/api/documents/audit")
    def document_audit(project_root: str = Query(..., min_length=1, max_length=4000)):
        return payload(executor.documents.audit(project_root))

    @app.get("/api/documents/search")
    def document_search(
        project_root: str = Query(..., min_length=1, max_length=4000),
        q: str = Query(..., min_length=2, max_length=500),
        limit: int = Query(12, ge=1, le=30),
    ):
        return payload(executor.documents.search(project_root, q, limit=limit))

    @app.get("/api/documents/index-status")
    def document_index_status(project_root: str = Query(..., min_length=1, max_length=4000)):
        return payload(executor.documents.index_status(project_root))

    @app.post("/api/documents/index")
    def document_index(body: DocumentIndexRequest):
        return payload(executor.documents.start_index(body.project_root))

    @app.post("/api/documents/archive-proposal")
    def document_archive_proposal(body: ArchiveProposalRequest):
        return payload(executor.documents.create_archive_proposal(body.project_root, body.relative_paths))

    @app.get("/api/prompt/templates")
    def prompt_templates():
        return payload(executor.prompt_coach.templates())

    @app.post("/api/prompt/coach")
    def prompt_coach(body: PromptCoachRequest):
        return payload(executor.prompt_coach.coach(body.goal))

    return app


app = create_app()
