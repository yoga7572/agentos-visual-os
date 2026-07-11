from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from executor.codex_runner import _codex_argv, _critic_verdict, _project_codex_stream_line, gate_decision_approved
from executor.config import ExecutorConfig
from executor.io import sha256_file
from executor.main import DispatchRequest
from executor.service import ExecutorService


ENGINE_ROOT = Path.home() / "agentos-engine"


def _fake_codex(tmp_path: Path) -> Path:
    path = tmp_path / "fake-codex"
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import json, re, sys, time\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "root = Path(__file__).parent\n"
        "if args[:2] == ['login', 'status']:\n"
        "    raise SystemExit(0)\n"
        "prompt = sys.stdin.read()\n"
        "match = re.search(r'^Node id: ([A-Za-z0-9_-]+)$', prompt, re.M)\n"
        "node = match.group(1) if match else 'unknown'\n"
        "mode_path = root / 'fake-codex.mode'\n"
        "mode = mode_path.read_text().strip() if mode_path.exists() else 'ok'\n"
        "with (root / 'fake-codex.events').open('a') as handle:\n"
        "    handle.write(f'start {node} {time.time()}\\n')\n"
        "print(json.dumps({'type':'thread.started','thread_id':f'thread-{node}'}), flush=True)\n"
        "print(json.dumps({'type':'turn.started'}), flush=True)\n"
        "if mode == 'slow': time.sleep(30)\n"
        "if mode == 'parallel': time.sleep(0.35)\n"
        "if mode == 'fail': raise SystemExit(7)\n"
        "out = Path(args[args.index('-o') + 1])\n"
        "out.parent.mkdir(parents=True, exist_ok=True)\n"
        "if mode == 'empty_critic' and node == 'critic_review':\n"
        "    out.write_text('')\n"
        "elif mode == 'fail_critic' and node == 'critic_review':\n"
        "    out.write_text('# FAIL\\n\\nEvidence does not satisfy the goal.\\n')\n"
        "elif '--output-schema' in args:\n"
        "    out.write_text(json.dumps({'value':'ok'}))\n"
        "elif node == 'critic_review':\n"
        "    out.write_text('# PASS\\n\\nEvidence satisfies the goal.\\n')\n"
        "else:\n"
        "    out.write_text(f'# {node}\\n\\nNode output.\\n')\n"
        "print(json.dumps({'type':'item.completed','item':{'id':f'item-{node}','type':'agent_message','text':'SECRET'}}), flush=True)\n"
        "print(json.dumps({'type':'turn.completed','usage':{'input_tokens':10,'cached_input_tokens':2,'output_tokens':4,'reasoning_output_tokens':1}}), flush=True)\n"
        "with (root / 'fake-codex.events').open('a') as handle:\n"
        "    handle.write(f'end {node} {time.time()}\\n')\n",
        encoding="utf-8",
    )
    path.chmod(0o700)
    return path


