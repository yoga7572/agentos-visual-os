from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from server import main
from server.fleet import build_fleet
from server.main import app


def _result(items):
    return {"status": "ok", "data": {"items": items}, "partial": False}


def test_fleet_attention_sorting_and_null_fields():
    now = 1_000.0
    payload = build_fleet(
        {
            "cc-live": _result(
                [
                    {
                        "project": "p",
                        "session_id": "cc1",
                        "last_event_type": "assistant",
                        "last_tool_name": "Bash",
                        "mtime": 995,
                        "started_ts": "1970-01-01T00:00:00+00:00",
                        "waiting_hint": True,
                    }
                ]
            ),
            "fanout-live": _result([{"project": "p", "session_id": "cc1", "agents": [{"label_or_id": "reviewer", "growing": True}], "workflows": [{"name": "wf", "result_lines": 2}]}]),
            "agentos-runs": _result(
                [
                    {"runTag": "run-fail", "plan_id": "plan", "state": "failed", "panel_health": "ok", "updated_at": "1970-01-01T00:16:30+00:00", "next_action": {"kind": "inspect_failure"}},
                    {"runTag": "run-ok", "plan_id": "plan", "state": "running", "panel_health": "ok", "updated_at": "1970-01-01T00:16:39+00:00", "next_action": {"kind": "resume_workflow"}},
                ]
            ),
            "codex-events": _result([{"basename": "last-write-1.events.jsonl", "mtime": 997}]),
        },
        now=now,
    )

    assert [row["attention"] for row in payload["rows"][:2]] == ["waiting", "stuck"]
    waiting = payload["rows"][0]
    assert waiting["host_kind"] == "cc"
    assert waiting["last_action"] == {"type": "assistant", "tool_name": "Bash", "ago_seconds": 5}
    assert waiting["fanout"] == {"workflows": [{"name": "wf", "result_lines": 2}], "agents": [{"label": "reviewer", "growing": True}]}
    codex = next(row for row in payload["rows"] if row["host_kind"] == "codex")
    assert codex["project"] is None
    assert codex["started_ago_seconds"] is None
    assert set(codex) == {"host_kind", "project", "short_id", "last_action", "started_ago_seconds", "fanout", "attention", "attention_reason"}


def test_fleet_survives_degraded_or_missing_sources_and_recent_ended():
    now = 1_000.0
    payload = build_fleet(
        {
            "cc-live": {"status": "degraded", "data": {"errors": [{"reason": "bad"}]}, "partial": True},
            "fanout-live": _result([{"project": "p", "session_id": "orphan", "agents": [], "workflows": []}]),
            "agentos-runs": _result([{"runTag": "done", "plan_id": "plan", "state": "completed", "updated_at": "1970-01-01T00:16:20+00:00"}]),
            "codex-events": _result([{"basename": "repo--last-write-2.events.jsonl", "mtime": 10}]),
        },
        now=now,
    )

    assert payload["rows"][0]["short_id"] == "orphan"
    assert payload["rows"][0]["last_action"]["type"] == "fanout_live"
    assert len(payload["recent_ended"]) == 2
    assert payload["recent_ended"][0]["host_kind"] == "plan_graph"
    assert payload["recent_ended"][1]["project"] == "repo"


def test_compile_only_platform_run_is_not_presented_as_live():
    payload = build_fleet(
        {
            "agentos-runs": _result(
                [
                    {
                        "runTag": "compiled-only",
                        "state": "ready_to_launch",
                        "platform_state": "READY_TO_LAUNCH",
                        "panel_health": "ok",
                        "pending_gates_count": 0,
                    }
                ]
            )
        },
        now=1_000.0,
    )

    assert payload["rows"] == []


@pytest.mark.anyio
async def test_fleet_endpoint_reads_scheduler_cache(monkeypatch):
    class FakeScheduler:
        def source(self, source_id):
            if source_id == "cc-live":
                return _result([{"project": "p", "session_id": "s", "last_event_type": "assistant", "waiting_hint": True}])
            return {"status": "empty", "data": {"items": []}, "partial": False}

    monkeypatch.setattr(main, "scheduler", FakeScheduler())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/fleet")

    assert response.status_code == 200
    payload = response.json()
    assert payload["rows"][0]["attention"] == "waiting"
    assert payload["rows"][0]["last_action"]["tool_name"] is None
