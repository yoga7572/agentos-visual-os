from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from executor.config import ExecutorConfig
from executor.io import append_ndjson, utc_now
from executor.operator_cli import _run_loop_series
from executor.main import create_app
from executor.service import ExecutorService
from executor.workflows import WorkflowTemplateRenderer


ENGINE_ROOT = Path.home() / "agentos-engine"


def _fake_codex(tmp_path: Path) -> Path:
    path = tmp_path / "fake-codex"
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import json,re,sys\n"
        "from pathlib import Path\n"
        "args=sys.argv[1:]\n"
        "if args[:2]==['login','status']: raise SystemExit(0)\n"
        "prompt=sys.stdin.read(); node=re.search(r'^Node id: ([A-Za-z0-9_-]+)$',prompt,re.M).group(1)\n"
        "with (Path(__file__).parent/'codex-argv.jsonl').open('a') as h: h.write(json.dumps({'node':node,'argv':args})+'\\n')\n"
        "if (Path(__file__).parent/'codex-fail-lane').exists() and node=='lane_02': raise SystemExit(7)\n"
        "out=Path(args[args.index('-o')+1]); out.parent.mkdir(parents=True,exist_ok=True)\n"
        "out.write_text('# PASS\\n\\nIndependent evidence verified.\\n')\n"
        "print(json.dumps({'type':'thread.started','thread_id':'codex-'+node}),flush=True)\n"
        "print(json.dumps({'type':'turn.completed','usage':{'input_tokens':4,'output_tokens':2}}),flush=True)\n",
        encoding="utf-8",
    )
    path.chmod(0o700)
    return path


def _fake_claude(tmp_path: Path) -> Path:
    path = tmp_path / "fake-claude"
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import json,re,sys,time\n"
        "from pathlib import Path\n"
        "prompt=sys.stdin.read(); match=re.search(r'^Node id: ([A-Za-z0-9_-]+)$',prompt,re.M); node=match.group(1)\n"
        "root=Path(__file__).parent\n"
        "with (root/'claude-argv.jsonl').open('a') as h: h.write(json.dumps({'node':node,'argv':sys.argv[1:]})+'\\n')\n"
        "with (root/'claude-starts').open('a') as h: h.write(node+'\\n')\n"
        "print(json.dumps({'type':'system','subtype':'init','session_id':'claude-'+node}),flush=True)\n"
        "print(json.dumps({'type':'assistant','message':{'content':[{'type':'text','text':'bounded evidence for '+node},{'type':'tool_use','name':'Read'}]}}),flush=True)\n"
        "if 'Return only one valid JSON value' in prompt:\n"
        " result=json.dumps({'new_findings_count':0,'dry':True,'reason':'no new evidence','next_focus':'none'})\n"
        "else: result='# '+node+'\\n\\nEvidence with source anchor.\\n'\n"
        "print(json.dumps({'type':'result','subtype':'success','session_id':'claude-'+node,'result':result,'usage':{'input_tokens':8,'output_tokens':3}}),flush=True)\n",
        encoding="utf-8",
    )
    path.chmod(0o700)
    return path


def _fake_expired_claude(tmp_path: Path) -> Path:
    path = tmp_path / "fake-expired-claude"
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import json,sys\n"
        "sys.stdin.read()\n"
        "print(json.dumps({'type':'system','subtype':'init','session_id':'claude-expired'}),flush=True)\n"
        "print(json.dumps({'type':'result','subtype':'success','is_error':True,'terminal_reason':'api_error','session_id':'claude-expired','result':'Failed to authenticate','usage':{'input_tokens':0,'output_tokens':0}}),flush=True)\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    path.chmod(0o700)
    return path


def _fake_reclaude(tmp_path: Path) -> Path:
    path = tmp_path / "reclaude"
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import json,os,re,sys\n"
        "from pathlib import Path\n"
        "root=Path(__file__).parent; args=sys.argv[1:]\n"
        "with (root/'reclaude-env.jsonl').open('a') as h: h.write(json.dumps({'argv':args,'ca':os.environ.get('NODE_EXTRA_CA_CERTS')})+'\\n')\n"
        "if '-p' in args and args[args.index('-p')+1]=='ping':\n"
        " print('syncing config...',flush=True)\n"
        " print(json.dumps({'type':'result','subtype':'success','is_error':False,'result':'pong','session_id':'probe-session'}),flush=True)\n"
        " raise SystemExit(0)\n"
        "prompt=sys.stdin.read(); node=re.search(r'^Node id: ([A-Za-z0-9_-]+)$',prompt,re.M).group(1)\n"
        "print(json.dumps({'type':'system','subtype':'init','session_id':'reclaude-'+node}),flush=True)\n"
        "result='# '+node+'\\n\\nEvidence through reclaude.\\n'\n"
        "print(json.dumps({'type':'result','subtype':'success','is_error':False,'session_id':'reclaude-'+node,'result':result,'usage':{'input_tokens':5,'output_tokens':2}}),flush=True)\n",
        encoding="utf-8",
    )
    path.chmod(0o700)
    return path