def _fake_codex_app_server(tmp_path: Path) -> Path:
    path = tmp_path / "fake-codex-app-server"
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import json,re,sys\n"
        "args=sys.argv[1:]\n"
        "if args[:2]==['login','status']: raise SystemExit(0)\n"
        "node='unknown'\n"
        "for line in sys.stdin:\n"
        " m=json.loads(line); method=m.get('method')\n"
        " if method=='initialize': print(json.dumps({'id':m['id'],'result':{'userAgent':'fake-codex/1','platformFamily':'unix','platformOs':'macos'}}),flush=True)\n"
        " elif method=='thread/start':\n"
        "  model=m['params'].get('model') or 'gpt-5.4'\n"
        "  print(json.dumps({'id':m['id'],'result':{'thread':{'id':'thread-'+node},'approvalPolicy':'on-request','approvalsReviewer':'user','sandbox':{'type':'workspaceWrite','writableRoots':[],'networkAccess':False},'model':model}}),flush=True)\n"
        " elif method=='turn/start':\n"
        "  prompt=m['params']['input'][0]['text']; match=re.search(r'^Node id: ([A-Za-z0-9_-]+)$',prompt,re.M); node=match.group(1) if match else 'unknown'\n"
        "  print(json.dumps({'id':m['id'],'result':{'turn':{'id':'turn-'+node}}}),flush=True)\n"
        "  text='# PASS\\n\\nEvidence satisfies the goal.\\n' if node=='critic_review' else '# '+node+'\\n\\nNode output.\\n'\n"
        "  print(json.dumps({'method':'item/agentMessage/delta','params':{'threadId':'thread-'+node,'turnId':'turn-'+node,'delta':text}}),flush=True)\n"
        "  usage={'inputTokens':13,'cachedInputTokens':4,'outputTokens':7,'reasoningOutputTokens':2,'totalTokens':22}\n"
        "  print(json.dumps({'method':'thread/tokenUsage/updated','params':{'threadId':'thread-'+node,'turnId':'turn-'+node,'tokenUsage':{'last':usage,'total':usage}}}),flush=True)\n"
        "  print(json.dumps({'method':'turn/completed','params':{'threadId':'thread-'+node,'turn':{'id':'turn-'+node,'status':'completed'}}}),flush=True)\n",
        encoding="utf-8",
    )
    path.chmod(0o700)
    return path


def _service(tmp_path: Path, *, mode: str = "ok") -> tuple[ExecutorService, Path, Path]:
    project = tmp_path / "project"
    project.mkdir()
    (project / ".git").mkdir()
    fake = _fake_codex(tmp_path)
    (tmp_path / "fake-codex.mode").write_text(mode, encoding="utf-8")
    config = ExecutorConfig(
        data_root=tmp_path / "platform",
        agentos_root=ENGINE_ROOT,
        allowed_project_roots=(tmp_path,),
        codex_channel_enabled=True,
        codex_bin=str(fake),
        codex_adapter="exec",
    )
    return ExecutorService(config), project, fake


def _node(run_root: Path, node_id: str, deps: list[str], *, critic: bool = False, json_output: bool = False) -> dict:
    output = {"artifact_path": str(run_root / f"{node_id}.md"), "format": "md"}
    if json_output:
        output = {
            "artifact_path": str(run_root / f"{node_id}.json"),
            "format": "json",
            "schema": {
                "type": "object",
                "required": ["value"],
                "properties": {"value": {"type": "string"}},
            },
        }
    return {
        "id": node_id,
        "deps": deps,
        "agent": {"type": "codex-runner", "model": "sonnet"},
        "brief": {
            "objective": f"Execute {node_id}",
            "context": "test DAG node",
            "constraints": ["stay local"],
            "success_criteria": "return a non-empty artifact",
        },
        "inputs": [str(run_root / f"{dep}.md") for dep in deps],
        "outputs": output,
        "verify": {"strategy": "non-empty artifact", "means": {"evidence_check": "read it"}},
        "is_critic": critic,
        "status": "pending",
    }


def _prepare_goal(
    service: ExecutorService,
    project: Path,
    *,
    parallel: bool = False,
    gated: bool = False,
    json_root: bool = False,
) -> str:
    created = service.store.create("调研 Codex 本地执行通道并独立复核", project)
    goal_id = created["goal_id"]
    run_root = service.store.goal_dir(goal_id) / "runs" / created["runTag"]
    roots = [_node(run_root, "root_a", [], json_output=json_root)]
    if parallel:
        roots.append(_node(run_root, "root_b", []))
    deps = [node["id"] for node in roots]
    critic = _node(run_root, "critic_review", deps, critic=True)
    critic["inputs"] = [str(Path(node["outputs"]["artifact_path"])) for node in roots]
    for node in [*roots, critic]:
        node["workdir"] = str(project.parent)
    if gated:
        critic["gate"] = {
            "type": "m2-approval",
            "question": "Approve critic?",
            "options": [
                {"id": "approve", "label": "Approve"},
                {"id": "reject", "label": "Reject"},
            ],
        }
    plan = {
        "schema_version": "p0b" if gated else "p0",
        "plan_id": f"goal-{goal_id}",
        "goal": "Codex test DAG",
        "runTag": created["runTag"],
        "artifacts_dir": str(service.store.goal_dir(goal_id) / "runs"),
        "limits": {"max_nodes": 8, "concurrency": 2, "token_budget": None, "node_timeout_s": 20, "degradation": "fail_fast"},
        "critic": {"enabled": True, "agent_type": "codex-runner"},
        "nodes": [*roots, critic],
    }
    service.store.update_plan(goal_id, plan, created["plan_sha256"])
    service.store.approve(goal_id)
    service.compile(goal_id)
    return goal_id


