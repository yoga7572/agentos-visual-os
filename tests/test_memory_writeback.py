from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from executor.config import ExecutorConfig
from executor.config import REPO_ROOT
from executor.service import ExecutorService
from tests.engine import ENGINE_ROOT


MEMORY_READER = Path.home() / ".claude" / "hooks" / "memory-recall.py"


def _service(tmp_path: Path, *, enabled: bool = True, root: Path | None = None) -> tuple[ExecutorService, Path, Path]:
    project = tmp_path / "project"
    project.mkdir()
    memory_root = root or tmp_path / "memory"
    config = ExecutorConfig(
        data_root=tmp_path / "platform",
        agentos_root=ENGINE_ROOT,
        allowed_project_roots=(tmp_path,),
        memory_write_enabled=enabled,
        memory_root=memory_root,
    )
    return ExecutorService(config), project, memory_root


def _completed(service: ExecutorService, project: Path) -> str:
    created = service.store.create("调研 AgentOS 知识回流并形成复盘", project)
    service.store.set_state(created["goal_id"], "COMPLETED", actor="system", action="fixture.completed", force=True)
    return created["goal_id"]


def test_seal_writes_real_memory_card_and_idempotent_index(tmp_path):
    service, project, memory_root = _service(tmp_path)
    goal_id = _completed(service, project)

    filed = service.seal(goal_id, {"retro_summary": "验证知识回流会落成项目记忆卡，并由 MEMORY.md 建立稳定索引。"})

    assert filed["state"] == "FILED"
    seal = json.loads((service.store.goal_dir(goal_id) / "seal.json").read_text(encoding="utf-8"))
    assert seal["automation"] == "claude-project-memory"
    card = Path(seal["memory_md_path"])
    assert card.is_file() and card.parent == memory_root
    text = card.read_text(encoding="utf-8")
    assert text.startswith("---\nname: agentos-")
    assert f"goal_id: {goal_id}" in text
    assert "复盘摘要" in text

    service.memory.write(service.store.get(goal_id), "验证知识回流会落成项目记忆卡，并由 MEMORY.md 建立稳定索引。")
    index = (memory_root / "MEMORY.md").read_text(encoding="utf-8")
    assert index.count(f"agentos-{goal_id}.md") == 1


def test_default_memory_root_is_dedicated_and_never_updates_user_project_index(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))
    project = tmp_path / "project"
    project.mkdir()
    project_key = str(project.resolve()).replace("/", "-")
    user_memory_root = fake_home / ".claude" / "projects" / project_key / "memory"
    user_memory_root.mkdir(parents=True)
    user_index = user_memory_root / "MEMORY.md"
    user_index.write_text("# Handwritten memory\n\n- preserve this index exactly\n", encoding="utf-8")
    before = user_index.read_bytes()
    config = ExecutorConfig(
        data_root=tmp_path / "platform",
        agentos_root=ENGINE_ROOT,
        allowed_project_roots=(tmp_path,),
        memory_root=None,
    )
    service = ExecutorService(config)
    goal_id = _completed(service, project)

    service.seal(goal_id, {"retro_summary": "默认 seal 只能写入 agentOS 专属记忆目录，不能稀释用户手写主索引。"})

    dedicated_key = str(REPO_ROOT.resolve()).replace("/", "-")
    dedicated_root = fake_home / ".claude" / "projects" / dedicated_key / "memory"
    assert dedicated_root != user_memory_root
    assert (dedicated_root / f"agentos-{goal_id}.md").is_file()
    assert f"agentos-{goal_id}.md" in (dedicated_root / "MEMORY.md").read_text(encoding="utf-8")
    assert user_index.read_bytes() == before
    assert list(user_memory_root.glob("agentos-*.md")) == []


def test_memory_writeback_redacts_secrets_from_card_and_index(tmp_path):
    service, project, memory_root = _service(tmp_path)
    goal_id = _completed(service, project)
    secret = "sk-proj-abcdefghijklmnopqrstuvwx"

    service.seal(goal_id, {"retro_summary": f"真实结论已验证，临时令牌 {secret} 不得进入任何沉淀。"})

    persisted = b"\n".join(path.read_bytes() for path in memory_root.glob("*.md"))
    assert secret.encode() not in persisted
    assert b"REDACTED" in persisted


def test_memory_writeback_fails_before_filing_or_writing_on_invalid_state_and_summary(tmp_path):
    service, project, memory_root = _service(tmp_path)
    created = service.store.create("调研一个尚未完成的目标", project)

    with pytest.raises(ValueError, match="completed"):
        service.seal(created["goal_id"], {"retro_summary": "这段足够长但目标尚未完成。"})
    assert not memory_root.exists()

    goal_id = _completed(service, project)
    with pytest.raises(ValueError, match="concrete retro_summary"):
        service.seal(goal_id, {"retro_summary": "太短"})
    assert service.store.get(goal_id)["state"] == "COMPLETED"
    assert not (service.store.goal_dir(goal_id) / "seal.json").exists()


def test_memory_root_symlink_and_disabled_writer_fail_closed(tmp_path):
    target = tmp_path / "real-memory"
    target.mkdir()
    link = tmp_path / "memory-link"
    link.symlink_to(target, target_is_directory=True)
    service, project, _root = _service(tmp_path, root=link)
    goal_id = _completed(service, project)
    with pytest.raises(ValueError, match="symlink"):
        service.seal(goal_id, {"retro_summary": "这是一段足够具体的项目复盘摘要。"})

    other = tmp_path / "disabled"
    other.mkdir()
    disabled, disabled_project, memory_root = _service(other, enabled=False)
    disabled_goal = _completed(disabled, disabled_project)
    with pytest.raises(ValueError, match="disabled"):
        disabled.seal(disabled_goal, {"retro_summary": "这是一段足够具体的项目复盘摘要。"})
    assert not memory_root.exists()


def test_pointer_only_seal_remains_explicit_opt_out(tmp_path):
    service, project, memory_root = _service(tmp_path)
    goal_id = _completed(service, project)

    filed = service.seal(
        goal_id,
        {"retro_summary": "人工选择仅保留指针。", "memory_md_path": "/tmp/manual-memory.md"},
        write_memory_card=False,
    )

    assert filed["state"] == "FILED"
    assert not memory_root.exists()
    seal = json.loads((service.store.goal_dir(goal_id) / "seal.json").read_text(encoding="utf-8"))
    assert seal["automation"] == "manual-pointers-only"


@pytest.mark.skipif(not MEMORY_READER.is_file(), reason="needs a local memory-recall.py hook")
def test_written_card_is_recallable_by_installed_memory_reader(tmp_path):
    fake_home = tmp_path / "home"
    memory_root = fake_home / ".claude" / "projects" / "demo-project" / "memory"
    service, project, _root = _service(tmp_path, root=memory_root)
    goal_id = _completed(service, project)
    service.seal(
        goal_id,
        {"retro_summary": "Round2RecallFixture proves that seal output is immediately discoverable by the installed memory reader."},
    )
    env = dict(os.environ)
    env["HOME"] = str(fake_home)

    completed = subprocess.run(
        [
            sys.executable,
            str(MEMORY_READER),
            "--query",
            "Round2RecallFixture",
            "--project",
            "demo-project",
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
        env=env,
    )

    assert completed.returncode == 0
    assert "Round2RecallFixture" in completed.stdout
    assert f"agentos-{goal_id}.md" in completed.stdout