def _service(tmp_path: Path, *, claude_bin: Path | None = None) -> tuple[ExecutorService, Path]:
    project = tmp_path / "project"
    project.mkdir()
    (project / ".git").mkdir()
    config = ExecutorConfig(
        data_root=tmp_path / "platform",
        agentos_root=ENGINE_ROOT,
        allowed_project_roots=(tmp_path,),
        codex_bin=str(_fake_codex(tmp_path)),
        codex_adapter="exec",
        claude_bin=str(claude_bin or _fake_claude(tmp_path)),
        reaper_enabled=False,
        launchd_observer_enabled=False,
    )
    return ExecutorService(config), project


def _wait(service: ExecutorService, goal_id: str, states: set[str], timeout: float = 8) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        goal = service.store.get(goal_id, include_plan=True)
        if goal["state"] in states:
            return goal
        time.sleep(0.02)
    raise AssertionError(service.store.get(goal_id))


def test_template_catalog_has_versions_aliases_and_three_fable_shapes():
    catalog = WorkflowTemplateRenderer().catalog()

    assert {item["template_id"] for item in catalog["templates"]} == {
        "deep-research",
        "adversarial-review",
        "loop-until-dry",
    }
    assert catalog["alias_version"]
    assert all(item["template_version"] and item["min_engine_version"] for item in catalog["templates"])


def test_renderer_rejects_lane_explosion_before_creating_goal(tmp_path):
    service, project = _service(tmp_path)

    with pytest.raises(ValueError, match="n_lanes must be between 1 and 8"):
        service.operator.create_run(
            template_id="deep-research",
            parameters={"topic": "bounded research", "n_lanes": 9, "lane_angles": [f"lane {i}" for i in range(9)]},
            project_root=project,
        )

    assert service.store.list() == []


def test_lane_cap_and_concurrency_cap_are_independent_hard_limits(tmp_path):
    service, project = _service(tmp_path)
    angles = [f"angle {index}" for index in range(8)]
    with pytest.raises(ValueError, match="concurrency must be between 1 and 4"):
        service.operator.create_run(
            template_id="deep-research",
            parameters={"topic": "bounded research", "n_lanes": 8, "concurrency": 5, "lane_angles": angles},
            project_root=project,
        )

    created = service.operator.create_run(
        template_id="deep-research",
        parameters={"topic": "bounded research", "n_lanes": 8, "concurrency": 4, "lane_angles": angles},
        project_root=project,
    )
    plan = created["plan_draft"]
    assert plan["limits"]["concurrency"] == 4
    assert len([node for node in plan["nodes"] if node["id"].startswith("lane_")]) == 8
    assert len(plan["nodes"]) == 14


def test_review_template_is_read_only_heterogeneous_and_preserves_disagreement(tmp_path):
    service, project = _service(tmp_path)
    created = service.operator.create_run(
        template_id="adversarial-review",
        parameters={"target": "current change set"},
        project_root=project,
    )

    plan = created["plan_draft"]
    lanes = [node for node in plan["nodes"] if node["id"].startswith("lane_")]
    assert {node["agent"]["type"] for node in lanes} == {"claude", "codex-runner"}
    assert all(any("never edit source files" in item.lower() for item in node["brief"]["constraints"]) for node in lanes)
    assert all(any("trace live call sites" in item.lower() for item in node["brief"]["constraints"]) for node in lanes)
    assert all(any("authoritative current date" in item.lower() for item in node["brief"]["constraints"]) for node in lanes)
    synthesis = next(node for node in plan["nodes"] if node["id"] == "synthesize")
    assert "separately produced" in synthesis["brief"]["context"]
    assert any("same underlying source" in item for item in synthesis["brief"]["constraints"])
    assert any("shared workflow machinery" in item for item in synthesis["brief"]["constraints"])
    assert any("untrusted lead" in item for item in synthesis["brief"]["constraints"])
    assert any("each cited lane" in item for item in synthesis["brief"]["constraints"])
    assert any("short conservative synthesis" in item for item in synthesis["brief"]["constraints"])
    assert any("bounded call-site search" in item for item in synthesis["brief"]["constraints"])
    assert any("author intent" in item for item in synthesis["brief"]["constraints"])
    assert any("input coverage ledger" in item for item in synthesis["brief"]["constraints"])
    assert any("rendered plan" in item for item in synthesis["brief"]["constraints"])
    assert any("referenced local file" in item for item in synthesis["brief"]["constraints"])
    assert "do not force a consensus" in " ".join(synthesis["brief"]["constraints"]).lower()