def _wait_for_state(service: ExecutorService, goal_id: str, states: set[str], *, timeout: float = 8) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        goal = service.store.get(goal_id, include_plan=True)
        if goal["state"] in states:
            return goal
        time.sleep(0.02)
    raise AssertionError(f"goal did not reach {states}: {service.store.get(goal_id)['state']}")


def _wait_until(predicate, *, timeout: float = 2) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition did not become true before timeout")


def test_codex_argv_is_ephemeral_sandboxed_and_never_bypasses(tmp_path):
    argv = _codex_argv(
        "codex",
        sandbox="workspace-write",
        project_root=tmp_path,
        run_root=tmp_path / "run",
        output_path=tmp_path / "out",
    )

    assert argv[:4] == ["codex", "-a", "never", "exec"]
    assert "--json" in argv and "--ephemeral" in argv
    assert "--ignore-user-config" not in argv
    assert "--dangerously-bypass-approvals-and-sandbox" not in argv
    assert "--dangerously-bypass-hook-trust" not in argv
    assert argv[-1] == "-"


def test_dispatch_request_defaults_to_codex():
    assert DispatchRequest().channel == "codex"


def test_provider_environments_drop_ambient_credentials_but_keep_reclaude_ca(tmp_path, monkeypatch):
    service, _project, _fake = _service(tmp_path)
    monkeypatch.setenv("PARENT_DATABASE_URL", "postgresql://prod:secret@example.test/db")
    monkeypatch.setenv("THIRD_PARTY_API_TOKEN", "fake-secret")
    monkeypatch.setenv("AGENTOS_PROFILE_INTEGRITY_STATE", "/tmp/forbidden")
    monkeypatch.setenv("NODE_OPTIONS", "--require=/tmp/forbidden.js")

    codex_env = service.codex_jobs._codex_env()
    claude_env = service.codex_jobs._claude_env()

    for key in ["PARENT_DATABASE_URL", "THIRD_PARTY_API_TOKEN", "AGENTOS_PROFILE_INTEGRITY_STATE", "NODE_OPTIONS"]:
        assert key not in codex_env
        assert key not in claude_env
    assert "PATH" in codex_env

    reclaude_config = ExecutorConfig(
        data_root=tmp_path / "reclaude-platform",
        agentos_root=ENGINE_ROOT,
        allowed_project_roots=(tmp_path,),
        claude_bin=str(tmp_path / "reclaude"),
        reclaude_ca_path=tmp_path / "ca.pem",
    )
    reclaude_service = ExecutorService(reclaude_config)
    assert reclaude_service.codex_jobs._claude_env()["NODE_EXTRA_CA_CERTS"] == str(tmp_path / "ca.pem")


@pytest.mark.parametrize("decision", ["reject", "redirect", "stop", "later", ""])
def test_gate_decision_defaults_to_fail_closed(decision):
    assert gate_decision_approved(decision) is False


@pytest.mark.parametrize("decision", ["approve", "approved", "allow", "proceed", "yes"])
def test_gate_decision_accepts_explicit_approval_only(decision):
    assert gate_decision_approved(decision) is True


