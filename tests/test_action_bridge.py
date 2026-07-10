from __future__ import annotations

import json
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from executor.config import ExecutorConfig
from executor.main import create_app
from executor.service import ExecutorService


ENGINE_ROOT = Path.home() / "agentos-engine"


def _inventory() -> dict:
    return {
        "skills": [{"name": "demo-skill", "dir_name": "demo-skill"}],
        "mcp": [{"name": "demo-mcp"}],
        "trellis_incomplete": [{"project": "demo-project", "task_id": "task-1"}],
        "launch_agents": [{"label": "com.demo.agent"}],
    }


def _service(tmp_path: Path) -> tuple[ExecutorService, Path]:
    project = tmp_path / "project"
    project.mkdir()
    service = ExecutorService(
        ExecutorConfig(
            data_root=tmp_path / "platform",
            agentos_root=ENGINE_ROOT,
            allowed_project_roots=(tmp_path,),
            memory_root=tmp_path / "memory",
        )
    )
    service.assets.collect = _inventory
    return service, project


@pytest.mark.parametrize(
    ("kind", "target", "expected_type"),
    [
        ("skill.run", "demo-skill", "implement"),
        ("mcp.probe", "demo-mcp", "research"),
        ("trellis.cleanup", "demo-project::task-1", "ops"),
        ("launchd.diagnose", "com.demo.agent", "research"),
        ("launchd.propose_disable", "com.demo.agent", "ops"),
    ],
)
def test_capability_action_only_creates_reviewable_goal(tmp_path, kind, target, expected_type):
    service, project = _service(tmp_path)

    created = service.actions.create_goal(
        kind=kind,
        target=target,
        objective="核验选中能力并留下真实证据",
        project_root=project,
    )

    assert created["state"] == "PENDING_APPROVAL"
    assert created["envelope"]["task_type"] == expected_type
    assert created["plan_draft"]
    assert not (service.store.goal_dir(created["goal_id"]) / "codex-job.json").exists()
    action = json.loads((service.store.goal_dir(created["goal_id"]) / "action.json").read_text(encoding="utf-8"))
    assert action["execution"] == "goal-plan-graph-only"
    assert action["kind"] == kind
    if kind == "launchd.propose_disable":
        gated = [node for node in created["plan_draft"]["nodes"] if isinstance(node.get("gate"), dict)]
        assert [(node["id"], node["gate"]["type"]) for node in gated] == [("apply_operation", "irreversible")]


def test_capability_action_rejects_unobserved_target_and_unknown_kind(tmp_path):
    service, project = _service(tmp_path)
    with pytest.raises(ValueError, match="current inventory"):
        service.actions.create_goal(kind="skill.run", target="missing", objective="do work", project_root=project)
    with pytest.raises(ValueError, match="allowlisted"):
        service.actions.create_goal(kind="shell.run", target="demo-skill", objective="do work", project_root=project)
    assert service.store.list() == []


@pytest.mark.anyio
async def test_action_endpoint_requires_write_intent_and_does_not_auto_approve(tmp_path):
    service, project = _service(tmp_path)
    transport = ASGITransport(app=create_app(service), client=("127.0.0.1", 1234))
    body = {
        "kind": "mcp.probe",
        "target": "demo-mcp",
        "objective": "握手探活并记录服务是否真实可用",
        "project_root": str(project),
    }
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        denied = await client.post("/api/actions/goals", json=body)
        accepted = await client.post(
            "/api/actions/goals",
            json=body,
            headers={"X-AgentOS-Intent": "cockpit-v1"},
        )

    assert denied.status_code == 403
    assert accepted.status_code == 200
    assert accepted.json()["state"] == "PENDING_APPROVAL"
    assert len(service.store.list()) == 1

