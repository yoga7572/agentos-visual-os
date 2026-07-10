from __future__ import annotations

import json
import time
from collections import deque
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from executor.assets import scan_launch_agents, scan_usage
from executor.config import ExecutorConfig
from executor.main import _select_unseen_events, create_app
from executor.io import append_ndjson, read_ndjson_tail
from executor.runner import _claude_argv, _project_stream_line
from executor.router import classify_goal
from executor.service import ExecutorService
from tests.writeaudit import diff_manifests, snapshot


ENGINE_ROOT = Path.home() / "agentos-engine"


def _service(tmp_path: Path) -> tuple[ExecutorService, Path]:
    project = tmp_path / "project"
    project.mkdir()
    config = ExecutorConfig(
        data_root=tmp_path / "platform",
        agentos_root=ENGINE_ROOT,
        allowed_project_roots=(tmp_path,),
        auto_channel_enabled=False,
    )
    return ExecutorService(config), project


def test_goal_lifecycle_compiles_without_claiming_execution_started(tmp_path):
    service, project = _service(tmp_path)
    created = service.store.create("实现完整的本地功能，包含设计、施工、测试和独立复核", project)
    goal_id = created["goal_id"]

    assert created["state"] == "PENDING_APPROVAL"
    assert created["envelope"]["route"] == "plan-graph"
    assert created["envelope"]["task_type"] == "implement"
    assert service.store.approve(goal_id)["state"] == "APPROVED"

    compiled = service.compile(goal_id)

    assert compiled["state"] == "READY_TO_LAUNCH"
    assert compiled["runtime"]["state"] == "running"
    assert compiled["runtime"]["effective_state"] == "READY_TO_LAUNCH"
    assert compiled["runtime"]["execution_evidence"] == "compile-ledger-only"
    assert service.dispatch(goal_id, "manual")["state"] == "AWAITING_MANUAL_START"
    launch = json.loads((service.store.goal_dir(goal_id) / "manual-launch.json").read_text(encoding="utf-8"))
    assert launch["warning"].startswith("Execution has not started")
    assert "Workflow" in launch["invocation"]


def test_raw_goal_secret_never_persists(tmp_path):
    service, project = _service(tmp_path)
    secret = "sk-proj-abcdefghijklmnopqrstuvwx"
    created = service.store.create(f"实现本地功能，凭据是 {secret}", project)
    goal_dir = service.store.goal_dir(created["goal_id"])

    persisted = b"\n".join(path.read_bytes() for path in goal_dir.rglob("*") if path.is_file())

    assert secret.encode() not in persisted
    assert b"REDACTED" in persisted
    goal = json.loads((goal_dir / "goal.json").read_text(encoding="utf-8"))
    assert goal["raw_sha256"]
    assert "raw_goal" not in goal


def test_suppressed_gate_is_a_hard_dispatch_block(tmp_path):
    service, project = _service(tmp_path)
    created = service.store.create("部署这个完整功能到生产服务", project)
    goal_id = created["goal_id"]
    plan = created["plan_draft"]
    gated = next(node for node in plan["nodes"] if node.get("gate"))
    gated["gate"] = None
    service.store.update_plan(goal_id, plan, created["plan_sha256"])
    service.store.approve(goal_id)

    with pytest.raises(ValueError, match="gate:null"):
        service.compile(goal_id)

    assert service.store.get(goal_id)["state"] == "COMPILE_BLOCKED"


