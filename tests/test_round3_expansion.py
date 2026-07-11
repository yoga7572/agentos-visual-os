from __future__ import annotations

import json
import hashlib
import os
import plistlib
import subprocess
import time
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from executor.config import ExecutorConfig
from executor.document_archive import run_document_archive_move
from executor.knowledge import KnowledgeService
from executor.main import create_app
from executor.notifications import NotificationDispatcher
from executor.prompting import PromptCoach
from executor.remote import execution_capacity, normalize_origin, remote_access_status, trusted_write_networks
from executor.service import ExecutorService


ENGINE_ROOT = Path.home() / "agentos-engine"
REPO_ROOT = Path(__file__).resolve().parents[1]


def _config(tmp_path: Path, **overrides) -> ExecutorConfig:
    values = {
        "data_root": tmp_path / "platform",
        "agentos_root": ENGINE_ROOT,
        "allowed_project_roots": (tmp_path,),
        "memory_root": tmp_path / "memory",
        "wiki_vault_root": tmp_path / "wiki-vault",
        "launchd_observer_enabled": False,
        "reaper_enabled": False,
    }
    values.update(overrides)
    return ExecutorConfig(**values)


def _completed(service: ExecutorService, project: Path) -> str:
    created = service.store.create("调研现有知识并形成可验证复盘", project)
    service.store.set_state(created["goal_id"], "COMPLETED", actor="system", action="fixture.completed", force=True)
    return created["goal_id"]


def test_public_origin_requires_https_and_contains_no_path_or_credentials():
    assert normalize_origin("https://mac.tail.example/") == "https://mac.tail.example"
    assert normalize_origin("http://127.0.0.1:6890") == "http://127.0.0.1:6890"
    for value in ("http://mac.tail.example", "https://u:p@mac.tail.example", "https://mac.tail.example/path", "https://*.tail.example", "*"):
        with pytest.raises(ValueError):
            normalize_origin(value)
    with pytest.raises(ValueError, match="outside loopback/Tailscale"):
        trusted_write_networks(_config(Path("/tmp"), trusted_write_networks=("0.0.0.0/0",)))


def test_remote_status_requires_real_tailscale_connection_and_serve_routes(tmp_path, monkeypatch):
    config = _config(
        tmp_path,
        public_url="https://mac.tail.example",
        public_origins=("https://mac.tail.example",),
    )
    monkeypatch.setenv("PATH", str(tmp_path / "missing-bin"))
    unavailable = remote_access_status(config)
    assert unavailable["state"] == "unavailable"
    assert unavailable["connected"] is False

    disconnected_bin = tmp_path / "disconnected-bin"
    disconnected_bin.mkdir()
    disconnected = disconnected_bin / "tailscale"
    disconnected.write_text(
        "#!/usr/bin/python3\n"
        "import json,sys\n"
        "if sys.argv[1:]==['status','--json']: print(json.dumps({'BackendState':'Running'}))\n"
        "else: print(json.dumps({'Web':{}}))\n",
        encoding="utf-8",
    )
    disconnected.chmod(0o700)
    monkeypatch.setenv("PATH", str(disconnected_bin))
    not_applied = remote_access_status(config)
    assert not_applied["state"] == "configured-disconnected"
    assert not_applied["reason"] == "tailscale_serve_not_applied"

    connected_bin = tmp_path / "connected-bin"
    connected_bin.mkdir()
    connected = connected_bin / "tailscale"
    connected.write_text(
        "#!/usr/bin/python3\n"
        "import json,sys\n"
        "if sys.argv[1:]==['status','--json']: print(json.dumps({'BackendState':'Running'}))\n"
        "else: print(json.dumps({'Web':{'mac.tail.example:443':{'Handlers':{'/':{'Proxy':'http://127.0.0.1:6890'},'/executor':{'Proxy':'http://127.0.0.1:6891'}}}}}))\n",
        encoding="utf-8",
    )
    connected.chmod(0o700)
    monkeypatch.setenv("PATH", str(connected_bin))
    online = remote_access_status(config)
    assert online["state"] == "connected"
    assert online["connected"] is True
    assert online["serve_applied"] is True


