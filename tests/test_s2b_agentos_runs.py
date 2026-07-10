from __future__ import annotations

import json
import os
import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path

from server.adapters.agentos_runs import AgentosRunsAdapter


def _iso(delta_seconds: int = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=delta_seconds)).isoformat().replace("+00:00", "Z")


def _ledger(root: Path, run_tag: str, **overrides):
    run_root = root / "records" / run_tag
    run_root.mkdir(parents=True, exist_ok=True)
    ledger = {
        "schema_version": "agentos.durable.v1",
        "plan_id": f"plan-{run_tag}",
        "runTag": run_tag,
        "runRoot": str(run_root),
        "artifacts_dir": str(root / "records"),
        "plan_path": str(run_root / "plan.json"),
        "plan_sha256": "a" * 64,
        "compiler_path": "/readonly/plan-compile.js",
        "compiler_sha256": "b" * 64,
        "compiled_path": str(run_root / "compiled.js"),
        "compiled_sha256": "c" * 64,
        "generation": 1,
        "workflow_run_id": None,
        "state": "running",
        "health": "ok",
        "pause_kind": None,
        "pid": os.getpid(),
        "host": socket.gethostname(),
        "started_at": _iso(-10),
        "updated_at": _iso(),
        "heartbeat_at": _iso(),
        "heartbeat_ttl_s": 180,
        "current_layer": 1,
        "current_nodes": ["runner"],
        "last_completed_layer": 0,
        "node_status": {"prep": "done", "runner": "running", "todo": "pending"},
        "artifacts": {},
        "pending_gates": [],
        "paused_envelope_path": None,
        "last_error": None,
        "last_return_envelope": {},
        "next_action": {"kind": "resume_workflow", "reason": "continue", "command_hint": "SECRET COMMAND MUST NOT LEAK"},
    }
    ledger.update(overrides)
    (run_root / "_durable.json").write_text(json.dumps(ledger), encoding="utf-8")
    runs_dir = root / "records" / "_runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    (runs_dir / f"{run_tag}.json").write_text(
        json.dumps(
            {
                "schema_version": "agentos.durable.v1",
                "plan_id": ledger.get("plan_id"),
                "runTag": run_tag,
                "runRoot": str(run_root),
                "durable_path": str(run_root / "_durable.json"),
                "generation": 1,
                "updated_at": _iso(),
            }
        ),
        encoding="utf-8",
    )
    return run_root


def _collect(root: Path, **kwargs):
    return AgentosRunsAdapter([root], **kwargs).collect()


def test_running_fresh_heartbeat_is_ok(tmp_path):
    _ledger(tmp_path, "fresh")

    result = _collect(tmp_path)

    assert result.status == "ok"
    item = result.data["items"][0]
    assert item["runTag"] == "fresh"
    assert item["panel_health"] == "ok"
    assert item["node_status"] == {"done": 1, "failed": 0, "running": 1, "pending": 1}
    assert "command_hint" not in json.dumps(result.to_dict())


def test_running_expired_heartbeat_live_pid_is_stale(tmp_path):
    _ledger(tmp_path, "stale", heartbeat_at=_iso(-3600), heartbeat_ttl_s=1, pid=os.getpid())

    result = _collect(tmp_path)

    assert result.status == "ok"
    assert result.data["items"][0]["panel_health"] == "stale_heartbeat"


def test_running_expired_heartbeat_dead_pid_is_pid_dead(tmp_path):
    _ledger(tmp_path, "dead", heartbeat_at=_iso(-3600), heartbeat_ttl_s=1, pid=99999999)

    result = _collect(tmp_path)

    assert result.status == "ok"
    assert result.data["items"][0]["panel_health"] == "pid_dead"


def test_completed_run_is_ok_even_with_old_heartbeat(tmp_path):
    _ledger(tmp_path, "done", state="completed", heartbeat_at=_iso(-3600), heartbeat_ttl_s=1, pid=99999999, node_status={"x": "done"})

    result = _collect(tmp_path)

    item = result.data["items"][0]
    assert item["state"] == "completed"
    assert item["panel_health"] == "ok"
    assert item["node_status"]["done"] == 1


def test_schema_drift_bad_durable_goes_to_errors_without_crashing_card(tmp_path):
    run_root = tmp_path / "records" / "bad"
    run_root.mkdir(parents=True)
    (run_root / "_durable.json").write_text(json.dumps({"schema_version": "wrong"}), encoding="utf-8")
    runs_dir = tmp_path / "records" / "_runs"
    runs_dir.mkdir()
    (runs_dir / "bad.json").write_text(json.dumps({"runRoot": str(run_root)}), encoding="utf-8")

    result = _collect(tmp_path)

    assert result.status == "degraded"
    assert result.error_code == "schema_drift"
    assert result.partial is True
    assert result.data["items"] == []
    assert result.data["errors"][0]["error_code"] == "schema_drift"


