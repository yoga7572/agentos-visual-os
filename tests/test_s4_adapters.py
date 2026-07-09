from __future__ import annotations

import json
import os
from pathlib import Path

from server.adapters.claude_sessions import ClaudeSessionsAdapter
from server.adapters.codex_events import CodexEventsAdapter
from server.redact import redact_string


def _jsonl_line(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False) + "\n"


def _assert_file_needs_no_redaction(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert redact_string(text) == text


def test_claude_sessions_indexes_file_level_and_never_persists_raw_body(tmp_path):
    root = tmp_path / "projects"
    project = root / "proj-alpha"
    empty_project = root / "empty-proj"
    project.mkdir(parents=True)
    empty_project.mkdir()
    (project / "MEMORY.md").write_text("memory body should not be indexed\n", encoding="utf-8")
    session = project / "session-one.jsonl"
    session.write_text(
        _jsonl_line({"type": "user", "timestamp": "2026-07-09T01:00:00Z", "message": {"content": "prompt sk-proj-abcdefghijklmnopqrstuvwxyz"}})
        + "{bad json\n"
        + _jsonl_line({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read"}]}}),
        encoding="utf-8",
    )
    index_path = tmp_path / "var" / "index" / "claude_sessions.json"
    adapter = ClaudeSessionsAdapter(root=root, index_path=index_path)

    result = adapter.collect()

    assert result.status == "degraded"
    assert result.partial is True
    assert result.data["project_count"] == 2
    assert result.data["session_file_count"] == 1
    assert result.data["memory_file_count"] == 1
    assert result.data["bad_line_count"] == 1
    assert result.data["items"][0]["session_count"] == 1
    stored = index_path.read_text(encoding="utf-8")
    assert "prompt" not in stored
    assert "sk-proj-abcdefghijklmnopqrstuvwxyz" not in stored
    assert "memory body" not in stored
    _assert_file_needs_no_redaction(index_path)

    project_id = result.data["items"][0]["id"]
    files = adapter.project_files_result(project_id)
    file_id = files.data["items"][0]["id"]
    detail = adapter.session_result(project_id, file_id)
    assert detail.status == "degraded"
    assert detail.data["count"] == 2
    assert detail.data["items"][0] == {"type": "user", "timestamp": "2026-07-09T01:00:00Z"}
    assert detail.data["items"][1] == {"type": "assistant", "tool_name": "Read"}
    assert "content" not in json.dumps(detail.to_dict(), ensure_ascii=False)


def test_claude_sessions_incremental_append_and_truncate_rebuilds_counts(tmp_path):
    root = tmp_path / "projects"
    project = root / "proj"
    project.mkdir(parents=True)
    session = project / "s.jsonl"
    session.write_text(_jsonl_line({"type": "first"}), encoding="utf-8")
    adapter = ClaudeSessionsAdapter(root=root, index_path=tmp_path / "index.json")

    first = adapter.collect()
    project_id = first.data["items"][0]["id"]
    file_id = adapter.project_files_result(project_id).data["items"][0]["id"]
    assert adapter._files[file_id]["line_count"] == 1

    with session.open("a", encoding="utf-8") as handle:
        handle.write(_jsonl_line({"type": "second"}))
    adapter.collect()
    assert adapter._files[file_id]["line_count"] == 2

    session.write_text(_jsonl_line({"type": "rebuilt"}), encoding="utf-8")
    adapter.collect()
    assert adapter._files[file_id]["line_count"] == 1
    detail = adapter.session_result(project_id, file_id)
    assert detail.data["items"] == [{"type": "rebuilt"}]


def test_claude_sessions_missing_root_is_permission_error(tmp_path):
    adapter = ClaudeSessionsAdapter(root=tmp_path / "missing", index_path=tmp_path / "index.json")
    result = adapter.collect()
    assert result.status == "error"
    assert result.error_code == "permission_denied"


def test_codex_events_tail_bad_line_partial_and_no_raw_content(tmp_path):
    root = tmp_path / "workspace"
    codex_dir = root / "repo" / ".codex"
    codex_dir.mkdir(parents=True)
    events = codex_dir / "run.events.jsonl"
    events.write_text(
        _jsonl_line({"type": "thread.started", "timestamp": "2026-07-09T02:00:00Z", "prompt": "secret ghp_abcdefghijklmnopqrstuvwxyz1234567890"})
        + "{truncated\n"
        + _jsonl_line({"type": "item.completed", "item": {"type": "agent_message", "content": "never emit"}}),
        encoding="utf-8",
    )
    adapter = CodexEventsAdapter(roots=[root], index_path=tmp_path / "var" / "index" / "codex_events.json")

    listed = adapter.collect()
    assert listed.status == "ok"
    item = listed.data["items"][0]
    result = adapter.tail_result(item["id"], item["token"])

    assert result.status == "degraded"
    assert result.partial is True
    assert result.data["bad_line_count"] == 1
    assert result.data["items"] == [
        {"type": "thread.started", "timestamp": "2026-07-09T02:00:00Z"},
        {"type": "item.completed", "item_type": "agent_message"},
    ]
    encoded = json.dumps(result.to_dict(), ensure_ascii=False)
    assert "prompt" not in encoded
    assert "secret" not in encoded
    assert "content" not in encoded
    _assert_file_needs_no_redaction(adapter.index_path)

    second = adapter.tail_result(item["id"], result.data["next_token"])
    assert second.status == "ok"
    assert second.data["items"] == []


def test_codex_events_small_file_real_variable_appends_do_not_reset_or_duplicate(tmp_path):
    root = tmp_path / "workspace"
    codex_dir = root / "repo" / ".codex"
    codex_dir.mkdir(parents=True)
    events = codex_dir / "run.events.jsonl"
    events.write_text("", encoding="utf-8")
    adapter = CodexEventsAdapter(roots=[root], index_path=tmp_path / "index.json")
    item = adapter.collect().data["items"][0]
    token = item["token"]
    received: list[str] = []

    for index in range(10):
        with events.open("a", encoding="utf-8") as handle:
            handle.write(_jsonl_line({"type": f"append.{index}", "timestamp": f"t-{index}", "ignored": "x" * index}))
        result = adapter.tail_result(item["id"], token)
        token = result.data["next_token"]
        assert result.status == "ok"
        assert result.data["reset"] is False
        assert result.data["reset_reason"] is None
        assert result.data["count"] == 1
        received.extend(row["type"] for row in result.data["items"])

    assert events.stat().st_size < 1024
    assert received == [f"append.{index}" for index in range(10)]
    assert len(received) == len(set(received)) == 10


def test_codex_events_copytruncate_same_inode_resets_generation_without_cross_gen_concat(tmp_path):
    root = tmp_path / "workspace"
    codex_dir = root / "repo" / ".codex"
    codex_dir.mkdir(parents=True)
    events = codex_dir / "run.events.jsonl"
    old_line = _jsonl_line({"type": "turn.started", "timestamp": "old"})
    events.write_text(old_line, encoding="utf-8")
    adapter = CodexEventsAdapter(roots=[root], index_path=tmp_path / "index.json")
    item = adapter.collect().data["items"][0]
    inode_before = events.stat().st_ino
    first = adapter.tail_result(item["id"], item["token"])
    assert first.data["items"] == [{"type": "turn.started", "timestamp": "old"}]

    new_line = _jsonl_line({"type": "turn.completed", "timestamp": "new", "ignored": "x" * len(old_line)})
    with events.open("r+", encoding="utf-8") as handle:
        handle.seek(0)
        handle.truncate(0)
        handle.write(new_line)
    assert events.stat().st_ino == inode_before
    assert events.stat().st_size > first.data["offset"]

    reset = adapter.tail_result(item["id"], first.data["next_token"])

    assert reset.status == "ok"
    assert reset.data["reset"] is True
    assert reset.data["reset_reason"] == "head_1k_hash"
    assert reset.data["generation"] == 2
    assert reset.data["items"] == [{"type": "turn.completed", "timestamp": "new"}]


def test_codex_events_size_truncate_and_inode_change_reset_independently(tmp_path):
    root = tmp_path / "workspace"
    codex_dir = root / "repo" / ".codex"
    codex_dir.mkdir(parents=True)

    truncated_events = codex_dir / "truncate.events.jsonl"
    truncated_events.write_text(_jsonl_line({"type": "old.large", "timestamp": "x" * 120}), encoding="utf-8")
    truncate_adapter = CodexEventsAdapter(roots=[root], index_path=tmp_path / "truncate-index.json")
    truncate_item = [row for row in truncate_adapter.collect().data["items"] if row["basename"] == truncated_events.name][0]
    first = truncate_adapter.tail_result(truncate_item["id"], truncate_item["token"])
    truncated_events.write_text(_jsonl_line({"type": "new"}), encoding="utf-8")

    truncated = truncate_adapter.tail_result(truncate_item["id"], first.data["next_token"])

    assert truncated.status == "ok"
    assert truncated.data["reset"] is True
    assert truncated.data["reset_reason"] == "size_truncated"
    assert truncated.data["items"] == [{"type": "new"}]

    replaced_events = codex_dir / "replace.events.jsonl"
    replaced_events.write_text(_jsonl_line({"type": "old.inode"}), encoding="utf-8")
    inode_adapter = CodexEventsAdapter(roots=[root], index_path=tmp_path / "inode-index.json")
    inode_item = [row for row in inode_adapter.collect().data["items"] if row["basename"] == replaced_events.name][0]
    first = inode_adapter.tail_result(inode_item["id"], inode_item["token"])
    inode_before = replaced_events.stat().st_ino
    replacement = codex_dir / "replacement.tmp"
    replacement.write_text(_jsonl_line({"type": "new.inode"}), encoding="utf-8")
    os.replace(replacement, replaced_events)
    assert replaced_events.stat().st_ino != inode_before

    replaced = inode_adapter.tail_result(inode_item["id"], first.data["next_token"])

    assert replaced.status == "ok"
    assert replaced.data["reset"] is True
    assert replaced.data["reset_reason"] == "inode_or_dev"
    assert replaced.data["items"] == [{"type": "new.inode"}]


def test_codex_events_append_across_1024_boundary_does_not_reset(tmp_path):
    root = tmp_path / "workspace"
    codex_dir = root / "repo" / ".codex"
    codex_dir.mkdir(parents=True)
    events = codex_dir / "run.events.jsonl"
    seed_line = _jsonl_line({"type": "seed", "timestamp": "t" * 870})
    events.write_text(seed_line, encoding="utf-8")
    assert 900 <= events.stat().st_size < 1024
    adapter = CodexEventsAdapter(roots=[root], index_path=tmp_path / "index.json")
    item = adapter.collect().data["items"][0]
    first = adapter.tail_result(item["id"], item["token"])

    with events.open("a", encoding="utf-8") as handle:
        handle.write(_jsonl_line({"type": "crossed", "timestamp": "u" * 260}))
    assert events.stat().st_size > 1024

    crossed = adapter.tail_result(item["id"], first.data["next_token"])

    assert crossed.status == "ok"
    assert crossed.data["reset"] is False
    assert crossed.data["reset_reason"] is None
    assert crossed.data["items"] == [{"type": "crossed", "timestamp": "u" * 120}]


def test_codex_events_rejects_forged_token_and_reports_disappeared_file(tmp_path):
    root = tmp_path / "workspace"
    codex_dir = root / "repo" / ".codex"
    codex_dir.mkdir(parents=True)
    events = codex_dir / "run.events.jsonl"
    events.write_text(_jsonl_line({"type": "thread.started"}), encoding="utf-8")
    adapter = CodexEventsAdapter(roots=[root], index_path=tmp_path / "index.json")
    item = adapter.collect().data["items"][0]

    forged = adapter.tail_result(item["id"], "tok_forged")
    assert forged.status == "error"
    assert forged.error_code == "permission_denied"

    events.unlink()
    disappeared = adapter.tail_result(item["id"], item["token"])
    assert disappeared.status == "error"
    assert disappeared.error_code == "permission_denied"
