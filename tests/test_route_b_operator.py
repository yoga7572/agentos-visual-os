from __future__ import annotations

import json
import subprocess
from pathlib import Path

from executor.app_server import CodexAppServer
from executor.config import ExecutorConfig
from executor.cursor_adapter import CursorACPAdapter
from executor.dispatcher import BindingRegistry, cursor_status, event_envelope
from executor.io import atomic_write_json, read_json, utc_now
from executor.handoff import ArtifactHandoffController
from executor.service import ExecutorService


ENGINE_ROOT = Path.home() / "agentos-engine"


def test_binding_registry_and_unified_event_envelope_are_explicit():
    registry = BindingRegistry()

    assert registry.resolve("claude")["adapter"] == "reclaude-cli"
    assert registry.resolve("codex-runner")["adapter"] == "app-server"
    assert registry.resolve("cursor")["minimum_version"] == "3.9.8"
    event = event_envelope(
        goal_id="g-test",
        node_id="critic_review",
        provider="codex",
        event_type="turn/completed",
        session_id="thread-1",
        payload={"authorization": "secret", "status": "completed"},
    )
    assert event["schema_version"] == "agentos.provider-event.v1"
    assert event["payload"]["authorization"] == "[REDACTED]"


def test_cursor_acp_probe_fails_closed_below_required_version(monkeypatch):
    monkeypatch.setattr("executor.dispatcher.shutil.which", lambda _binary: "/tmp/cursor")
    monkeypatch.setattr(
        "executor.dispatcher.subprocess.run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess([], 0, stdout="3.8.11\n", stderr=""),
    )

    status = cursor_status()

    assert status["ready"] is False
    assert status["reason"] == "cursor_upgrade_required"
    try:
        CursorACPAdapter().prepare(project_root=Path("/tmp/project"), run_root=Path("/tmp/run"))
    except ValueError as exc:
        assert "cursor_upgrade_required" in str(exc)
    else:
        raise AssertionError("Cursor ACP adapter must fail closed before the minimum version")


def test_app_server_turn_stops_for_approval_and_resumes_after_response(tmp_path):
    fake = tmp_path / "codex"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import json,sys\n"
        "for line in sys.stdin:\n"
        " m=json.loads(line)\n"
        " if m.get('method')=='initialize': print(json.dumps({'id':m['id'],'result':{}}),flush=True)\n"
        " elif m.get('method')=='thread/start': print(json.dumps({'id':m['id'],'result':{'thread':{'id':'thread-b'},'approvalPolicy':'on-request','approvalsReviewer':'user','sandbox':{'type':'readOnly','networkAccess':False},'model':'gpt-5.4'}}),flush=True)\n"
        " elif m.get('method')=='turn/start':\n"
        "  print(json.dumps({'id':m['id'],'result':{'turn':{'id':'turn-b'}}}),flush=True)\n"
        "  print(json.dumps({'id':900,'method':'item/commandExecution/requestApproval','params':{'threadId':'thread-b','turnId':'turn-b','itemId':'cmd-1','startedAtMs':1,'command':'touch proof'}}),flush=True)\n"
        " elif m.get('id')==900:\n"
        "  assert m['result']['decision']=='accept'\n"
        "  print(json.dumps({'method':'item/agentMessage/delta','params':{'threadId':'thread-b','turnId':'turn-b','itemId':'msg-1','delta':'# PASS'}}),flush=True)\n"
        "  print(json.dumps({'method':'turn/completed','params':{'threadId':'thread-b','turn':{'id':'turn-b','status':'completed'}}}),flush=True)\n"
        "  print(json.dumps({'method':'thread/tokenUsage/updated','params':{'threadId':'thread-b','turnId':'turn-b','tokenUsage':{'last':{'inputTokens':3,'cachedInputTokens':1,'outputTokens':2,'reasoningOutputTokens':0,'totalTokens':5},'total':{'inputTokens':13,'cachedInputTokens':4,'outputTokens':7,'reasoningOutputTokens':2,'totalTokens':22}}}}),flush=True)\n",
        encoding="utf-8",
    )
    fake.chmod(0o700)
    approvals = []
    events = []

    result = CodexAppServer(
        str(fake), project_root=tmp_path, run_root=tmp_path, sandbox="read-only", model="gpt-5.4"
    ).run_turn(
        "test",
        timeout_s=10,
        approval_handler=lambda method, params: approvals.append((method, params["itemId"])) or "accept",
        event_handler=events.append,
    )

    assert result.ok is True
    assert result.thread_id == "thread-b"
    assert result.final_text == "# PASS"
    assert result.usage == {
        "input_tokens": 13,
        "cached_input_tokens": 4,
        "output_tokens": 7,
        "reasoning_output_tokens": 2,
        "total_tokens": 22,
    }
    assert result.policy_receipt["unsupported"] == []
    assert approvals == [("item/commandExecution/requestApproval", "cmd-1")]
    assert any(event.get("event_type") == "turn/completed" for event in events)