def test_gate_answer_is_append_only_and_recompiles(tmp_path):
    service, project = _service(tmp_path)
    created = service.store.create("部署这个完整功能到生产服务", project)
    goal_id = created["goal_id"]
    service.store.approve(goal_id)
    service.compile(goal_id)
    plan = service.store.get(goal_id, include_plan=True)["plan"]
    gate_node = next(node for node in plan["nodes"] if node.get("gate"))
    run_root = service.store.goal_dir(goal_id) / "runs" / plan["runTag"]
    gates = run_root / "_gates"
    gates.mkdir(exist_ok=True)
    (gates / f"{gate_node['id']}.question.json").write_text(
        json.dumps(
            {
                "gate_id": gate_node["id"],
                "gate_type": gate_node["gate"]["type"],
                "question": "Proceed?",
                "context_summary": "fixture evidence",
                "options": gate_node["gate"]["options"],
            }
        ),
        encoding="utf-8",
    )
    service.store.set_state(goal_id, "PAUSED_AT_GATE", actor="system", action="fixture.paused", force=True)

    answered = service.answer_gate(goal_id, gate_node["id"], decision="approve", rationale="Reviewed fixture evidence", answered_by="user")

    assert answered["state"] == "READY_TO_RESUME"
    answer_path = gates / f"{gate_node['id']}.answer.json"
    answer = json.loads(answer_path.read_text(encoding="utf-8"))
    assert set(answer) == {"gate_id", "decision", "rationale", "answered_by", "answered_at"}
    with pytest.raises(ValueError, match="append-only"):
        service.answer_gate(goal_id, gate_node["id"], decision="approve again", rationale="Second write must fail", answered_by="user")


@pytest.mark.anyio
async def test_sidecar_requires_explicit_write_intent_header(tmp_path):
    service, project = _service(tmp_path)
    app = create_app(service)
    transport = ASGITransport(app=app, client=("127.0.0.1", 1234))
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        denied = await client.post("/api/goals", json={"goal": "调研一个完整主题", "project_root": str(project)})
        accepted = await client.post(
            "/api/goals",
            json={"goal": "调研一个完整主题", "project_root": str(project)},
            headers={"X-AgentOS-Intent": "cockpit-v1"},
        )

    assert denied.status_code == 403
    assert accepted.status_code == 200
    assert accepted.json()["state"] == "PENDING_APPROVAL"


@pytest.mark.anyio
async def test_sidecar_rejects_cross_origin_write_even_with_intent_header(tmp_path):
    service, project = _service(tmp_path)
    app = create_app(service)
    transport = ASGITransport(app=app, client=("127.0.0.1", 1234))
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        response = await client.post(
            "/api/goals",
            json={"goal": "调研一个完整主题", "project_root": str(project)},
            headers={"X-AgentOS-Intent": "cockpit-v1", "Origin": "https://attacker.example"},
        )

    assert response.status_code == 403
    assert service.store.list() == []


@pytest.mark.anyio
async def test_sidecar_rejects_unknown_write_fields(tmp_path):
    service, project = _service(tmp_path)
    app = create_app(service)
    transport = ASGITransport(app=app, client=("127.0.0.1", 1234))
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        response = await client.post(
            "/api/goals",
            json={"goal": "调研一个完整主题", "project_root": str(project), "execute_now": True},
            headers={"X-AgentOS-Intent": "cockpit-v1"},
        )

    assert response.status_code == 422
    assert service.store.list() == []


def test_plan_editor_cannot_redirect_artifacts_outside_run_root(tmp_path):
    service, project = _service(tmp_path)
    created = service.store.create("实现一个完整本地功能并验证", project)
    plan = created["plan_draft"]
    plan["nodes"][0]["outputs"]["artifact_path"] = str(tmp_path / "escaped.md")

    with pytest.raises(ValueError, match="escapes runRoot"):
        service.store.update_plan(created["goal_id"], plan, created["plan_sha256"])


def test_negated_global_change_does_not_create_false_irreversible_gate():
    envelope = classify_goal("实现本地功能，不要修改 settings.json，也不要安装 hook，完成测试和复核")

    assert envelope["task_type"] == "implement"
    assert envelope["risk"] == "local-write"
    assert envelope["gate_suggestion"] is None


def test_clarification_moves_ambiguous_goal_to_reviewable_plan(tmp_path):
    service, project = _service(tmp_path)
    ambiguous = "请把这件事情完整处理好并给我可靠结果。" * 8
    created = service.store.create(ambiguous, project)

    clarified = service.store.clarify(created["goal_id"], "这是多源调研任务，需要证据综合和独立复核。")

    assert created["state"] == "NEEDS_CLARIFICATION"
    assert clarified["state"] == "PENDING_APPROVAL"
    assert clarified["envelope"]["task_type"] == "research"
    assert len(clarified["plan_draft"]["nodes"]) >= 3


