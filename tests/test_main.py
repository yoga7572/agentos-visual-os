import pytest
from httpx import ASGITransport, AsyncClient

from server import main
from server.contracts import SourceResult
from server.main import MAX_LIMIT, app
from server.registry import SOURCE_DEFINITIONS, SourceDefinition
from server.scheduler import SourceScheduler


def test_read_bff_has_no_mutating_http_routes():
    mutating = []
    for route in app.routes:
        methods = set(getattr(route, "methods", set()) or set())
        if methods & {"POST", "PUT", "PATCH", "DELETE"}:
            mutating.append((getattr(route, "path", ""), sorted(methods)))

    assert mutating == []


def test_overview_summary_is_computed_from_cached_source_statuses():
    local_scheduler = SourceScheduler(
        [SourceDefinition("a", "A", "a"), SourceDefinition("b", "B", "b"), SourceDefinition("c", "C", "c")],
        {},
    )
    local_scheduler._cache["a"] = SourceResult(status="ok", reason="ok").to_dict()
    local_scheduler._cache["b"] = SourceResult(status="degraded", error_code="truncated", partial=True, reason="partial").to_dict()
    local_scheduler._cache["c"] = SourceResult.empty("empty").to_dict()

    payload = local_scheduler.overview()

    assert payload["summary"] == {"ok_count": 1, "degraded_count": 1, "error_count": 0, "empty_count": 1}


def test_overview_summary_counts_error_with_partial_as_error_not_degraded():
    # 契约 §2：error 必须显式亮红，不因 partial=True 被误归入 degraded 桶。
    local_scheduler = SourceScheduler([SourceDefinition("a", "A", "a")], {})
    local_scheduler._cache["a"] = SourceResult(
        status="error", error_code="timeout", partial=True, reason="partial error"
    ).to_dict()

    payload = local_scheduler.overview()

    assert payload["summary"]["error_count"] == 1
    assert payload["summary"]["degraded_count"] == 0


@pytest.mark.anyio
async def test_overview_returns_registered_empty_source_results():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/overview")
    assert response.status_code == 200
    payload = response.json()
    assert len(payload["sources"]) == len(SOURCE_DEFINITIONS)
    assert payload["summary"] == {"ok_count": 0, "degraded_count": 0, "error_count": 0, "empty_count": len(SOURCE_DEFINITIONS)}
    assert {item["status"] for item in payload["sources"]} == {"empty"}
    assert {item["error_code"] for item in payload["sources"]} == {"none"}


@pytest.mark.anyio
async def test_overview_summary_reflects_degraded_source(monkeypatch):
    class FakeScheduler:
        def overview(self):
            return {
                "summary": {"ok_count": 1, "degraded_count": 1, "error_count": 0, "empty_count": 0},
                "sources": [
                    {"status": "ok", "error_code": "none", "partial": False, "data": {"id": "ok"}},
                    {"status": "degraded", "error_code": "truncated", "partial": True, "data": {"id": "bad"}},
                ],
            }

    monkeypatch.setattr(main, "scheduler", FakeScheduler())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/overview")

    assert response.status_code == 200
    assert response.json()["summary"]["degraded_count"] == 1


@pytest.mark.anyio
async def test_source_detail_caps_limit_at_200():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/sources/tmux?limit=500")
    assert response.status_code == 200
    assert response.json()["data"]["limit"] == MAX_LIMIT


@pytest.mark.anyio
async def test_approvals_returns_two_items_with_copyable_only_when_explicit():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/approvals")
    assert response.status_code == 200
    payload = response.json()
    assert [item["id"] for item in payload] == ["example-hook-deploy", "example-config-apply"]
    assert "copyable" not in payload[0]["commands"][0]
    assert payload[1]["commands"][0]["copyable"] is True
    assert "copyable" not in payload[1]["commands"][2]


@pytest.mark.anyio
async def test_approvals_parse_error_returns_contract_payload(tmp_path, monkeypatch):
    approvals_path = tmp_path / "approvals.yml"
    approvals_path.write_text(
        """
- id: bad
  title: bad
  status: pending
  risk_label: m2-approval
  summary: bad
  artifact_paths:
    - /tmp/agentos-visual-os-missing-artifact
  deploy_pointer: deploy
  commands:
    - text: "echo hi"
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(main, "APPROVALS_PATH", approvals_path)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/approvals")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "error"
    assert payload["error_code"] == "parse_error"
    assert "artifact path not found or unresolvable" in payload["reason"]