def test_app_server_fails_loud_when_effective_policy_is_downgraded(tmp_path):
    fake = tmp_path / "codex-policy-mismatch"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import json,sys\n"
        "for line in sys.stdin:\n"
        " m=json.loads(line)\n"
        " if m.get('method')=='initialize': print(json.dumps({'id':m['id'],'result':{}}),flush=True)\n"
        " elif m.get('method')=='thread/start': print(json.dumps({'id':m['id'],'result':{'thread':{'id':'thread-mismatch'},'approvalPolicy':'never','approvalsReviewer':'user','sandbox':{'type':'dangerFullAccess'},'model':'gpt-5.4'}}),flush=True)\n",
        encoding="utf-8",
    )
    fake.chmod(0o700)

    result = CodexAppServer(
        str(fake), project_root=tmp_path, run_root=tmp_path, sandbox="read-only", model="gpt-5.4"
    ).run_turn(
        "test",
        timeout_s=5,
        approval_handler=lambda _method, _params: "decline",
        event_handler=lambda _event: None,
    )

    assert result.ok is False
    assert result.error_class == "effective_policy_mismatch"
    assert set(result.policy_receipt["unsupported"]) == {"approval_policy:never", "sandbox:danger-full-access"}


def test_inline_jsonrpc_gate_answer_does_not_restart_the_dag(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / ".git").mkdir()
    service = ExecutorService(
        ExecutorConfig(
            data_root=tmp_path / "platform",
            agentos_root=ENGINE_ROOT,
            allowed_project_roots=(tmp_path,),
            reaper_enabled=False,
            launchd_observer_enabled=False,
        )
    )
    created = service.operator.create_run(
        template_id="deep-research",
        parameters={"topic": "inline approval", "n_lanes": 1, "concurrency": 1, "lane_angles": ["protocol"]},
        project_root=project,
    )
    goal_id = created["goal_id"]
    service.store.approve(goal_id)
    service.compile(goal_id)
    goal = service.store.get(goal_id, include_plan=True)
    run_root = service.store.goal_dir(goal_id) / "runs" / goal["plan"]["runTag"]
    gates = run_root / "_gates"
    gates.mkdir(parents=True, exist_ok=True)
    atomic_write_json(
        gates / "lane_01-rpc-deadbeef.question.json",
        {
            "gate_id": "lane_01-rpc-deadbeef",
            "gate_type": "m2-approval",
            "question": "Approve?",
            "options": [{"id": "approve", "label": "Approve"}, {"id": "reject", "label": "Reject"}],
            "resume_mode": "inline-jsonrpc",
        },
    )
    durable = read_json(run_root / "_durable.json")
    durable.update(
        {
            "state": "paused",
            "health": "ok",
            "pause_kind": "gate",
            "node_status": {**durable["node_status"], "lane_01": "running"},
            "pending_gates": ["lane_01-rpc-deadbeef"],
            "heartbeat_at": utc_now(),
            "next_action": {"kind": "wait_for_answer", "reason": "test inline approval", "command_hint": ""},
        }
    )
    atomic_write_json(run_root / "_durable.json", durable)
    service.store.set_state(goal_id, "PAUSED_AT_GATE", actor="system", action="test.pause", force=True)

    answered = service.answer_gate(
        goal_id,
        "lane_01-rpc-deadbeef",
        decision="approve",
        rationale="bounded command is approved once",
        answered_by="user",
    )

    assert answered["state"] == "RUNNING"
    assert not (run_root / "_compiled.resume.js").exists()
    assert json.loads((run_root / "_durable.json").read_text())["pending_gates"] == []


def test_artifact_handoff_policy_encodes_cross_cli_redlines(tmp_path):
    value = ArtifactHandoffController().write_policy(
        tmp_path,
        {"runTag": "run-b", "nodes": [{"id": "plan"}, {"id": "implement"}]},
        {"plan": "claude-reclaude", "implement": "codex-interactive"},
    )

    assert value["event_ownership"] == "provider-events-not-git-status"
    assert value["commit_policy"] == "forbidden-without-separate-human-gate"
    assert value["merge_policy"] == "no-automatic-merge"
    assert json.loads((tmp_path / "handoff-policy.json").read_text())["scheduling_rule"].startswith("foreground")
