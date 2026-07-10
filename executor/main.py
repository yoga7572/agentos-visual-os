# ruff: noqa: E402
from __future__ import annotations

import asyncio
import json
import os
import sys
from collections import deque
from contextlib import asynccontextmanager
from typing import Any

sys.dont_write_bytecode = True

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from executor.service import ExecutorService
from server.redact import redact_json


PANEL_PORT = os.environ.get("AVOS_PORT", "6890")
EXECUTOR_PORT = os.environ.get("AGENTOS_EXECUTOR_PORT", "6891")
ALLOWED_ORIGINS = {
    "http://127.0.0.1:6890",
    "http://localhost:6890",
    "http://127.0.0.1:6891",
    "http://localhost:6891",
    f"http://127.0.0.1:{PANEL_PORT}",
    f"http://localhost:{PANEL_PORT}",
    f"http://127.0.0.1:{EXECUTOR_PORT}",
    f"http://localhost:{EXECUTOR_PORT}",
}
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


class CapabilityActionRequest(StrictRequest):
    kind: str = Field(min_length=1, max_length=80)
    target: str = Field(min_length=1, max_length=240)
    objective: str = Field(min_length=1, max_length=4000)
    project_root: str | None = None


def create_app(service: ExecutorService | None = None) -> FastAPI:
    executor = service or ExecutorService()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        executor.start_background()
        try:
            yield
        finally:
            executor.stop_background()

    app = FastAPI(title="AgentOS Executor Sidecar", version="2.0.0", lifespan=lifespan)
    app.state.executor = executor
    app.add_middleware(
        CORSMiddleware,
        allow_origins=sorted(ALLOWED_ORIGINS),
        allow_methods=["GET", "POST", "PUT", "OPTIONS"],
        allow_headers=["Content-Type", "X-AgentOS-Intent"],
    )

    @app.middleware("http")
    async def write_boundary(request: Request, call_next):
        if request.method in MUTATING_METHODS:
            client_host = request.client.host if request.client else ""
            if client_host not in {"127.0.0.1", "::1", "localhost", "testclient"}:
                return JSONResponse({"detail": "executor accepts loopback writes only"}, status_code=403)
            origin = request.headers.get("origin")
            if origin and origin not in ALLOWED_ORIGINS:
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
        claude_channel = executor.jobs.auto_status()
        return payload(
            {
                "status": "ok",
                "write_root": str(executor.config.data_root),
                "auto_channel_enabled": executor.config.auto_channel_enabled,
                "auto_channel": claude_channel,
                "codex_channel_enabled": executor.config.codex_channel_enabled,
                "codex_channel": codex_channel,
                "execution_channels": {"codex": codex_channel, "claude": claude_channel},
                "default_execution_channel": "codex",
                "reaper": executor.reaper.status(),
                "launchd_observer": executor.launchd_observer.status(),
                "memory_writer": executor.memory.status(),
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
        return payload(executor.seal(goal_id, values, write_memory_card=write_memory_card))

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

    return app


app = create_app()