def test_codex_dispatch_rechecks_approved_plan_hash(tmp_path):
    service, project, _fake = _service(tmp_path)
    goal_id = _prepare_goal(service, project)
    plan_path = service.store.goal_dir(goal_id) / "plan.json"
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    plan["goal"] = "tampered after compile"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")

    with pytest.raises(ValueError, match="approved plan changed"):
        service.dispatch(goal_id, "codex")

    assert service.store.get(goal_id)["state"] == "PENDING_APPROVAL"


def test_codex_manager_independently_rechecks_plan_hash(tmp_path):
    service, project, _fake = _service(tmp_path)
    goal_id = _prepare_goal(service, project)
    goal_dir = service.store.goal_dir(goal_id)
    plan_path = goal_dir / "plan.json"
    meta = json.loads((goal_dir / "plan.v1.meta.json").read_text(encoding="utf-8"))
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    plan["goal"] = "tampered between service and runner"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")

    with pytest.raises(ValueError, match="changed before Codex dispatch"):
        service.codex_jobs.start(
            goal_id,
            plan_path=plan_path,
            expected_plan_sha256=meta["plan_sha256"],
            project_root=project,
        )

    assert service.codex_jobs.status(goal_id) is None


def test_codex_worker_uses_synchronous_plan_snapshot_after_start(tmp_path):
    service, project, _fake = _service(tmp_path)
    goal_id = _prepare_goal(service, project)
    goal_dir = service.store.goal_dir(goal_id)
    plan_path = goal_dir / "plan.json"
    meta = json.loads((goal_dir / "plan.v1.meta.json").read_text(encoding="utf-8"))

    service.codex_jobs.start(
        goal_id,
        plan_path=plan_path,
        expected_plan_sha256=meta["plan_sha256"],
        project_root=project,
    )
    plan_path.write_text(json.dumps({"nodes": []}), encoding="utf-8")
    goal = _wait_for_state(service, goal_id, {"COMPLETED", "FAILED", "CRASHED"})

    assert goal["state"] == "COMPLETED"
    run_root = Path(goal["runtime"]["run_root"])
    assert (run_root / "root_a.md").is_file()
    assert (run_root / "critic_review.md").is_file()


def test_codex_projector_is_strict_allowlist_and_drops_secrets():
    secret = "sk-proj-abcdefghijklmnopqrstuvwx"
    line = json.dumps(
        {
            "type": "item.completed",
            "error": {"message": secret},
            "item": {
                "id": "item-1",
                "type": "command_execution",
                "status": "completed",
                "command": f"curl -H token={secret}",
                "aggregated_output": secret,
            },
        }
    )

    projected = _project_codex_stream_line(line, "stdout", "node")

    assert projected["item_type"] == "command_execution"
    assert projected["item_status"] == "completed"
    assert secret not in json.dumps(projected)
    assert "command" not in projected and "error" not in projected
    stderr = _project_codex_stream_line(secret, "stderr", "node")
    assert stderr == {"ts": stderr["ts"], "stream": "stderr", "kind": "codex_stderr", "provider": "codex", "node_id": "node", "bytes": len(secret)}


def test_fake_codex_completes_multilayer_dag_and_durable_truth(tmp_path):
    service, project, _fake = _service(tmp_path)
    goal_id = _prepare_goal(service, project, json_root=True)

    service.dispatch(goal_id, "codex")
    goal = _wait_for_state(service, goal_id, {"COMPLETED", "FAILED", "CRASHED"})

    assert goal["state"] == "COMPLETED"
    runtime = goal["runtime"]
    assert runtime["state"] == "completed"
    assert runtime["effective_state"] == "COMPLETED"
    assert runtime["execution_channel"] == "codex"
    assert runtime["node_status"]["root_a"] == "done"
    assert runtime["node_status"]["critic_review"] == "done"
    assert runtime["node_status"]["status_writer"] == "done"
    assert runtime["next_action"]["kind"] == "done"
    run_root = Path(runtime["run_root"])
    assert json.loads((run_root / "root_a.json").read_text()) == {"value": "ok"}
    assert (run_root / "critic_review.md").stat().st_size > 0
    assert json.loads((run_root / "_status.json").read_text()) == {"critic_review": "done", "root_a": "done"}
    stream = (service.store.goal_dir(goal_id) / "stream.ndjson").read_text()
    assert "thread.started" in stream and "turn.completed" in stream
    assert "SECRET" not in stream