def test_seal_redacts_sensitive_pointer_text(tmp_path):
    service, project = _service(tmp_path)
    created = service.store.create("调研一个完整本地主题并独立复核", project)
    service.store.set_state(created["goal_id"], "COMPLETED", actor="system", action="fixture.completed", force=True)
    secret = "sk-proj-abcdefghijklmnopqrstuvwx"

    filed = service.store.seal(created["goal_id"], {"memory_md_path": f"/tmp/{secret}.md", "wiki_page_paths": [], "retro_summary": secret})

    encoded = json.dumps(filed["seal"])
    assert secret not in encoded
    assert "REDACTED" in encoded


def test_plan_approval_versions_are_immutable_and_compiler_uses_latest(tmp_path):
    service, project = _service(tmp_path)
    created = service.store.create("实现一个完整本地功能并验证", project)
    goal_id = created["goal_id"]
    first = service.store.approve(goal_id)
    plan = first["plan_draft"]
    plan["goal"] = f"{plan['goal']}（第二版）"
    service.store.update_plan(goal_id, plan, first["plan_sha256"])
    second = service.store.approve(goal_id)

    assert first["plan_version"] == 1
    assert second["plan_version"] == 2
    assert (service.store.goal_dir(goal_id) / "plan.v1.json").is_file()
    assert (service.store.goal_dir(goal_id) / "plan.v2.json").is_file()
    assert json.loads((service.store.goal_dir(goal_id) / "plan.v1.json").read_text())["goal"] != plan["goal"]
    assert service.compile(goal_id)["state"] == "READY_TO_LAUNCH"


def test_compile_refuses_plan_changed_after_human_approval(tmp_path):
    service, project = _service(tmp_path)
    created = service.store.create("实现一个完整本地功能并验证", project)
    goal_id = created["goal_id"]
    service.store.approve(goal_id)
    plan_path = service.store.goal_dir(goal_id) / "plan.json"
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    plan["goal"] = "tampered after approval"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")

    with pytest.raises(ValueError, match="changed after approval"):
        service.compile(goal_id)

    assert service.store.get(goal_id)["state"] == "PENDING_APPROVAL"


def test_dispatch_refuses_compiled_workflow_tampering(tmp_path):
    service, project = _service(tmp_path)
    created = service.store.create("实现一个完整本地功能并验证", project)
    goal_id = created["goal_id"]
    service.store.approve(goal_id)
    compiled = service.compile(goal_id)
    compiled_path = Path(compiled["runtime"]["run_root"]) / "_compiled.js"
    compiled_path.write_text("tampered", encoding="utf-8")

    with pytest.raises(ValueError, match="changed after compile"):
        service.dispatch(goal_id, "manual")

    assert service.store.get(goal_id)["state"] == "COMPILE_BLOCKED"


def test_auto_channel_is_fail_closed_by_default(tmp_path):
    service, project = _service(tmp_path)
    created = service.store.create("调研一个完整本地主题并独立复核", project)
    goal_id = created["goal_id"]
    service.store.approve(goal_id)
    service.compile(goal_id)

    with pytest.raises(ValueError, match="auto channel is disabled"):
        service.dispatch(goal_id, "auto")

    assert service.store.get(goal_id)["state"] == "READY_TO_LAUNCH"


def test_only_completed_or_filed_goal_can_archive(tmp_path):
    service, project = _service(tmp_path)
    created = service.store.create("调研一个完整本地主题并独立复核", project)
    with pytest.raises(ValueError, match="completed or filed"):
        service.store.archive(created["goal_id"])
    service.store.set_state(created["goal_id"], "COMPLETED", actor="system", action="fixture.completed", force=True)

    archived = service.store.archive(created["goal_id"])

    assert archived["state"] == "ARCHIVED"