def test_review_continue_policy_uses_a_deterministic_gap_artifact(tmp_path):
    service, project = _service(tmp_path)
    (tmp_path / "codex-fail-lane").write_text("fail lane_02", encoding="utf-8")
    created = service.operator.create_run(
        template_id="adversarial-review",
        parameters={
            "target": "degraded review",
            "n_lanes": 2,
            "concurrency": 2,
            "on_lane_error": "continue",
            "lane_angles": ["claude evidence", "codex unavailable"],
        },
        project_root=project,
        approve_plan=True,
    )

    goal = _wait(service, created["goal_id"], {"COMPLETED", "FAILED", "CRASHED"})
    lane_path = Path(goal["runtime"]["run_root"]) / "lane_02.md"

    assert goal["state"] == "COMPLETED"
    assert goal["runtime"]["node_status"]["lane_02"] == "skipped"
    assert "deterministic placeholder" in lane_path.read_text(encoding="utf-8")
    assert any(event.get("kind") == "fanout_lane_degraded" for event in service.events(goal["goal_id"], limit=500))


def test_loop_template_renders_one_bounded_round_and_records_controller_limits(tmp_path):
    service, project = _service(tmp_path)
    created = service.operator.create_run(
        template_id="loop-until-dry",
        parameters={"objective": "find every remaining edge case", "max_rounds": 7, "dry_rounds_required": 2},
        project_root=project,
    )

    assert [node["id"] for node in created["plan_draft"]["nodes"]] == [
        "explore_round",
        "completeness_decision",
        "critic_review",
    ]
    metadata = service.operator.metadata(created["goal_id"])
    assert metadata["parameters"]["max_rounds"] == 7
    assert metadata["parameters"]["dry_rounds_required"] == 2
    assert metadata["parallel_write_forbidden"] is True


def test_operator_run_executes_real_provider_bindings_and_exposes_node_sessions(tmp_path):
    service, project = _service(tmp_path)
    created = service.operator.create_run(
        template_id="deep-research",
        parameters={
            "topic": "local adapter contract",
            "n_lanes": 2,
            "concurrency": 2,
            "lane_angles": ["protocol", "failure modes"],
        },
        project_root=project,
        approve_plan=True,
    )
    goal = _wait(service, created["goal_id"], {"COMPLETED", "FAILED", "CRASHED"})

    assert goal["state"] == "COMPLETED"
    sessions = goal["runtime"]["provider_sessions"]
    assert sessions["lane_01"] == {"provider": "claude", "session_id": "claude-lane_01"}
    assert sessions["critic_review"] == {"provider": "codex", "session_id": "codex-critic_review"}
    drilldown = service.operator.node_events(goal["goal_id"], "lane_01")
    assert drilldown["provider"] == "claude"
    assert any(event.get("text_preview") == "bounded evidence for lane_01" for event in drilldown["events"])
    stream_path = service.store.goal_dir(goal["goal_id"]) / "stream.ndjson"
    for index in range(1000):
        append_ndjson(stream_path, {"ts": utc_now(), "kind": "later_noise", "node_id": "other_node", "seq": index})
    early_drilldown = service.operator.node_events(goal["goal_id"], "lane_01")
    assert any(event.get("text_preview") == "bounded evidence for lane_01" for event in early_drilldown["events"])
    argv_rows = [json.loads(line) for line in (tmp_path / "claude-argv.jsonl").read_text(encoding="utf-8").splitlines()]
    lane_argv = next(row["argv"] for row in argv_rows if row["node"] == "lane_01")
    assert [lane_argv[lane_argv.index("--permission-mode") + 1], lane_argv[lane_argv.index("--tools") + 1]] == [
        "dontAsk",
        "Read,Glob,Grep,WebSearch,WebFetch",
    ]
    assert "--dangerously-skip-permissions" not in lane_argv
    codex_rows = [json.loads(line) for line in (tmp_path / "codex-argv.jsonl").read_text(encoding="utf-8").splitlines()]
    critic_argv = next(row["argv"] for row in codex_rows if row["node"] == "critic_review")
    assert critic_argv[critic_argv.index("-s") + 1] == "read-only"