@pytest.mark.anyio
async def test_tailnet_write_requires_explicit_network_origin_intent_and_json(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    config = _config(
        tmp_path,
        public_url="https://mac.tail.example",
        public_origins=("https://mac.tail.example",),
        trusted_write_networks=("127.0.0.0/8", "::1/128", "100.64.0.0/10"),
    )
    service = ExecutorService(config)
    body = {"goal": "部署本地服务前先检查回滚方案并等待人工批准", "project_root": str(project)}
    headers = {"Origin": "https://mac.tail.example", "X-AgentOS-Intent": "cockpit-v1"}
    async with AsyncClient(transport=ASGITransport(app=create_app(service), client=("100.100.1.2", 443)), base_url="https://mac.tail.example") as client:
        accepted = await client.post("/api/goals", json=body, headers=headers)
        bad_origin = await client.post("/api/goals", json=body, headers={**headers, "Origin": "https://attacker.example"})
    async with AsyncClient(transport=ASGITransport(app=create_app(service), client=("192.168.1.2", 443)), base_url="https://mac.tail.example") as client:
        bad_network = await client.post("/api/goals", json=body, headers=headers)

    assert accepted.status_code == 200
    assert bad_origin.status_code == 403
    assert bad_network.status_code == 403
    assert len(service.store.list()) == 1

    goal = accepted.json()
    gate_node = next(node for node in goal["plan_draft"]["nodes"] if node.get("gate"))
    service.store.approve(goal["goal_id"])
    gates_root = service.store.goal_dir(goal["goal_id"]) / "runs" / goal["runTag"] / "_gates"
    gates_root.mkdir(parents=True)
    (gates_root / f"{gate_node['id']}.question.json").write_text(
        json.dumps(
            {
                "gate_id": gate_node["id"],
                "gate_type": gate_node["gate"]["type"],
                "question": "Proceed from phone?",
                "options": gate_node["gate"]["options"],
            }
        ),
        encoding="utf-8",
    )
    service.store.set_state(goal["goal_id"], "PAUSED_AT_GATE", actor="system", action="fixture.phone_gate", force=True)
    async with AsyncClient(transport=ASGITransport(app=create_app(service), client=("100.100.1.2", 443)), base_url="https://mac.tail.example") as client:
        rejected = await client.post(
            f"/api/goals/{goal['goal_id']}/gates/{gate_node['id']}/answer",
            json={"decision": "reject", "rationale": "手机端复核后拒绝", "answered_by": "user"},
            headers=headers,
        )
    assert rejected.status_code == 200
    assert rejected.json()["state"] == "REJECTED"


def test_qmd_search_is_argv_only_bounded_and_confined_to_wiki_vault(tmp_path):
    vault = tmp_path / "wiki-vault"
    inside = vault / "wiki" / "concept.md"
    outside = tmp_path / "outside.md"
    inside.parent.mkdir(parents=True)
    inside.write_text("concept", encoding="utf-8")
    outside.write_text("secret", encoding="utf-8")
    fake_qmd = tmp_path / "qmd"
    fake_qmd.write_text(
        "#!/usr/bin/env python3\n"
        "import json,sys\n"
        f"print(json.dumps([{{'score': .9, 'file': {str(inside)!r}, 'line': 4, 'title': 'Inside', 'snippet': 'safe'}}, "
        f"{{'score': 1, 'file': {str(outside)!r}, 'line': 1, 'title': 'Outside', 'snippet': 'must drop'}}]))\n",
        encoding="utf-8",
    )
    fake_qmd.chmod(0o700)
    config = _config(tmp_path, qmd_bin=str(fake_qmd), wiki_vault_root=vault)

    result = KnowledgeService(config).search_wiki("agentOS; touch injected", limit=50)

    assert result["mode"] == "qmd-vector"
    assert result["results"] == [{"path": "wiki/concept.md", "title": "Inside", "snippet": "safe", "line": 4, "score": 0.9}]
    assert not (tmp_path / "injected").exists()


def test_qmd_vector_failure_is_explicitly_downgraded_to_bm25(tmp_path):
    vault = tmp_path / "wiki-vault"
    page = vault / "wiki" / "fallback.md"
    page.parent.mkdir(parents=True)
    page.write_text("fallback", encoding="utf-8")
    fake_qmd = tmp_path / "qmd"
    fake_qmd.write_text(
        "#!/usr/bin/env python3\n"
        "import json,sys\n"
        "if sys.argv[1] == 'vsearch': print('not-json')\n"
        f"else: print(json.dumps([{{'score': .7, 'file': {str(page)!r}, 'line': 1, 'title': 'Fallback', 'snippet': 'bm25'}}]))\n",
        encoding="utf-8",
    )
    fake_qmd.chmod(0o700)

    result = KnowledgeService(_config(tmp_path, qmd_bin=str(fake_qmd), wiki_vault_root=vault)).search_wiki("fallback query")

    assert result["mode"] == "qmd-bm25-fallback"
    assert result["results"][0]["title"] == "Fallback"


def test_seal_can_stage_wiki_proposal_without_touching_formal_wiki(tmp_path):
    vault = tmp_path / "wiki-vault"
    formal = vault / "wiki" / "concept.md"
    formal.parent.mkdir(parents=True)
    formal.write_text("# Human reviewed truth\n", encoding="utf-8")
    before = formal.read_bytes()
    project = tmp_path / "project"
    project.mkdir()
    service = ExecutorService(_config(tmp_path, wiki_vault_root=vault))
    goal_id = _completed(service, project)

    filed = service.seal(
        goal_id,
        {"retro_summary": "这条结论先进入 raw-staging，经过人工 review 后才能成为正式 wiki。"},
        stage_wiki_proposal=True,
    )

    proposal = vault / "raw-staging" / "agentos" / f"agentos-{goal_id}.md"
    assert filed["state"] == "FILED"
    assert proposal.is_file()
    assert "status: proposed" in proposal.read_text(encoding="utf-8")
    assert formal.read_bytes() == before
    assert str(proposal) in filed["seal"]["wiki_page_paths"]


def test_wiki_staging_rejects_formal_wiki_override_and_health_reports_unsafe(tmp_path):
    vault = tmp_path / "wiki-vault"
    formal = vault / "wiki"
    formal.mkdir(parents=True)
    existing = formal / "truth.md"
    existing.write_text("# Reviewed truth\n", encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    service = ExecutorService(_config(tmp_path, wiki_vault_root=vault, wiki_staging_root=formal))
    goal_id = _completed(service, project)

    status = service.wiki_staging.status()
    assert status["enabled"] is False
    assert status["boundary"] == "unsafe"
    assert status["formal_wiki_write"] is True
    with pytest.raises(ValueError, match="raw-staging subtree"):
        service.seal(
            goal_id,
            {"retro_summary": "恶意覆盖不能把 proposal 写进正式 wiki。"},
            write_memory_card=False,
            stage_wiki_proposal=True,
        )

    assert [path.name for path in formal.iterdir()] == ["truth.md"]
    assert service.store.get(goal_id)["state"] == "COMPLETED"


def test_wiki_staging_rejects_symlink_escape_before_filing(tmp_path):
    vault = tmp_path / "wiki-vault"
    outside = tmp_path / "outside"
    vault.mkdir()
    outside.mkdir()
    (vault / "raw-staging").symlink_to(outside, target_is_directory=True)
    project = tmp_path / "project"
    project.mkdir()
    service = ExecutorService(_config(tmp_path, wiki_vault_root=vault))
    goal_id = _completed(service, project)

    with pytest.raises(ValueError, match="raw-staging root cannot be a symlink"):
        service.seal(
            goal_id,
            {"retro_summary": "这条提议不能穿过 raw-staging 的恶意父级 symlink。"},
            write_memory_card=False,
            stage_wiki_proposal=True,
        )

    assert service.store.get(goal_id)["state"] == "COMPLETED"
    assert list(outside.iterdir()) == []


def test_document_audit_layers_files_without_following_symlinks(tmp_path):
    project = tmp_path / "project"
    (project / "scratchpad" / "audit-demo").mkdir(parents=True)
    (project / ".reverse").mkdir()
    (project / "docs").mkdir()
    (project / "_archive").mkdir()
    (project / "node_modules" / "package").mkdir(parents=True)
    (project / "README.md").write_text("# SSOT\n", encoding="utf-8")
    (project / "docs" / "guide.md").write_text("# Formal\n", encoding="utf-8")
    process = project / "scratchpad" / "audit-demo" / "finding.md"
    process.write_text("# Process\nline\n", encoding="utf-8")
    stale = project / ".reverse" / "old.md"
    stale.write_text("# Old\n", encoding="utf-8")
    old = 1_600_000_000
    os.utime(stale, (old, old))
    (project / "_archive" / "done.md").write_text("# Archived\n", encoding="utf-8")
    (project / "node_modules" / "package" / "README.md").write_text("# Vendor\n", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("outside", encoding="utf-8")
    (project / "scratchpad" / "linked.md").symlink_to(outside)
    service = ExecutorService(_config(tmp_path))

    result = service.documents.audit(project)

    assert result["counts"] == {"ssot": 1, "formal": 1, "process": 1, "stale": 1, "archived": 1}
    paths = {row["path"] for row in result["archive_candidates"]}
    assert paths == {"scratchpad/audit-demo/finding.md", ".reverse/old.md"}
    assert "linked.md" not in json.dumps(result)


def test_document_audit_uses_frontmatter_body_and_incoming_references(tmp_path):
    project = tmp_path / "project"
    docs = project / "docs"
    scratchpad = project / "scratchpad"
    docs.mkdir(parents=True)
    scratchpad.mkdir()
    (docs / "old.md").write_text("---\nstatus: superseded\nsuperseded_by: current.md\n---\n# Old\n", encoding="utf-8")
    (docs / "current.md").write_text("---\nssot: true\ntags: [canonical]\n---\n# Current\nSee [[old]].\n", encoding="utf-8")
    (docs / "body-old.md").write_text("# Earlier design\n\nSuperseded by: current.md\n", encoding="utf-8")
    (scratchpad / "active.md").write_text("# Active notes\n", encoding="utf-8")
    (scratchpad / "done.md").write_text("---\nstatus: completed\n---\n# Finished notes\n", encoding="utf-8")
    service = ExecutorService(_config(tmp_path))

    result = service.documents.audit(project)

    assert result["counts"] == {"ssot": 1, "formal": 0, "process": 1, "stale": 3, "archived": 0}
    candidates = {row["path"]: row for row in result["archive_candidates"]}
    assert candidates["docs/old.md"]["incoming_references"] == 1
    assert candidates["docs/old.md"]["recommended"] is False
    assert candidates["scratchpad/active.md"]["recommended"] is False
    assert candidates["scratchpad/done.md"]["signals"]["completed"] is True
    assert candidates["scratchpad/done.md"]["recommended"] is True
    assert result["content_signals"] == {
        "superseded": 2,
        "explicit_ssot": 1,
        "completed": 1,
        "referenced_documents": 1,
    }


def test_project_qmd_index_is_explicit_isolated_argv_only_and_vector_backed(tmp_path, monkeypatch):
    project = tmp_path / "project; touch owned"
    docs = project / "docs"
    docs.mkdir(parents=True)
    inside = docs / "billing.md"
    outside = tmp_path / "outside.md"
    inside.write_text(
        "# Billing\nCredit ledger is the source of truth.\n"
        "DATABASE_URL=postgresql://prod_user:fake-prod-pass@db.example.test/app\n"
        "api_token: ghp_" + "a" * 36 + "\n"
        "-----BEGIN PRIVATE KEY-----\n" + "A" * 64 + "\n-----END PRIVATE KEY-----\n",
        encoding="utf-8",
    )
    hidden = project / ".reverse" / "decision.md"
    generated = project / "var" / "runtime" / "generated.md"
    hidden.parent.mkdir()
    generated.parent.mkdir(parents=True)
    hidden.write_text("# Hidden decision\nSemantic search must include reverse notes.\n", encoding="utf-8")
    generated.write_text("# Generated cache\nMust not enter the semantic corpus.\n", encoding="utf-8")
    outside.write_text("private outside content", encoding="utf-8")
    log_path = tmp_path / "qmd-calls.ndjson"
    fake_qmd = tmp_path / "qmd"
    fake_qmd.write_text(
        "#!/usr/bin/env python3\n"
        "import json,os,sys\n"
        "from pathlib import Path\n"
        "root=Path(__file__).parent\n"
        "entry={'argv':sys.argv[1:],'index':os.environ.get('INDEX_PATH'),'config':os.environ.get('QMD_CONFIG_DIR'),'cwd':os.getcwd(),'ambient_secret':os.environ.get('PARENT_DB_PASSWORD')}\n"
        "with (root/'qmd-calls.ndjson').open('a',encoding='utf-8') as handle: handle.write(json.dumps(entry)+'\\n')\n"
        "index=Path(os.environ['INDEX_PATH']); config=Path(os.environ['QMD_CONFIG_DIR'])\n"
        "if sys.argv[1:3] == ['collection','add']:\n"
        " config.mkdir(parents=True,exist_ok=True); (config/'index.yml').write_text('collections: {}\\n'); index.write_text('db')\n"
        "elif sys.argv[1] == 'update': index.write_text('db-updated')\n"
        "elif sys.argv[1] == 'embed': index.write_text('vectors')\n"
        "elif sys.argv[1] == 'vsearch':\n"
        " projection=config.parent/'projection'; manifest=json.loads((projection/'manifest.json').read_text())\n"
        " generated=next(key for key,value in manifest['entries'].items() if value == 'docs/billing.md'); projected=projection/generated\n"
        " print(json.dumps([{'score':.91,'file':str(projected),'line':2,'title':'Billing SSOT','snippet':'credit ledger'},"
        " {'score':1,'file':str(root/'outside.md'),'line':1,'title':'Outside','snippet':'drop me'}]))\n",
        encoding="utf-8",
    )
    fake_qmd.chmod(0o700)
    monkeypatch.setenv("PARENT_DB_PASSWORD", "fake-parent-secret")
    service = ExecutorService(_config(tmp_path, qmd_bin=str(fake_qmd), document_index_timeout_s=5))
    before = {str(path.relative_to(project)): path.read_bytes() for path in project.rglob("*") if path.is_file()}

    untouched = service.documents.index_status(project)
    assert untouched["state"] == "NOT_INDEXED"
    assert not (service.config.data_root / "qmd-projects").exists()
    service.documents.start_index(project)
    deadline = time.monotonic() + 5
    status = service.documents.index_status(project)
    while status["state"] == "BUILDING" and time.monotonic() < deadline:
        time.sleep(0.02)
        status = service.documents.index_status(project)

    assert status["state"] == "READY"
    assert status["project_files_mutated"] is False
    assert status["documents"] == 2
    projection_manifest = json.loads((Path(status["writes"]) / "projection" / "manifest.json").read_text(encoding="utf-8"))
    assert set(projection_manifest["entries"].values()) == {"docs/billing.md", ".reverse/decision.md"}
    assert projection_manifest["redacted_documents"] == 1
    assert projection_manifest["redaction_markers"] >= 3
    generated = next(key for key, value in projection_manifest["entries"].items() if value == "docs/billing.md")
    projected = (Path(status["writes"]) / "projection" / generated).read_text(encoding="utf-8")
    for secret in ["fake-prod-pass", "ghp_", "BEGIN PRIVATE KEY", "A" * 64]:
        assert secret not in projected
    assert "[REDACTED:" in projected
    result = service.documents.search(project, "credit ledger", limit=40)
    assert result["mode"] == "qmd-project-vector"
    assert result["results"] == [
        {"path": "docs/billing.md", "title": "Billing SSOT", "snippet": "credit ledger", "line": 2, "score": 0.91}
    ]
    calls = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert calls[0]["argv"][0:2] == ["collection", "add"]
    assert Path(calls[0]["argv"][2]).is_relative_to(service.config.data_root / "qmd-projects")
    assert calls[0]["argv"][3:] == ["--name", "project-documents", "--mask", "**/*.md"]
    assert calls[1]["argv"][0] == "embed"
    assert calls[2]["argv"][0] == "vsearch"
    for call in calls:
        assert Path(call["index"]).is_relative_to(service.config.data_root / "qmd-projects")
        assert Path(call["config"]).is_relative_to(service.config.data_root / "qmd-projects")
        assert call["ambient_secret"] is None
    assert {str(path.relative_to(project)): path.read_bytes() for path in project.rglob("*") if path.is_file()} == before
    assert not (tmp_path / "owned").exists()

    service.documents.start_index(project)
    deadline = time.monotonic() + 5
    while service.documents.index_status(project)["state"] == "BUILDING" and time.monotonic() < deadline:
        time.sleep(0.02)
    calls = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert any(call["argv"] == ["update"] for call in calls)
    service.documents.stop()


def test_project_document_search_falls_back_without_implicit_index_write(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "README.md").write_text("Billing credit ledger rules", encoding="utf-8")
    service = ExecutorService(_config(tmp_path))

    result = service.documents.search(project, "credit ledger")

    assert result["mode"] == "bounded-local-text"
    assert result["index"]["state"] == "NOT_INDEXED"
    assert result["results"][0]["path"] == "README.md"
    assert not (service.config.data_root / "qmd-projects").exists()


def test_project_qmd_index_rejects_symlink_workspace(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    data_root = tmp_path / "platform"
    base = data_root / "qmd-projects"
    outside = tmp_path / "outside-index"
    base.mkdir(parents=True)
    outside.mkdir()
    key = hashlib.sha256(str(project.resolve()).encode("utf-8")).hexdigest()[:20]
    (base / key).symlink_to(outside, target_is_directory=True)
    service = ExecutorService(_config(tmp_path, data_root=data_root))

    with pytest.raises(ValueError, match="workspace cannot be a symlink"):
        service.documents.start_index(project)

    assert list(outside.iterdir()) == []


def test_project_qmd_index_rejects_symlink_config_child(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    data_root = tmp_path / "platform"
    key = hashlib.sha256(str(project.resolve()).encode("utf-8")).hexdigest()[:20]
    workspace = data_root / "qmd-projects" / key
    outside = tmp_path / "outside-config"
    workspace.mkdir(parents=True)
    outside.mkdir()
    (workspace / "config").symlink_to(outside, target_is_directory=True)
    service = ExecutorService(_config(tmp_path, data_root=data_root, qmd_bin="/usr/bin/true"))

    with pytest.raises(ValueError, match="config directory cannot be a symlink"):
        service.documents.start_index(project)

    assert list(outside.iterdir()) == []


def test_document_archive_proposal_is_gated_and_never_moves_files(tmp_path):
    project = tmp_path / "project"
    process = project / "scratchpad" / "audit-demo" / "finding.md"
    formal = project / "docs" / "guide.md"
    process.parent.mkdir(parents=True)
    formal.parent.mkdir()
    process.write_text("process", encoding="utf-8")
    formal.write_text("formal", encoding="utf-8")
    service = ExecutorService(_config(tmp_path))

    created = service.documents.create_archive_proposal(project, ["scratchpad/audit-demo/finding.md"])

    assert created["state"] == "PENDING_APPROVAL"
    assert created["risk"] == "irreversible"
    assert process.is_file()
    gated = [node for node in created["plan_draft"]["nodes"] if node.get("gate")]
    assert [(node["id"], node["gate"]["type"]) for node in gated] == [("apply_operation", "irreversible")]
    proposal = service.store.goal_dir(created["goal_id"]) / "document-archive-proposal.json"
    assert json.loads(proposal.read_text(encoding="utf-8"))["mode"] == "move-only-after-human-gate"
    with pytest.raises(ValueError, match="non-process"):
        service.documents.create_archive_proposal(project, ["docs/guide.md"])
    with pytest.raises(ValueError, match="duplicate"):
        service.documents.create_archive_proposal(project, ["scratchpad/audit-demo/finding.md"] * 2)
    with pytest.raises((OSError, ValueError)):
        service.documents.create_archive_proposal(project, ["../outside.md"])


def _approve_deterministic_node(service, created, project):
    plan = created["plan_draft"]
    node = next(item for item in plan["nodes"] if item.get("deterministic_action"))
    run_root = service.store.goal_dir(created["goal_id"]) / "runs" / plan["runTag"]
    gates = run_root / "_gates"
    gates.mkdir(parents=True, exist_ok=True)
    (gates / f"{node['id']}.answer.json").write_text(
        json.dumps({"decision": "approve", "rationale": "reviewed exact manifest"}), encoding="utf-8"
    )
    return plan, node, run_root


def test_document_archive_mover_runs_only_after_gate_and_records_exact_move(tmp_path):
    project = tmp_path / "project"
    source = project / "scratchpad" / "finding.md"
    source.parent.mkdir(parents=True)
    source.write_text("# Process\n", encoding="utf-8")
    service = ExecutorService(_config(tmp_path))
    created = service.documents.create_archive_proposal(project, ["scratchpad/finding.md"])
    plan = created["plan_draft"]
    node = next(item for item in plan["nodes"] if item.get("deterministic_action"))
    run_root = service.store.goal_dir(created["goal_id"]) / "runs" / plan["runTag"]
    run_root.mkdir(parents=True)

    blocked = service.codex_jobs._run_node(created["goal_id"], plan, node, project, run_root, 10)
    assert blocked["ok"] is False
    assert blocked["error_class"] == "gate_not_approved"
    assert source.is_file()

    plan, node, run_root = _approve_deterministic_node(service, created, project)
    moved = service.codex_jobs._run_node(created["goal_id"], plan, node, project, run_root, 10)
    destination = project / "_archive" / "agentos-proposed" / "scratchpad" / "finding.md"
    assert moved["ok"] is True
    assert not source.exists()
    assert destination.read_text(encoding="utf-8") == "# Process\n"
    artifact = Path(moved["artifact"]["path"])
    report = artifact.read_text(encoding="utf-8")
    assert "Deterministic Document Archive · PASS" in report
    assert "`scratchpad/finding.md`" in report
    assert "`moved`" in report


def test_document_archive_mover_conflict_is_all_or_nothing(tmp_path):
    project = tmp_path / "project"
    first = project / "scratchpad" / "first.md"
    second = project / "scratchpad" / "second.md"
    first.parent.mkdir(parents=True)
    first.write_text("first", encoding="utf-8")
    second.write_text("second", encoding="utf-8")
    service = ExecutorService(_config(tmp_path))
    created = service.documents.create_archive_proposal(project, ["scratchpad/first.md", "scratchpad/second.md"])
    plan, node, run_root = _approve_deterministic_node(service, created, project)
    conflict = project / "_archive" / "agentos-proposed" / "scratchpad" / "second.md"
    conflict.parent.mkdir(parents=True)
    conflict.write_text("human file", encoding="utf-8")

    result = service.codex_jobs._run_node(created["goal_id"], plan, node, project, run_root, 10)

    assert result["ok"] is False
    assert first.read_text(encoding="utf-8") == "first"
    assert second.read_text(encoding="utf-8") == "second"
    assert conflict.read_text(encoding="utf-8") == "human file"
    assert "destination already exists" in Path(result["artifact"]["path"]).read_text(encoding="utf-8")


def test_document_archive_mover_rejects_symlink_swap_and_rolls_back_mid_move(tmp_path, monkeypatch):
    project = tmp_path / "project"
    first = project / "scratchpad" / "first.md"
    second = project / "scratchpad" / "second.md"
    first.parent.mkdir(parents=True)
    first.write_text("first", encoding="utf-8")
    second.write_text("second", encoding="utf-8")
    service = ExecutorService(_config(tmp_path))
    created = service.documents.create_archive_proposal(project, ["scratchpad/first.md", "scratchpad/second.md"])
    action = next(item for item in created["plan_draft"]["nodes"] if item.get("deterministic_action"))["deterministic_action"]
    outside = tmp_path / "outside.md"
    outside.write_text("outside", encoding="utf-8")
    second.unlink()
    second.symlink_to(outside)

    refused = run_document_archive_move(action, project_root=project.resolve(), goal_dir=service.store.goal_dir(created["goal_id"]))
    assert refused["success"] is False
    assert "symlink component is forbidden" in refused["error"]
    assert first.is_file()
    assert outside.read_text(encoding="utf-8") == "outside"

    second.unlink()
    second.write_text("second", encoding="utf-8")
    recreated = service.documents.create_archive_proposal(project, ["scratchpad/first.md", "scratchpad/second.md"])
    second_action = next(item for item in recreated["plan_draft"]["nodes"] if item.get("deterministic_action"))["deterministic_action"]
    import executor.document_archive as archive_module

    real_replace = archive_module.os.replace
    calls = {"count": 0}

    def fail_second_move(source, destination):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("injected move failure")
        return real_replace(source, destination)

    monkeypatch.setattr(archive_module.os, "replace", fail_second_move)
    rolled_back = run_document_archive_move(
        second_action,
        project_root=project.resolve(),
        goal_dir=service.store.goal_dir(recreated["goal_id"]),
    )
    assert rolled_back["success"] is False
    assert rolled_back["rollback_complete"] is True
    assert first.read_text(encoding="utf-8") == "first"
    assert second.read_text(encoding="utf-8") == "second"
    assert [row["result"] for row in rolled_back["rows"]] == ["rolled-back", "preflight-ready"]


def test_prompt_coach_makes_research_guidance_explicit_and_redacts_secret():
    secret = "sk-proj-abcdefghijklmnopqrstuvwx"

    result = PromptCoach().coach(f"对比三种数据库选型，token {secret}\n需要给推荐")

    assert result["task_type"] == "research"
    assert "research-cognition" in result["improved"]
    assert "可重跑" in result["improved"]
    assert secret not in json.dumps(result, ensure_ascii=False)


def test_mixed_ops_goal_preserves_research_intent_and_reminder():
    result = PromptCoach().coach("对比三种部署方案，给出选型依据和上线前回滚证据")

    assert result["task_type"] == "ops"
    assert result["risk"] == "irreversible"
    assert "research-cognition" in result["improved"]
    assert any("research-cognition" in item for item in result["guidance"])


def test_wiki_qmd_results_enter_goal_envelope_and_every_plan_node_context(tmp_path):
    vault = tmp_path / "wiki-vault"
    page = vault / "wiki" / "deployment.md"
    page.parent.mkdir(parents=True)
    page.write_text("# Deployment decision\nPrefer an authenticated tailnet.\n", encoding="utf-8")
    fake_qmd = tmp_path / "qmd"
    fake_qmd.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        f"print(json.dumps([{{'score':.93,'file':{str(page)!r},'line':2,'title':'Deployment decision','snippet':'authenticated tailnet'}}]))\n",
        encoding="utf-8",
    )
    fake_qmd.chmod(0o700)
    project = tmp_path / "project"
    project.mkdir()
    service = ExecutorService(
        _config(
            tmp_path,
            qmd_bin=str(fake_qmd),
            wiki_vault_root=vault,
            wiki_goal_context_enabled=True,
        )
    )

    created = service.store.create("调研本机驾驶舱的认证隧道方案并交叉核验", project)

    context = created["envelope"]["wiki_context"]
    assert context["status"] == "ready"
    assert context["mode"] == "qmd-vector"
    assert context["results"][0]["path"] == "wiki/deployment.md"
    for node in created["plan_draft"]["nodes"]:
        node_context = node["brief"]["context"]
        assert "Wiki context (QMD, read-only" in node_context
        assert "Deployment decision [wiki/deployment.md]" in node_context


def test_notification_dispatcher_pushes_gate_failure_completion_once(tmp_path):
    now = "2099-01-01T00:00:00Z"

    class Store:
        def list(self):
            return [
                {"goal_id": "g-gate-12345", "redacted_title": "Gate task", "state": "PAUSED_AT_GATE", "updated_at": now},
                {"goal_id": "g-fail-12345", "redacted_title": "Failed task", "state": "CRASHED", "updated_at": now},
                {"goal_id": "g-done-12345", "redacted_title": "Done task", "state": "COMPLETED", "updated_at": "2099-01-01T00:00:00Z"},
            ]

    sent = []

    def sender(url, body, headers, timeout):
        sent.append((url, body.decode(), headers, timeout))

    config = _config(
        tmp_path,
        ntfy_url="https://ntfy.example/private-topic",
        public_url="https://mac.tail.example",
        public_origins=("https://mac.tail.example",),
    )
    dispatcher = NotificationDispatcher(
        config,
        Store(),
        lambda goal_id: [{"gate_id": "approve", "question": "Proceed?", "answered": False}] if goal_id == "g-gate-12345" else [],
        sender=sender,
    )

    first = dispatcher.scan_once()
    state_mtime = dispatcher.state_path.stat().st_mtime_ns
    second = dispatcher.scan_once()

    assert {row["kind"] for row in first} == {"gate", "failed", "completed"}
    assert second == []
    assert len(sent) == 3
    assert dispatcher.state_path.stat().st_mtime_ns == state_mtime
    assert all(item[2]["Actions"] == "view, Open Cockpit, https://mac.tail.example" for item in sent)
    assert json.loads(dispatcher.state_path.read_text(encoding="utf-8"))["seen"]
    assert dispatcher.status()["delivery_state"] == "healthy"

    failing_config = _config(
        tmp_path,
        data_root=tmp_path / "failing-platform",
        ntfy_url="https://ntfy.example/private-topic",
        public_url="https://mac.tail.example",
        public_origins=("https://mac.tail.example",),
    )
    failing = NotificationDispatcher(
        failing_config,
        Store(),
        lambda goal_id: [{"gate_id": "approve", "question": "Proceed?", "answered": False}] if goal_id == "g-gate-12345" else [],
        sender=lambda *_args: (_ for _ in ()).throw(OSError("offline")),
    )
    failing.scan_once()
    assert failing.status()["delivery_state"] == "error"
    assert failing.status()["last_error"] == "OSError"


def test_capacity_truth_distinguishes_workflow_queue_from_agentos_global_limit(monkeypatch):
    monkeypatch.setattr(os, "cpu_count", lambda: 14)

    capacity = execution_capacity()

    assert capacity["workflow_active_limit"] == 12
    assert capacity["excess_workflow_nodes"] == "queued"
    assert capacity["agentos_global_goal_limit"] is None


def test_launchd_delivery_is_staged_outside_desktop_and_never_auto_loads():
    with (REPO_ROOT / "ops" / "com.lambsmall.agentos-cockpit.plist").open("rb") as handle:
        plist = plistlib.load(handle)
    combined = "\n".join(plist["ProgramArguments"] + [plist["WorkingDirectory"]])
    scripts = (REPO_ROOT / "ops" / "stage-runtime.sh").read_text(encoding="utf-8")
    cockpit = (REPO_ROOT / "cockpit.sh").read_text(encoding="utf-8")

    assert "/Desktop/" not in combined
    assert "/Library/Application Support/agentOS/cockpit" in combined
    assert "launchctl" not in scripts
    assert 'source "$ENV_FILE"' not in cockpit and "eval " not in cockpit
    assert plist["RunAtLoad"] is True and plist["KeepAlive"] is True


def test_stage_runtime_copies_platform_history_once_and_refuses_divergent_roots(tmp_path):
    home = tmp_path / "home"
    runtime = tmp_path / "runtime"
    engine = tmp_path / "engine"
    source = tmp_path / "source-platform"
    goal = source / "goals" / "g-20990101-history"
    goal.mkdir(parents=True)
    (goal / "goal.json").write_text('{"state":"COMPLETED"}\n', encoding="utf-8")
    engine.mkdir()
    (engine / "plan-compile.js").write_text("// fixture\n", encoding="utf-8")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_python = fake_bin / "python3"
    fake_python.write_text(
        "#!/usr/bin/env bash\n"
        "if [[ \"$1\" == '-m' && \"$2\" == 'venv' ]]; then\n"
        "  mkdir -p \"$3/bin\"\n"
        "  cp \"$0\" \"$3/bin/python\"\n"
        "  chmod +x \"$3/bin/python\"\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake_python.chmod(0o700)
    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "AGENTOS_STAGE_APPROVED": "YES",
        "AGENTOS_RUNTIME_ROOT": str(runtime),
        "AGENTOS_ENGINE_SOURCE": str(engine),
        "AGENTOS_PLATFORM_SOURCE": str(source),
    }

    first = subprocess.run(
        ["bash", str(REPO_ROOT / "ops" / "stage-runtime.sh"), "--stage"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    target_goal = home / ".agentos" / "platform" / "goals" / goal.name / "goal.json"
    receipt = json.loads((home / ".agentos" / "platform-migration-receipt.json").read_text(encoding="utf-8"))
    assert first.returncode == 0, first.stderr
    assert target_goal.read_text(encoding="utf-8") == '{"state":"COMPLETED"}\n'
    assert receipt["status"] == "copied-source-to-launchd-root"
    assert receipt["goal_count"] == 1
    assert "No LaunchAgent was installed or loaded" in first.stdout

    target_goal.write_text('{"state":"DIVERGED"}\n', encoding="utf-8")
    second = subprocess.run(
        ["bash", str(REPO_ROOT / "ops" / "stage-runtime.sh"), "--stage"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert second.returncode == 6
    assert "refusing to overwrite or merge" in second.stderr
    assert target_goal.read_text(encoding="utf-8") == '{"state":"DIVERGED"}\n'
    assert (goal / "goal.json").read_text(encoding="utf-8") == '{"state":"COMPLETED"}\n'