def test_plan_workdir_cannot_expand_above_allowed_roots(tmp_path):
    data_base = tmp_path / "data-base"
    project_base = tmp_path / "project-base"
    project = project_base / "project"
    project.mkdir(parents=True)
    config = ExecutorConfig(
        data_root=data_base / "platform",
        agentos_root=ENGINE_ROOT,
        allowed_project_roots=(project_base,),
    )
    service = ExecutorService(config)

    with pytest.raises(ValueError, match="allowed execution root"):
        service.store.create("实现一个完整本地功能并验证", project)


def test_direct_goal_can_close_only_with_project_evidence(tmp_path):
    service, project = _service(tmp_path)
    created = service.store.create("解释一个事实", project)
    goal_id = created["goal_id"]
    assert created["route"] == "direct"
    service.store.approve(goal_id)
    service.compile(goal_id)
    service.dispatch(goal_id, "manual")
    service.mark_running(goal_id)
    outside = tmp_path / "outside.md"
    outside.write_text("not allowed", encoding="utf-8")
    with pytest.raises(ValueError, match="under project_root"):
        service.complete_direct(goal_id, str(outside))
    evidence = project / "result.md"
    evidence.write_text("verified result", encoding="utf-8")

    completed = service.complete_direct(goal_id, str(evidence))
    filed = service.store.seal(goal_id, {"retro_summary": "direct closeout"})

    assert completed["state"] == "COMPLETED"
    assert filed["state"] == "FILED"
    events = service.store.audit_events(goal_id)
    completion = next(event for event in events if event["action"] == "direct.completed_with_evidence")
    assert completion["artifact_path"] == str(evidence)
    assert completion["sha256"]


def test_new_goal_surfaces_similar_local_history(tmp_path):
    service, project = _service(tmp_path)
    first = service.store.create("调研本地 AgentOS 执行通道并形成证据报告", project)

    second = service.store.create("调研 AgentOS 本地执行通道的证据与风险", project)

    candidate = second["envelope"]["candidates"][0]
    assert candidate["goal_id"] == first["goal_id"]
    assert candidate["similarity"] >= 0.12
    assert "runtime" not in candidate


def test_usage_scan_extracts_only_schema_aware_names(tmp_path):
    root = tmp_path / "projects"
    project = root / "p"
    project.mkdir(parents=True)
    session = project / "session.jsonl"
    secret = "sk-proj-abcdefghijklmnopqrstuvwx"
    session.write_text(
        "\n".join(
            [
                json.dumps({"message": {"content": [{"type": "tool_use", "name": "Skill", "input": {"skill": "mission-route", "prompt": secret}}]}}),
                json.dumps({"message": {"content": [{"type": "tool_use", "name": "mcp__browser__snapshot", "input": {"raw": secret}}]}}),
            ]
        ),
        encoding="utf-8",
    )

    usage = scan_usage(root)

    assert usage["counts"]["skills"] == {"mission-route": 1}
    assert usage["counts"]["mcp"] == {"browser": 1}
    assert secret not in json.dumps(usage)


def test_launch_agent_inventory_projects_no_arguments_or_health_claim(tmp_path):
    import plistlib

    root = tmp_path / "LaunchAgents"
    root.mkdir()
    secret = "sk-proj-abcdefghijklmnopqrstuvwx"
    with (root / "local.agent.plist").open("wb") as handle:
        plistlib.dump(
            {
                "Label": "local.agent",
                "ProgramArguments": ["/opt/tools/runner", "--token", secret],
                "StartInterval": 60,
            },
            handle,
        )
    (root / "broken.plist").write_text("<plist><dict><bad></dict>", encoding="utf-8")

    rows = scan_launch_agents(root)

    assert rows == [{"label": "local.agent", "program_basename": "runner", "schedule": "interval", "state": "declared_health_unknown"}]
    assert secret not in json.dumps(rows)


def test_runtime_stream_projection_drops_message_content():
    secret = "sk-proj-abcdefghijklmnopqrstuvwx"
    line = json.dumps(
        {
            "type": "assistant",
            "session_id": "abc",
            "message": {"content": [{"type": "text", "text": secret}, {"type": "tool_use", "name": "Read", "input": {"path": secret}}]},
        }
    )

    projected = _project_stream_line(line, "stdout")

    assert projected["tool_names"] == ["Read"]
    assert secret not in json.dumps(projected)