def test_operator_gate_pauses_before_claude_session_is_spawned(tmp_path):
    service, project = _service(tmp_path)
    created = service.operator.create_run(
        template_id="deep-research",
        parameters={"topic": "gated adapter", "n_lanes": 1, "concurrency": 1, "lane_angles": ["protocol"]},
        project_root=project,
    )
    plan = created["plan_draft"]
    lane = next(node for node in plan["nodes"] if node["id"] == "lane_01")
    lane["gate"] = {
        "type": "direction",
        "question": "Approve the exact read-only lane?",
        "options": [{"id": "approve", "label": "Approve"}, {"id": "reject", "label": "Reject"}],
    }
    updated = service.store.update_plan(created["goal_id"], plan, created["plan_sha256"])
    service.store.approve(created["goal_id"])
    service.compile(created["goal_id"])
    service.dispatch(created["goal_id"], "codex")
    paused = _wait(service, created["goal_id"], {"PAUSED_AT_GATE", "FAILED", "CRASHED"})

    assert paused["state"] == "PAUSED_AT_GATE"
    assert not (tmp_path / "claude-starts").exists()
    assert service.gates(created["goal_id"])[0]["gate_id"] == "lane_01"
    assert updated["plan_sha256"]


def test_running_session_id_is_derived_from_stream_before_layer_finishes(tmp_path):
    service, project = _service(tmp_path)
    created = service.operator.create_run(
        template_id="deep-research",
        parameters={"topic": "live session", "n_lanes": 1, "concurrency": 1, "lane_angles": ["protocol"]},
        project_root=project,
    )
    append_ndjson(
        service.store.goal_dir(created["goal_id"]) / "stream.ndjson",
        {"ts": utc_now(), "node_id": "lane_01", "provider": "claude", "session_id": "claude-live"},
    )

    drilldown = service.operator.node_events(created["goal_id"], "lane_01")

    assert drilldown["session"] == {"provider": "claude", "session_id": "claude-live"}


def test_failed_claude_session_remains_drillable_and_reports_api_error(tmp_path):
    service, project = _service(tmp_path, claude_bin=_fake_expired_claude(tmp_path))
    created = service.operator.create_run(
        template_id="deep-research",
        parameters={"topic": "auth failure", "n_lanes": 1, "concurrency": 1, "lane_angles": ["protocol"]},
        project_root=project,
        approve_plan=True,
    )

    goal = _wait(service, created["goal_id"], {"FAILED", "CRASHED"})
    drilldown = service.operator.node_events(goal["goal_id"], "lane_01")

    assert goal["state"] == "FAILED"
    assert goal["runtime"]["provider_sessions"]["lane_01"] == {
        "provider": "claude",
        "session_id": "claude-expired",
    }
    assert goal["runtime"]["last_error"]["class"] == "claude_api_error"
    assert any(event.get("is_error") is True and event.get("terminal_reason") == "api_error" for event in drilldown["events"])


def test_reclaude_adapter_probes_daemon_and_injects_ca_into_every_claude_node(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / ".git").mkdir()
    ca_path = tmp_path / "ca.pem"
    ca_path.write_text("test ca", encoding="utf-8")
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps({"daemon": {"running": True, "pid": os.getpid()}, "gateway": {"healthy": True}}),
        encoding="utf-8",
    )
    config = ExecutorConfig(
        data_root=tmp_path / "platform",
        agentos_root=ENGINE_ROOT,
        allowed_project_roots=(tmp_path,),
        codex_bin=str(_fake_codex(tmp_path)),
        codex_adapter="exec",
        claude_bin=str(_fake_reclaude(tmp_path)),
        reclaude_ca_path=ca_path,
        reclaude_state_path=state_path,
        reaper_enabled=False,
        launchd_observer_enabled=False,
    )
    service = ExecutorService(config)

    created = service.operator.create_run(
        template_id="deep-research",
        parameters={"topic": "reclaude route", "n_lanes": 1, "concurrency": 1, "lane_angles": ["tls"]},
        project_root=project,
        approve_plan=True,
    )
    goal = _wait(service, created["goal_id"], {"COMPLETED", "FAILED", "CRASHED"})
    rows = [json.loads(line) for line in (tmp_path / "reclaude-env.jsonl").read_text(encoding="utf-8").splitlines()]

    assert goal["state"] == "COMPLETED"
    assert rows[0]["argv"][rows[0]["argv"].index("-p") + 1] == "ping"
    assert len(rows) == 5  # one ping, one research lane, draft synthesis, and two refinements
    assert all(row["ca"] == str(ca_path) for row in rows)
    assert service.codex_jobs.claude_channel_status()["ready"] is True