def test_runs_index_does_not_follow_run_root_outside_configured_roots(tmp_path):
    configured_root = tmp_path / "configured"
    outside_root = tmp_path / "outside"
    _ledger(configured_root, "good")
    outside_run_root = _ledger(outside_root, "evil")

    runs_dir = configured_root / "records" / "_runs"
    (runs_dir / "evil.json").write_text(
        json.dumps(
            {
                "schema_version": "agentos.durable.v1",
                "plan_id": "plan-evil",
                "runTag": "evil",
                "runRoot": str(outside_run_root),
                "durable_path": str(outside_run_root / "_durable.json"),
                "generation": 1,
                "updated_at": _iso(),
            }
        ),
        encoding="utf-8",
    )

    result = _collect(configured_root)

    run_tags = {item["runTag"] for item in result.data["items"]}
    assert run_tags == {"good"}
    assert any(
        error.get("error_code") == "permission_denied"
        and str(outside_run_root.resolve()) in error.get("reason", "")
        and error.get("path") == str(runs_dir / "evil.json")
        for error in result.data["errors"]
    )


def test_legacy_status_json_is_marked_legacy(tmp_path):
    legacy_root = tmp_path / "mission-route" / "records" / "e2e-0708"
    legacy_root.mkdir(parents=True)
    (legacy_root / "_status.json").write_text(json.dumps({"researcher": "done", "critic": "failed"}), encoding="utf-8")

    result = _collect(tmp_path)

    assert result.status == "ok"
    assert result.data["items"] == [
        {
            "kind": "legacy",
            "runTag": "e2e-0708",
            "plan_id": None,
            "state": "legacy",
            "panel_health": "unknown(legacy)",
            "ledger_health": None,
            "pause_kind": None,
            "current_layer": None,
            "node_status": {"done": 1, "failed": 1, "running": 0, "pending": 0},
            "pending_gates_count": 0,
            "pending_gates": [],
            "gate_items": [],
            "next_action": {"kind": None, "reason": "legacy _status.json only"},
            "updated_at": result.data["items"][0]["updated_at"],
            "heartbeat_at": None,
            "runRoot": str(legacy_root),
        }
    ]


def test_gate_audit_json_is_summarized(tmp_path):
    run_root = _ledger(tmp_path, "gated", pending_gates=["approve"], pause_kind="gate")
    (run_root / "compiled.js.gate-audit.json").write_text(
        json.dumps(
            [
                {"rule": "R3", "node_id": "deploy", "severity": "irreversible", "suppressed": False, "selected": True},
                {"rule": "R4", "node_id": "ship", "severity": "irreversible", "suppressed": True, "selected": True},
                {"rule": "R6", "node_id": "ship", "severity": "irreversible", "suppressed": False, "selected": False},
            ]
        ),
        encoding="utf-8",
    )

    result = _collect(tmp_path)

    item = result.data["items"][0]
    assert item["pending_gates_count"] == 1
    assert item["pending_gates"] == ["approve"]
    assert item["gates"] == {"total": 3, "suppressed": 1, "selected_rules": ["R3", "R4"]}


def test_gate_question_projection_is_allowlisted_and_bounded(tmp_path):
    run_root = _ledger(tmp_path, "question", pending_gates=["approve"], pause_kind="gate", state="paused")
    gates = run_root / "_gates"
    gates.mkdir()
    (gates / "approve.question.json").write_text(
        json.dumps(
            {
                "gate_id": "approve",
                "gate_type": "irreversible",
                "question": "Deploy now?",
                "context_summary": "Evidence only",
                "options": [{"id": "yes", "label": "Continue", "note": "Reviewed"}],
                "answer_expected_path": "/must/not/project",
                "secret": "must not leak",
            }
        ),
        encoding="utf-8",
    )

    result = _collect(tmp_path)

    item = result.data["items"][0]
    assert item["gate_items"] == [
        {
            "gate_id": "approve",
            "status": "waiting",
            "gate_type": "irreversible",
            "question": "Deploy now?",
            "context_summary": "Evidence only",
            "options": [{"id": "yes", "label": "Continue", "note": "Reviewed"}],
        }
    ]
    assert "answer_expected_path" not in json.dumps(item)
    assert "secret" not in json.dumps(item)


def test_gate_question_symlink_escape_is_rejected(tmp_path):
    run_root = _ledger(tmp_path, "escape", pending_gates=["approve"], pause_kind="gate", state="paused")
    gates = run_root / "_gates"
    gates.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"gate_id": "approve"}), encoding="utf-8")
    (gates / "approve.question.json").symlink_to(outside)

    result = _collect(tmp_path)

    assert result.status == "degraded"
    assert result.data["items"][0]["gate_items"] == []
    assert any(error["error_code"] == "permission_denied" for error in result.data["errors"])


def test_platform_goal_state_disambiguates_compile_only_ledger(tmp_path):
    run_root = _ledger(tmp_path, "compiled")
    goal_dir = run_root.parent.parent
    (goal_dir / "goal.json").write_text(
        json.dumps({"schema_version": "agentos.goal.v1", "state": "READY_TO_LAUNCH"}),
        encoding="utf-8",
    )

    result = _collect(tmp_path)

    item = result.data["items"][0]
    assert item["platform_state"] == "READY_TO_LAUNCH"
    assert item["state"] == "ready_to_launch"
    assert item["panel_health"] == "ok"


def test_scan_file_limit_marks_partial_and_degraded(tmp_path):
    noisy = tmp_path / "noise"
    noisy.mkdir()
    for index in range(6):
        (noisy / f"{index}.txt").write_text("x", encoding="utf-8")

    result = _collect(tmp_path, max_files=5)

    assert result.status == "degraded"
    assert result.error_code == "truncated"
    assert result.partial is True
    assert result.data["files_seen"] == 6
    assert result.data["errors"][0]["error_code"] == "truncated"