def test_ndjson_tail_is_bounded_and_rejects_symlinks(tmp_path):
    ledger = tmp_path / "events.ndjson"
    for index in range(100):
        append_ndjson(ledger, {"n": index, "padding": "x" * 40})

    rows = read_ndjson_tail(ledger, limit=5, max_tail_bytes=1024)

    assert [row["n"] for row in rows] == [95, 96, 97, 98, 99]
    link = tmp_path / "linked.ndjson"
    link.symlink_to(ledger)
    with pytest.raises(ValueError, match="symlink ledger"):
        read_ndjson_tail(link, limit=5)


def test_executor_compile_writes_only_platform_root(tmp_path):
    service, project = _service(tmp_path)
    before_engine = snapshot(ENGINE_ROOT)
    before_project = snapshot(project)
    created = service.store.create("调研一个完整本地主题并独立复核", project)
    service.store.approve(created["goal_id"])
    service.compile(created["goal_id"])

    assert diff_manifests(before_engine, snapshot(ENGINE_ROOT)) == []
    assert diff_manifests(before_project, snapshot(project)) == []


def test_auto_channel_cli_shape_is_streaming_and_valid_for_current_claude(tmp_path):
    argv = _claude_argv("claude", "g-test-goal", tmp_path / "compiled.js")

    assert "--verbose" in argv
    assert ["--output-format", "stream-json"] == argv[argv.index("--output-format") : argv.index("--output-format") + 2]
    assert "--include-partial-messages" in argv
    assert "--bg" not in argv


def test_sse_cursor_emits_new_event_after_tail_reaches_fixed_limit():
    seen_order: deque[str] = deque()
    seen_keys: set[str] = set()
    first_tail = [{"ts": f"t-{index}", "kind": "event"} for index in range(500)]

    assert len(_select_unseen_events(first_tail, seen_order, seen_keys)) == 500
    shifted_tail = [*first_tail[1:], {"ts": "t-500", "kind": "event"}]

    assert _select_unseen_events(shifted_tail, seen_order, seen_keys) == [{"ts": "t-500", "kind": "event"}]


def test_fast_auto_process_exit_cannot_be_overwritten_back_to_running(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    fake_claude = tmp_path / "fake-claude"
    fake_claude.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = auth ]; then echo '{\"loggedIn\":true}'; exit 0; fi\n"
        "echo '{\"type\":\"system\",\"subtype\":\"init\"}'\n"
        "exit 7\n",
        encoding="utf-8",
    )
    fake_claude.chmod(0o700)
    config = ExecutorConfig(
        data_root=tmp_path / "platform",
        agentos_root=ENGINE_ROOT,
        allowed_project_roots=(tmp_path,),
        auto_channel_enabled=True,
        claude_bin=str(fake_claude),
    )
    (config.data_root / "runtime" / "claude-config").mkdir(parents=True)
    service = ExecutorService(config)
    created = service.store.create("调研一个完整本地主题并独立复核", project)
    goal_id = created["goal_id"]
    service.store.approve(goal_id)
    service.compile(goal_id)

    service.dispatch(goal_id, "auto")
    for _ in range(100):
        if service.jobs.status(goal_id) is None:
            break
        time.sleep(0.02)

    assert service.store.get(goal_id)["state"] == "CRASHED"
    job = json.loads((service.store.goal_dir(goal_id) / "job.json").read_text(encoding="utf-8"))
    assert job["started_at"]
    assert job["return_code"] == 7


