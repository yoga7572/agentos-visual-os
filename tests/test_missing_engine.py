"""Behaviour of a fresh clone: no external plan engine and no local configuration."""
from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from executor import operator_cli
from executor.config import REPO_ROOT, ExecutorConfig
from executor.main import create_app
from executor.service import ExecutorService


def _service(tmp_path) -> ExecutorService:
    return ExecutorService(
        ExecutorConfig(
            data_root=tmp_path / "platform",
            agentos_root=tmp_path / "no-engine",
            allowed_project_roots=(tmp_path, REPO_ROOT),
            reaper_enabled=False,
            launchd_observer_enabled=False,
        )
    )


@pytest.mark.anyio
@pytest.mark.parametrize("extra", [{"project_root": ""}, {"project_root": None}, {}])
async def test_operator_run_treats_an_empty_project_root_as_this_repo(tmp_path, monkeypatch, extra):
    service = _service(tmp_path)
    seen = {}

    def create_run(**kwargs):
        seen["root"] = service.config.validate_project_root(kwargs["project_root"])
        return {"goal_id": "g-test"}

    monkeypatch.setattr(service.operator, "create_run", create_run)
    async with AsyncClient(transport=ASGITransport(app=create_app(service)), base_url="http://127.0.0.1:6891") as client:
        response = await client.post(
            "/api/operator/runs",
            headers={"X-AgentOS-Intent": "cockpit-v1"},
            json={"template_id": "deep-research", "parameters": {"topic": "x"}, **extra},
        )

    assert response.status_code == 200
    assert seen["root"] == REPO_ROOT


def test_compile_without_engine_names_the_setting(tmp_path):
    service = _service(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    goal = service.store.create("部署 demo 服务并验证回滚", project)
    service.store.approve(goal["goal_id"])

    with pytest.raises(ValueError, match="AGENTOS_ENGINE_ROOT"):
        service.compile(goal["goal_id"])
    assert service.store.get(goal["goal_id"])["state"] == "COMPILE_FAILED"


def test_cli_without_engine_prints_one_line_instead_of_a_traceback(tmp_path, monkeypatch, capsys):
    service = _service(tmp_path)
    monkeypatch.setattr(operator_cli, "ExecutorService", lambda: service)

    code = operator_cli.main(["run", "deep-research", "--project", str(tmp_path), "--topic", "x"])

    error = capsys.readouterr().err
    assert code == 2
    assert error.startswith("agentos: ") and "AGENTOS_ENGINE_ROOT" in error
    assert len(error.strip().splitlines()) == 1


def test_claude_nodes_use_the_stock_cli_by_default(monkeypatch):
    monkeypatch.delenv("AGENTOS_CLAUDE_BIN", raising=False)
    assert ExecutorConfig.from_env().claude_bin == "claude"
    assert ExecutorConfig().claude_bin == "claude"
