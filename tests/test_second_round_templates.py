from __future__ import annotations

from pathlib import Path
import json

import pytest

from executor.codex_runner import _validate_json_schema
from executor.config import ExecutorConfig
from executor.router import classify_goal
from executor.service import ExecutorService


ENGINE_ROOT = Path.home() / "agentos-engine"


def _service(tmp_path: Path) -> tuple[ExecutorService, Path]:
    project = tmp_path / "project"
    project.mkdir()
    return (
        ExecutorService(
            ExecutorConfig(
                data_root=tmp_path / "platform",
                agentos_root=ENGINE_ROOT,
                allowed_project_roots=(tmp_path,),
                memory_root=tmp_path / "memory",
            )
        ),
        project,
    )


def test_loop_route_uses_bounded_local_template_and_compiles(tmp_path):
    service, project = _service(tmp_path)
    envelope = classify_goal("持续迭代本地解析器直到测试通过")
    assert envelope["task_type"] == "loop"
    assert envelope["route_rule"] == "RT8"
    assert service.config.template_path("loop").parent.name == "templates"

    created = service.store.create("持续迭代本地解析器直到测试通过", project)
    plan = created["plan_draft"]
    assert [node["id"] for node in plan["nodes"]] == [
        "define_exit_contract",
        "execute_bounded_loop",
        "verify_exit",
        "critic_review",
    ]
    assert plan["limits"]["node_timeout_s"] == 1200
    schema = plan["nodes"][0]["outputs"]["schema"]
    with pytest.raises(ValueError, match="above maximum"):
        _validate_json_schema(
            {
                "objective": "bounded loop",
                "max_iterations": 6,
                "max_wall_time_minutes": 10,
                "exit_conditions": ["tests pass"],
                "stop_conditions": ["time reached"],
            },
            schema,
        )
    service.store.approve(created["goal_id"])
    assert service.compile(created["goal_id"])["state"] == "READY_TO_LAUNCH"


def test_ops_template_has_one_apply_gate_and_compiles(tmp_path):
    service, project = _service(tmp_path)
    created = service.store.create("部署这个完整功能到生产服务", project)
    plan = created["plan_draft"]

    assert created["envelope"]["task_type"] == "ops"
    gates = [node for node in plan["nodes"] if isinstance(node.get("gate"), dict)]
    assert len(gates) == 1
    assert gates[0]["id"] == "apply_operation"
    assert gates[0]["gate"]["type"] == "irreversible"
    service.store.approve(created["goal_id"])
    assert service.compile(created["goal_id"])["state"] == "READY_TO_LAUNCH"


def test_launchctl_disable_routes_to_ops_irreversible_gate(tmp_path):
    service, project = _service(tmp_path)
    created = service.store.create("禁用 launchctl 中的故障 LaunchAgent", project)

    assert created["envelope"]["task_type"] == "ops"
    assert created["envelope"]["risk"] == "irreversible"
    gated = [node for node in created["plan_draft"]["nodes"] if isinstance(node.get("gate"), dict)]
    assert [(node["id"], node["gate"]["type"]) for node in gated] == [("apply_operation", "irreversible")]


def test_compiler_auto_gate_cannot_be_lost_between_engine_and_codex_runner(tmp_path):
    service, project = _service(tmp_path)
    created = service.store.create("实现一个本地功能并验证", project)
    plan = created["plan_draft"]
    plan["schema_version"] = "p0b"
    plan["nodes"][0]["brief"]["objective"] = "现在部署到生产服务"
    service.store.update_plan(created["goal_id"], plan, created["plan_sha256"])
    service.store.approve(created["goal_id"])

    with pytest.raises(ValueError, match="automatic safety gate"):
        service.compile(created["goal_id"])

    assert service.store.get(created["goal_id"])["state"] == "COMPILE_BLOCKED"


def test_rejected_gate_never_recompiles_or_becomes_dispatchable(tmp_path):
    service, project = _service(tmp_path)
    created = service.store.create("部署这个完整功能到生产服务", project)
    goal_id = created["goal_id"]
    service.store.approve(goal_id)
    service.compile(goal_id)
    plan = service.store.get(goal_id, include_plan=True)["plan"]
    node = next(item for item in plan["nodes"] if isinstance(item.get("gate"), dict))
    run_root = service.store.goal_dir(goal_id) / "runs" / plan["runTag"]
    gates = run_root / "_gates"
    gates.mkdir(exist_ok=True)
    (gates / f"{node['id']}.question.json").write_text(
        json.dumps(
            {
                "gate_id": node["id"],
                "gate_type": node["gate"]["type"],
                "question": "Proceed?",
                "options": node["gate"]["options"],
            }
        ),
        encoding="utf-8",
    )
    service.store.set_state(goal_id, "PAUSED_AT_GATE", actor="system", action="fixture.paused", force=True)

    rejected = service.answer_gate(goal_id, node["id"], decision="reject", rationale="Risk is not acceptable", answered_by="user")

    assert rejected["state"] == "REJECTED"
    assert not (run_root / "_compiled.resume.js").exists()
    assert rejected["runtime"]["health"] == "ok"
    assert rejected["runtime"]["last_error"]["class"] == "gate_not_approved"