def test_sidecar_owned_auto_process_can_pause_resume_and_stop(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    fake_claude = tmp_path / "fake-claude-long"
    fake_claude.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = auth ]; then echo '{\"loggedIn\":true}'; exit 0; fi\n"
        "trap 'exit 0' TERM INT\n"
        "while :; do sleep 1; done\n",
        encoding="utf-8",
    )
    fake_claude.chmod(0o700)
    config = ExecutorConfig(
        data_root=tmp_path / "platform",
        agentos_root=ENGINE_ROOT,
        allowed_project_roots=(tmp_path,),
        auto_channel_enabled=True,
        claude_bin=str(fake_claude),
    )
    (config.data_root / "runtime" / "claude-config").mkdir(parents=True)
    service = ExecutorService(config)
    created = service.store.create("调研一个完整本地主题并独立复核", project)
    goal_id = created["goal_id"]
    service.store.approve(goal_id)
    service.compile(goal_id)
    service.dispatch(goal_id, "auto")

    assert service.control(goal_id, "pause", "operator wants to inspect progress")["state"] == "PAUSED_BY_USER"
    assert service.jobs.status(goal_id)["alive"] is True
    assert service.control(goal_id, "resume", "operator approved continued execution")["state"] == "RUNNING"
    assert service.control(goal_id, "stop", "operator cancelled the active run")["state"] == "STOP_REQUESTED"
    for _ in range(150):
        if service.jobs.status(goal_id) is None:
            break
        time.sleep(0.02)

    assert service.jobs.status(goal_id) is None
    assert service.store.get(goal_id)["state"] == "STOPPED"


def test_gate_answer_rejects_stale_question_after_goal_completed(tmp_path):
    service, project = _service(tmp_path)
    created = service.store.create("部署这个完整功能到生产服务", project)
    goal_id = created["goal_id"]
    service.store.approve(goal_id)
    service.compile(goal_id)
    plan = service.store.get(goal_id, include_plan=True)["plan"]
    gated = next(node for node in plan["nodes"] if node.get("gate"))
    gates = service.store.goal_dir(goal_id) / "runs" / plan["runTag"] / "_gates"
    gates.mkdir(exist_ok=True)
    (gates / f"{gated['id']}.question.json").write_text(
        json.dumps({"gate_id": gated["id"], "question": "Proceed?", "options": gated["gate"]["options"]}),
        encoding="utf-8",
    )
    service.store.set_state(goal_id, "COMPLETED", actor="system", action="fixture.completed", force=True)

    with pytest.raises(ValueError, match="not paused at a gate"):
        service.answer_gate(goal_id, gated["id"], decision="approve", rationale="stale answer must fail", answered_by="user")

    assert not (gates / f"{gated['id']}.answer.json").exists()
    assert service.store.get(goal_id)["state"] == "COMPLETED"


def test_controls_cannot_revive_completed_goal(tmp_path):
    service, project = _service(tmp_path)
    created = service.store.create("解释一个事实", project)
    service.store.set_state(created["goal_id"], "COMPLETED", actor="system", action="fixture.completed", force=True)

    with pytest.raises(ValueError, match="cannot resume goal from COMPLETED"):
        service.control(created["goal_id"], "resume", "must not revive a completed goal")

    assert service.store.get(created["goal_id"])["state"] == "COMPLETED"


def test_recovery_follows_only_safe_durable_next_actions(tmp_path):
    service, project = _service(tmp_path)
    created = service.store.create("调研一个完整本地主题并独立复核", project)
    goal_id = created["goal_id"]
    service.store.approve(goal_id)
    compiled = service.compile(goal_id)
    service.store.set_state(goal_id, "CRASHED", actor="system", action="fixture.crashed", force=True)

    prepared = service.prepare_recovery(goal_id, "durable asks for workflow resume")

    assert compiled["runtime"]["next_action"]["kind"] == "resume_workflow"
    assert prepared["state"] == "READY_TO_RESUME"

    durable_path = Path(prepared["runtime"]["run_root"]) / "_durable.json"
    durable = json.loads(durable_path.read_text(encoding="utf-8"))
    durable["state"] = "crashed"
    durable["next_action"] = {"kind": "inspect_crash", "reason": "needs human diagnosis", "command_hint": ""}
    durable_path.write_text(json.dumps(durable), encoding="utf-8")
    service.store.set_state(goal_id, "CRASHED", actor="system", action="fixture.crashed_again", force=True)

    with pytest.raises(ValueError, match="requires inspection"):
        service.prepare_recovery(goal_id, "do not bypass diagnosis")