def test_app_server_codex_usage_and_effective_policy_are_persisted_in_durable(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / ".git").mkdir()
    fake = _fake_codex_app_server(tmp_path)
    service = ExecutorService(
        ExecutorConfig(
            data_root=tmp_path / "platform",
            agentos_root=ENGINE_ROOT,
            allowed_project_roots=(tmp_path,),
            codex_channel_enabled=True,
            codex_bin=str(fake),
            codex_adapter="app-server",
            codex_sandbox="workspace-write",
            codex_model="gpt-5.4",
            reaper_enabled=False,
        )
    )
    goal_id = _prepare_goal(service, project)

    service.dispatch(goal_id, "codex")
    goal = _wait_for_state(service, goal_id, {"COMPLETED", "FAILED", "CRASHED"})

    assert goal["state"] == "COMPLETED"
    runtime = goal["runtime"]
    assert runtime["token_usage"]["root_a"]["total_tokens"] == 22
    assert runtime["token_usage"]["critic_review"]["input_tokens"] == 13
    assert runtime["effective_policies"]["root_a"]["unsupported"] == []
    assert runtime["effective_policies"]["root_a"]["effective_policy"]["sandbox"] == "workspace-write"
    assert runtime["node_status"]["status_writer"] == "done"
    assert runtime["next_action"]["kind"] == "done"
    run_root = Path(runtime["run_root"])
    assert (run_root / "root_a.md").stat().st_size > 0
    assert (run_root / "critic_review.md").stat().st_size > 0


def test_fake_codex_runs_root_layer_concurrently(tmp_path):
    service, project, _fake = _service(tmp_path, mode="parallel")
    goal_id = _prepare_goal(service, project, parallel=True)

    service.dispatch(goal_id, "codex")
    goal = _wait_for_state(service, goal_id, {"COMPLETED", "FAILED", "CRASHED"})

    assert goal["state"] == "COMPLETED"
    lines = (tmp_path / "fake-codex.events").read_text().splitlines()
    root_events = [line.split()[0:2] for line in lines if line.split()[1] in {"root_a", "root_b"}]
    assert {tuple(event) for event in root_events[:2]} == {("start", "root_a"), ("start", "root_b")}


def test_fake_codex_gate_pause_answer_resume_preserves_done_nodes(tmp_path):
    service, project, _fake = _service(tmp_path)
    goal_id = _prepare_goal(service, project, gated=True)

    service.dispatch(goal_id, "codex")
    paused = _wait_for_state(service, goal_id, {"PAUSED_AT_GATE", "FAILED", "CRASHED"})

    assert paused["state"] == "PAUSED_AT_GATE"
    assert paused["runtime"]["node_status"]["root_a"] == "done"
    assert paused["runtime"]["provider_sessions"]["root_a"]["session_id"] == "thread-root_a"
    assert service.gates(goal_id)[0]["gate_id"] == "critic_review"
    service.answer_gate(goal_id, "critic_review", decision="approve", rationale="evidence is sufficient", answered_by="user")
    ready = service.store.get(goal_id)
    assert ready["state"] == "READY_TO_RESUME"
    assert ready["runtime"]["node_status"]["root_a"] == "done"
    assert ready["runtime"]["provider_sessions"]["root_a"]["session_id"] == "thread-root_a"
    service.dispatch(goal_id, "codex")
    completed = _wait_for_state(service, goal_id, {"COMPLETED", "FAILED", "CRASHED"})

    assert completed["state"] == "COMPLETED"
    starts = [line for line in (tmp_path / "fake-codex.events").read_text().splitlines() if line.startswith("start root_a ")]
    assert len(starts) == 1


