import pytest
from httpx import ASGITransport, AsyncClient

from server import main
from server.main import MAX_LIMIT, app


@pytest.mark.anyio
async def test_overview_returns_ten_empty_source_results():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/overview")
    assert response.status_code == 200
    payload = response.json()
    assert len(payload) == 10
    assert {item["status"] for item in payload} == {"empty"}
    assert {item["error_code"] for item in payload} == {"none"}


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
