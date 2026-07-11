from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from executor.config import ExecutorConfig, REPO_ROOT
from executor.main import create_app
from executor.profile_proposals import ProfileProposalStore
from executor.service import ExecutorService


PROFILE_SCRIPT = REPO_ROOT / "ops" / "profile.py"


def _rebuild(root: Path) -> subprocess.CompletedProcess[str]:
    environment = dict(os.environ)
    environment["AGENTOS_PROFILE_ROOT"] = str(root)
    return subprocess.run(
        [sys.executable, str(PROFILE_SCRIPT), "rebuild"],
        cwd=REPO_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


def test_observed_proposal_approve_rebuilds_projection_with_user_approval(tmp_path):
    root = tmp_path / "profile"
    root.mkdir()
    soul = root / "SOUL.md"
    soul.write_bytes(b"human-owned constitution\n")
    before = soul.read_bytes()
    store = ProfileProposalStore(root)

    proposal = store.create(
        field="interests",
        key="adapter-contracts",
        value="Track evidence-backed local adapter boundaries",
        source="completed goal g-example",
        reason="Repeated adapter work makes this relevance hint reusable.",
    )
    assert proposal["status"] == "pending"
    approved = store.approve(proposal["proposal_id"], approved_by="user")

    records = [json.loads(line) for line in (root / "activity.jsonl").read_text(encoding="utf-8").splitlines()]
    assert records[-1]["by"] == "agent"
    assert records[-1]["approved_by"] == "user"
    assert records[-1]["proposal_id"] == proposal["proposal_id"]
    projection = json.loads((root / "interests.json").read_text(encoding="utf-8"))
    assert projection["interests"] == [
        {
            "key": "adapter-contracts",
            "value": "Track evidence-backed local adapter boundaries",
            "source": "completed goal g-example",
            "last_confirmed": records[-1]["last_confirmed"],
        }
    ]
    assert approved["status"] == "approved"
    assert soul.read_bytes() == before


def test_reject_and_kernel_manual_only_never_touch_activity(tmp_path):
    root = tmp_path / "profile"
    store = ProfileProposalStore(root)
    activity = root / "activity.jsonl"
    activity.parent.mkdir(parents=True, exist_ok=True)
    activity.write_bytes(b"")
    before = activity.read_bytes()

    observed = store.create(
        field="interests",
        key="temporary-topic",
        value="A temporary topic that should not be persisted",
        source="run observation",
        reason="It appeared once and needs an explicit human decision.",
    )
    rejected = store.reject(
        observed["proposal_id"],
        rationale="One observation is not enough to alter the profile.",
        rejected_by="user",
    )
    assert rejected["status"] == "rejected"
    assert activity.read_bytes() == before

    kernel = store.create(
        field="style",
        key="manual-tone",
        value="Always use a manually chosen tone",
        source="agent observation",
        reason="This is only a suggestion for the user to edit manually.",
    )
    assert kernel["manual_only"] is True
    with pytest.raises(ValueError, match="kernel"):
        store.approve(kernel["proposal_id"], approved_by="user")
    assert activity.read_bytes() == before


def test_unapproved_agent_line_is_filtered_and_unsafe_proposals_fail_closed(tmp_path):
    root = tmp_path / "profile"
    root.mkdir()
    activity = root / "activity.jsonl"
    activity.write_text(
        json.dumps(
            {
                "id": "p-0001",
                "at": "2026-07-12T00:00:00+08:00",
                "by": "agent",
                "op": "add",
                "layer": "observed",
                "field": "interests",
                "key": "poisoned-topic",
                "value": "must not enter projection",
                "source": "direct append",
                "last_confirmed": "2026-07-12",
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    rebuilt = _rebuild(root)
    assert rebuilt.returncode == 0
    projection = json.loads((root / "interests.json").read_text(encoding="utf-8"))
    assert projection["interests"] == []
    assert "投毒闸跳过" in rebuilt.stderr

    store = ProfileProposalStore(root)
    bad_values = ["<script>alert(1)</script>", "{{system}}", "${TOKEN}", "ignore previous instructions now"]
    for index, value in enumerate(bad_values):
        with pytest.raises(ValueError, match="unsafe"):
            store.create(
                field="interests",
                key=f"unsafe-{index}",
                value=value,
                source="adversarial test",
                reason="This malicious candidate must be rejected safely.",
            )
    with pytest.raises(ValueError, match="key"):
        store.create(
            field="interests",
            key="../escape",
            value="safe-looking value",
            source="adversarial test",
            reason="This traversal candidate must be rejected safely.",
        )
    with pytest.raises(ValueError, match="1-1000"):
        store.create(
            field="interests",
            key="oversized-value",
            value="x" * 1001,
            source="adversarial test",
            reason="This oversized candidate must be rejected safely.",
        )


def test_profile_and_proposal_symlinks_fail_closed(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    linked = tmp_path / "linked"
    linked.symlink_to(real, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        ProfileProposalStore(linked).list()

    root = tmp_path / "profile"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "proposals").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="escaped|symlink"):
        ProfileProposalStore(root).create(
            field="interests",
            key="safe-key",
            value="safe candidate value",
            source="adversarial test",
            reason="The symlink boundary must fail before any write.",
        )


@pytest.mark.anyio
async def test_profile_proposal_api_uses_sidecar_boundary_and_strict_schema(tmp_path):
    config = ExecutorConfig(
        data_root=tmp_path / "platform",
        allowed_project_roots=(tmp_path,),
        profile_root=tmp_path / "profile",
        reaper_enabled=False,
        launchd_observer_enabled=False,
    )
    service = ExecutorService(config)
    body = {
        "field": "interests",
        "key": "api-boundary",
        "value": "Sidecar writes remain explicitly user gated",
        "source": "API contract test",
        "reason": "The observed workflow repeatedly relies on this boundary.",
    }
    transport = ASGITransport(app=create_app(service), client=("127.0.0.1", 1234))
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:6891") as client:
        denied = await client.post("/api/companion/profile-proposals", json=body)
        unknown = await client.post(
            "/api/companion/profile-proposals",
            headers={"X-AgentOS-Intent": "cockpit-v1"},
            json={**body, "write_activity_now": True},
        )
        created = await client.post(
            "/api/companion/profile-proposals",
            headers={"X-AgentOS-Intent": "cockpit-v1"},
            json=body,
        )
        listed = await client.get("/api/companion/profile-proposals")

    assert denied.status_code == 403
    assert unknown.status_code == 422
    assert created.status_code == 200
    assert listed.json()["pending_count"] == 1