def test_codex_resume_reruns_a_done_node_if_artifact_hash_changed(tmp_path):
    service, project, _fake = _service(tmp_path)
    goal_id = _prepare_goal(service, project, gated=True)
    service.dispatch(goal_id, "codex")
    paused = _wait_for_state(service, goal_id, {"PAUSED_AT_GATE", "FAILED", "CRASHED"})
    root_artifact = Path(paused["runtime"]["run_root"]) / "root_a.md"
    service.answer_gate(goal_id, "critic_review", decision="approve", rationale="continue after integrity check", answered_by="user")
    root_artifact.write_text("tampered after checkpoint", encoding="utf-8")

    service.dispatch(goal_id, "codex")
    completed = _wait_for_state(service, goal_id, {"COMPLETED", "FAILED", "CRASHED"})

    assert completed["state"] == "COMPLETED"
    starts = [line for line in (tmp_path / "fake-codex.events").read_text().splitlines() if line.startswith("start root_a ")]
    assert len(starts) == 2
    assert "tampered" not in root_artifact.read_text(encoding="utf-8")


def test_codex_resume_reruns_done_node_if_recorded_artifact_path_changed(tmp_path):
    service, project, _fake = _service(tmp_path)
    goal_id = _prepare_goal(service, project, gated=True)
    service.dispatch(goal_id, "codex")
    paused = _wait_for_state(service, goal_id, {"PAUSED_AT_GATE", "FAILED", "CRASHED"})
    service.answer_gate(goal_id, "critic_review", decision="approve", rationale="continue after path check", answered_by="user")
    durable_path = Path(paused["runtime"]["run_root"]) / "_durable.json"
    durable = json.loads(durable_path.read_text(encoding="utf-8"))
    durable["artifacts"]["root_a"]["path"] = str(durable_path.parent / "wrong.md")
    durable_path.write_text(json.dumps(durable), encoding="utf-8")

    service.dispatch(goal_id, "codex")
    completed = _wait_for_state(service, goal_id, {"COMPLETED", "FAILED", "CRASHED"})

    assert completed["state"] == "COMPLETED"
    starts = [line for line in (tmp_path / "fake-codex.events").read_text().splitlines() if line.startswith("start root_a ")]
    assert len(starts) == 2


def test_codex_resume_revalidates_json_schema_even_if_recorded_hash_matches(tmp_path):
    service, project, _fake = _service(tmp_path)
    goal_id = _prepare_goal(service, project, gated=True, json_root=True)
    service.dispatch(goal_id, "codex")
    paused = _wait_for_state(service, goal_id, {"PAUSED_AT_GATE", "FAILED", "CRASHED"})
    service.answer_gate(goal_id, "critic_review", decision="approve", rationale="continue after schema check", answered_by="user")
    run_root = Path(paused["runtime"]["run_root"])
    artifact = run_root / "root_a.json"
    artifact.write_text(json.dumps({"wrong": "shape"}), encoding="utf-8")
    durable_path = run_root / "_durable.json"
    durable = json.loads(durable_path.read_text(encoding="utf-8"))
    durable["artifacts"]["root_a"]["sha256"] = sha256_file(artifact)
    durable_path.write_text(json.dumps(durable), encoding="utf-8")

    service.dispatch(goal_id, "codex")
    completed = _wait_for_state(service, goal_id, {"COMPLETED", "FAILED", "CRASHED"})

    assert completed["state"] == "COMPLETED"
    assert json.loads(artifact.read_text(encoding="utf-8")) == {"value": "ok"}
    starts = [line for line in (tmp_path / "fake-codex.events").read_text().splitlines() if line.startswith("start root_a ")]
    assert len(starts) == 2


