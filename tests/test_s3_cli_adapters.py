from __future__ import annotations

import json

import pytest
from httpx import ASGITransport, AsyncClient

from server import main
from server.adapters.tmux import TmuxAdapter
from server.adapters.trellis_mem import TrellisMemService
from server.adapters.trellis_tasks import TrellisTasksAdapter
from server.proc import ProcCompleted, ProcError


def _completed(stdout: str = "", stderr: str = "", returncode: int = 0) -> ProcCompleted:
    return ProcCompleted(("fixture",), returncode, stdout, stderr)


def test_tmux_all_sockets_without_server_is_empty(tmp_path):
    for name in ["default", "tmuxdash"]:
        (tmp_path / name).touch()

    def runner(template, **kwargs):
        assert kwargs.get("check") is False
        return _completed(stderr="no server running on /tmp/tmux", returncode=1)

    result = TmuxAdapter(runner=runner, socket_dir=tmp_path).collect()

    assert result.status == "empty"
    assert result.reason == "tmux 未运行"
    assert result.data["sockets_checked"] == ["default", "tmuxdash"]
    assert result.data["count"] == 0


def test_tmux_timeout_maps_to_error(tmp_path):
    (tmp_path / "default").touch()

    def runner(template, **kwargs):
        raise ProcError("timeout", "command timed out after 3s: tmux")

    result = TmuxAdapter(runner=runner, socket_dir=tmp_path).collect()

    assert (result.status, result.error_code) == ("error", "timeout")


def test_tmux_parses_pane_fixture(tmp_path):
    (tmp_path / "default").touch()

    def runner(template, **kwargs):
        if template == "tmux_default_list_sessions":
            return _completed(stdout="main: 1 windows\n")
        if template == "tmux_default_list_panes":
            return _completed(stdout="main|0|1|/repo|12345|zsh\n")
        raise AssertionError(template)

    result = TmuxAdapter(runner=runner, socket_dir=tmp_path).collect()

    assert result.status == "ok"
    assert result.data["items"] == [
        {
            "socket": "default",
            "session_name": "main",
            "window_index": 0,
            "pane_index": 1,
            "pane_current_path": "/repo",
            "pane_pid": 12345,
            "pane_current_command": "zsh",
        }
    ]


def test_trellis_tasks_bad_task_json_degrades(tmp_path):
    tasks = tmp_path / "project" / ".trellis" / "tasks"
    good = tasks / "good"
    bad = tasks / "bad"
    good.mkdir(parents=True)
    bad.mkdir()
    (good / "task.json").write_text(json.dumps({"id": "t1", "title": "Good", "status": "todo", "priority": "P1", "assignee": "me"}), encoding="utf-8")
    (bad / "task.json").write_text("{", encoding="utf-8")

    result = TrellisTasksAdapter([tmp_path]).collect()

    assert result.status == "degraded"
    assert result.error_code == "parse_error"
    assert result.partial is True
    assert result.data["count"] == 1
    assert result.data["items"][0]["task_id"] == "t1"
    assert result.data["parse_failures"][0]["path"].endswith("/bad")


def _projects_stdout() -> str:
    return """active projects
2026-07-09 06:59  sessions= 96 (claude:96)  ~/projects/demo

1 project(s)
"""


def test_trellis_mem_rejects_unknown_bucket_and_injected_queries():
    service = TrellisMemService(runner=lambda template, **kwargs: _completed(stdout=_projects_stdout()))
    buckets = service.refresh_buckets()
    bucket_id = buckets.data["items"][0]["id"]

    assert service.search("../../etc", "agentos").error_code == "permission_denied"
    for query in ["--global", "-x", "agent\x00os"]:
        result = service.search(bucket_id, query)
        assert (result.status, result.error_code) == ("error", "parse_error")


def test_trellis_mem_search_uses_bucket_cwd_and_projects_allowlist():
    calls = []

    def runner(template, **kwargs):
        calls.append((template, kwargs))
        if template == "trellis_mem_projects":
            return _completed(stdout=_projects_stdout())
        if template == "trellis_mem_search":
            assert kwargs["cwd"].endswith("/projects/demo")
            assert kwargs["query"] == "agentos"
            return _completed(
                stdout=json.dumps(
                    [
                        {
                            "session": {"id": "s1", "cwd": "/cwd", "updated": "2026-07-09T00:00:00Z", "filePath": "/secret/raw.jsonl"},
                            "score": 1.25,
                            "hit_count": 2,
                            "excerpts": [{"snippet": "x" * 400}],
                        }
                    ]
                )
            )
        raise AssertionError(template)

    service = TrellisMemService(runner=runner)
    bucket_id = service.refresh_buckets().data["items"][0]["id"]
    result = service.search(bucket_id, "agentos")

    assert result.status == "ok"
    assert result.data["items"] == [
        {"session_id": "s1", "cwd": "/cwd", "updated": "2026-07-09T00:00:00Z", "score": 1.25, "hit_count": 2, "excerpts": ["x" * 300]}
    ]
    assert calls[1][0] == "trellis_mem_search"


@pytest.mark.anyio
async def test_trellis_mem_api_rejects_bad_bucket_and_q(monkeypatch):
    class FakeService:
        def refresh_buckets(self):
            return TrellisMemService(runner=lambda template, **kwargs: _completed(stdout=_projects_stdout())).refresh_buckets()

        def search(self, bucket, q):
            return TrellisMemService(runner=lambda template, **kwargs: _completed(stdout=_projects_stdout())).search(bucket, q)

    monkeypatch.setattr(main, "trellis_mem_service", FakeService())
    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as client:
        response = await client.get("/api/sources/trellis-mem/search", params={"bucket": "bad", "q": "agentos"})
        bad_q = await client.get("/api/sources/trellis-mem/search", params={"bucket": "bad", "q": "--global"})

    assert response.status_code == 400
    assert response.json()["error_code"] == "permission_denied"
    assert bad_q.status_code == 400