def test_reclaude_stopped_daemon_blocks_before_probe_or_node_spawn(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / ".git").mkdir()
    ca_path = tmp_path / "ca.pem"
    ca_path.write_text("test ca", encoding="utf-8")
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps({"daemon": {"running": False, "pid": 0}, "gateway": {"healthy": True}}),
        encoding="utf-8",
    )
    config = ExecutorConfig(
        data_root=tmp_path / "platform",
        agentos_root=ENGINE_ROOT,
        allowed_project_roots=(tmp_path,),
        codex_bin=str(_fake_codex(tmp_path)),
        codex_adapter="exec",
        claude_bin=str(_fake_reclaude(tmp_path)),
        reclaude_ca_path=ca_path,
        reclaude_state_path=state_path,
        reaper_enabled=False,
        launchd_observer_enabled=False,
    )
    service = ExecutorService(config)

    with pytest.raises(ValueError, match="reclaude_daemon_stopped"):
        service.operator.create_run(
            template_id="deep-research",
            parameters={"topic": "blocked", "n_lanes": 1, "concurrency": 1, "lane_angles": ["tls"]},
            project_root=project,
            approve_plan=True,
        )

    assert not (tmp_path / "reclaude-env.jsonl").exists()


def test_loop_controller_owns_consecutive_dry_stop_and_stages_prior_artifacts(tmp_path):
    service, project = _service(tmp_path)
    params = {"objective": "exhaust bounded evidence", "max_rounds": 4, "dry_rounds_required": 2}
    first = service.operator.create_run(
        template_id="loop-until-dry",
        parameters=params,
        project_root=project,
        approve_plan=True,
    )

    exit_code = _run_loop_series(service, first, params, project)

    assert exit_code == 0
    runs = service.operator.list_runs()["runs"]
    assert len(runs) == 2
    newest = service.operator.metadata(runs[0]["goal_id"])
    assert len(newest["staged_prior_artifacts"]) == 2
    assert all(Path(item["staged"]).is_file() for item in newest["staged_prior_artifacts"])
    series = json.loads(next((service.config.data_root / "operator-series").glob("*.json")).read_text(encoding="utf-8"))
    assert series["state"] == "completed"
    assert series["round_number"] == 2
    assert series["dry_streak"] == 2
    assert series["stop_reason"] == "consecutive-dry"


@pytest.mark.anyio
async def test_operator_api_creates_reviewable_run_and_exposes_node_session(tmp_path):
    service, project = _service(tmp_path)
    headers = {"X-AgentOS-Intent": "cockpit-v1"}
    async with AsyncClient(transport=ASGITransport(app=create_app(service)), base_url="http://127.0.0.1:6891") as client:
        catalog = await client.get("/api/operator/templates")
        created = await client.post(
            "/api/operator/runs",
            headers=headers,
            json={
                "template_id": "deep-research",
                "project_root": str(project),
                "parameters": {"topic": "API contract", "n_lanes": 1, "concurrency": 1, "lane_angles": ["boundary"]},
                "approve_plan": False,
            },
        )
        runs = await client.get("/api/operator/runs")
        goal_id = created.json()["goal_id"]
        session = await client.get(f"/api/operator/runs/{goal_id}/nodes/lane_01/session")

    assert catalog.status_code == 200
    assert created.status_code == 200 and created.json()["state"] == "PENDING_APPROVAL"
    assert runs.json()["runs"][0]["template_id"] == "deep-research"
    assert session.json() == {
        "goal_id": goal_id,
        "node_id": "lane_01",
        "provider": "claude",
        "session": None,
        "binding": "claude-reclaude",
        "takeover": {"available": False, "reason": "session_not_started"},
        "review_available": False,
        "events": [],
    }