def test_fake_codex_empty_critic_cannot_complete(tmp_path):
    service, project, _fake = _service(tmp_path, mode="empty_critic")
    goal_id = _prepare_goal(service, project)

    service.dispatch(goal_id, "codex")
    goal = _wait_for_state(service, goal_id, {"COMPLETED", "FAILED", "CRASHED"})

    assert goal["state"] == "FAILED"
    assert goal["runtime"]["state"] == "failed"
    assert goal["runtime"]["node_status"]["critic_review"] == "failed"


def test_fake_codex_critic_fail_verdict_cannot_complete(tmp_path):
    service, project, _fake = _service(tmp_path, mode="fail_critic")
    goal_id = _prepare_goal(service, project)

    service.dispatch(goal_id, "codex")
    goal = _wait_for_state(service, goal_id, {"COMPLETED", "FAILED", "CRASHED"})

    assert goal["state"] == "FAILED"
    assert goal["runtime"]["node_status"]["critic_review"] == "failed"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("# PASS\n\nEvidence.\n", "PASS"),
        ("\n## FAIL\n\nGap.\n", "FAIL"),
        ("# Review\n\nPASS\n", None),
        ("pass\n", None),
        ("# PASS extra\n", None),
    ],
)
def test_critic_markdown_verdict_must_be_first_exact_line(tmp_path, body, expected):
    path = tmp_path / "critic.md"
    path.write_text(body, encoding="utf-8")

    assert _critic_verdict(path, "md") == expected


def test_fake_codex_fast_failure_never_sticks_at_running(tmp_path):
    service, project, _fake = _service(tmp_path, mode="fail")
    goal_id = _prepare_goal(service, project)

    service.dispatch(goal_id, "codex")
    goal = _wait_for_state(service, goal_id, {"FAILED", "CRASHED"})

    assert goal["state"] == "FAILED"
    assert goal["runtime"]["provider_sessions"]["root_a"] == {
        "provider": "codex",
        "session_id": "thread-root_a",
    }
    _wait_until(lambda: service.codex_jobs.status(goal_id) is None, timeout=2)


def test_plan_without_explicit_critic_is_rejected_before_approval(tmp_path):
    service, project, _fake = _service(tmp_path)
    created = service.store.create("调研 Codex 通道并独立复核", project)
    plan = created["plan_draft"]
    plan["critic"]["enabled"] = False

    with pytest.raises(ValueError, match="explicit Critic"):
        service.store.update_plan(created["goal_id"], plan, created["plan_sha256"])


def test_plan_without_explicit_critic_node_is_rejected_before_approval(tmp_path):
    service, project, _fake = _service(tmp_path)
    created = service.store.create("调研 Codex 通道并独立复核", project)
    plan = created["plan_draft"]
    plan["nodes"] = [node for node in plan["nodes"] if node.get("is_critic") is not True]

    with pytest.raises(ValueError, match="Critic node"):
        service.store.update_plan(created["goal_id"], plan, created["plan_sha256"])


def test_fake_codex_child_can_pause_resume_and_stop(tmp_path):
    service, project, _fake = _service(tmp_path, mode="slow")
    goal_id = _prepare_goal(service, project)
    service.dispatch(goal_id, "codex")
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status = service.codex_jobs.status(goal_id)
        if status and status["active_nodes"]:
            break
        time.sleep(0.02)

    assert service.control(goal_id, "pause", "inspect live node")["state"] == "PAUSED_BY_USER"
    assert service.codex_jobs.status(goal_id)["paused"] is True
    assert service.control(goal_id, "resume", "continue after inspection")["state"] == "RUNNING"
    assert service.codex_jobs.status(goal_id)["paused"] is False
    assert service.control(goal_id, "pause", "verify stop from a suspended process")["state"] == "PAUSED_BY_USER"
    assert service.control(goal_id, "stop", "cancel this run")["state"] == "STOP_REQUESTED"
    stopped = _wait_for_state(service, goal_id, {"STOPPED", "FAILED", "CRASHED"})

    assert stopped["state"] == "STOPPED"
    assert service.codex_jobs.status(goal_id) is None
