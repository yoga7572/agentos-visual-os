from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path

from server import proc
from server.adapters.cc_live import CCLiveAdapter
from server.adapters.fanout_live import FanoutLiveAdapter
from server.adapters.proc_probe import ProcProbeAdapter
from server.redact import redact_string


SECRET = "sk-ant-api03-" + "x" * 80
LONG_CN = "这是不应该出现在输出里的超长中文正文" * 80


def _jsonl(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False) + "\n"


def _touch_mtime(path: Path, age_seconds: int) -> None:
    ts = time.time() - age_seconds
    os.utime(path, (ts, ts))


def _assert_clean_text(text: str) -> None:
    assert SECRET not in text
    assert LONG_CN[:20] not in text
    assert "api03" not in text


def _assert_file_needs_no_redaction(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert redact_string(text) == text


def test_cc_live_active_stalled_disappeared_and_no_raw_body(tmp_path):
    root = tmp_path / "projects"
    project = root / "proj-live"
    project.mkdir(parents=True)
    session = project / "60ddd745-session.jsonl"
    session.write_text(
        _jsonl({"type": "user", "timestamp": "2026-07-09T01:00:00Z", "message": {"content": SECRET + LONG_CN}})
        + _jsonl({"type": "assistant", "timestamp": "2026-07-09T01:02:00Z", "message": {"content": [{"type": "text", "text": LONG_CN}, {"type": "tool_use", "name": "Skill"}]}}),
        encoding="utf-8",
    )
    _touch_mtime(session, 120)
    index_path = tmp_path / "var" / "index" / "cc_live.json"
    adapter = CCLiveAdapter(root=root, index_path=index_path)

    result = adapter.collect()

    assert result.status == "ok"
    assert result.data["items"] == [
        {
            "session_id": "60ddd745-ses",
            "project": "proj-live",
            "last_event_type": "assistant",
            "last_tool_name": "Skill",
            "last_activity_ts": "2026-07-09T01:02:00Z",
            "started_ts": "2026-07-09T01:00:00Z",
            "waiting_hint": True,
            "mtime": session.stat().st_mtime,
        }
    ]
    serialized = json.dumps(result.to_dict(), ensure_ascii=False)
    _assert_clean_text(serialized)
    _assert_clean_text(index_path.read_text(encoding="utf-8"))
    _assert_file_needs_no_redaction(index_path)
    assert "content" not in serialized
    assert "content" not in index_path.read_text(encoding="utf-8")
    assert result.data["capability_pulse"]["skill_calls"][0]["name"] == "Skill"

    session.unlink()
    disappeared = adapter.collect()
    assert disappeared.status == "empty"
    assert disappeared.data["disappeared_count"] == 1


def test_cc_live_inactive_file_is_empty(tmp_path):
    root = tmp_path / "projects"
    project = root / "proj-still"
    project.mkdir(parents=True)
    session = project / "old.jsonl"
    session.write_text(_jsonl({"type": "assistant", "timestamp": "2026-07-09T00:00:00Z", "message": {"content": SECRET}}), encoding="utf-8")
    _touch_mtime(session, 700)

    result = CCLiveAdapter(root=root, index_path=tmp_path / "index.json").collect()

    assert result.status == "empty"
    assert result.data["count"] == 0
    _assert_clean_text(json.dumps(result.to_dict(), ensure_ascii=False))


def test_fanout_live_active_stopped_disappeared_and_no_raw_tail(tmp_path):
    root = tmp_path / "projects"
    project = root / "proj-fanout"
    project.mkdir(parents=True)
    session = project / "abc123.jsonl"
    session.write_text(_jsonl({"type": "assistant"}), encoding="utf-8")
    agent_dir = project / "subagents"
    agent_dir.mkdir()
    agent = agent_dir / "agent-reviewer.jsonl"
    agent.write_text(_jsonl({"type": "message", "timestamp": "2026-07-09T02:00:00Z", "message": {"content": SECRET + LONG_CN}}), encoding="utf-8")
    workflow_dir = project / "workflows" / "wf-one"
    workflow_dir.mkdir(parents=True)
    journal = workflow_dir / "journal.jsonl"
    journal.write_text(_jsonl({"type": "result", "timestamp": "2026-07-09T02:01:00Z", "payload": SECRET + LONG_CN}), encoding="utf-8")
    _touch_mtime(session, 5)
    _touch_mtime(agent, 120)
    _touch_mtime(journal, 5)
    adapter = FanoutLiveAdapter(root=root)

    result = adapter.collect()

    assert result.status == "ok"
    item = result.data["items"][0]
    assert item["session_id"] == "abc123"
    assert item["agents"] == [{"label_or_id": "agent-reviewer", "growing": False, "last_ts": "2026-07-09T02:00:00Z"}]
    assert item["workflows"] == [{"name": "wf-one", "result_lines": 1}]
    serialized = json.dumps(result.to_dict(), ensure_ascii=False)
    _assert_clean_text(serialized)
    assert "content" not in serialized
    assert "payload" not in serialized

    agent.unlink()
    disappeared = adapter.collect()
    assert disappeared.status == "ok"
    assert disappeared.data["disappeared_count"] == 1
    assert disappeared.data["items"][0]["agents"] == []


def test_fanout_live_inactive_session_is_empty(tmp_path):
    root = tmp_path / "projects"
    project = root / "proj-idle"
    project.mkdir(parents=True)
    session = project / "idle.jsonl"
    session.write_text(_jsonl({"type": "assistant"}), encoding="utf-8")
    _touch_mtime(session, 700)

    result = FanoutLiveAdapter(root=root).collect()

    assert result.status == "empty"
    assert result.data["count"] == 0


def test_proc_probe_monkeypatched_subprocess_classifies_and_hides_cmdline(monkeypatch):
    def fake_run(argv, capture_output, text, timeout, check):
        assert capture_output is True
        assert text is True
        assert check is False
        if argv[:2] == ["/usr/bin/pgrep", "-fl"] and argv[2] == "(^|/)claude(\\s|$)":
            return subprocess.CompletedProcess(argv, 0, "101 /opt/homebrew/bin/claude --token " + SECRET + "\n", "")
        if argv[:2] == ["/usr/bin/pgrep", "-fl"] and argv[2] == "(^|/)Codex\\.app/Contents/MacOS/Codex$":
            return subprocess.CompletedProcess(argv, 0, "202 /Applications/Codex.app/Contents/MacOS/Codex\n", "")
        if argv[:2] == ["/usr/bin/pgrep", "-fl"] and argv[2] == "(^|/)Cursor\\.app/Contents/MacOS/Cursor$":
            return subprocess.CompletedProcess(argv, 0, "303 /Applications/Cursor.app/Contents/MacOS/Cursor\n", "")
        if argv[:3] == ["/usr/bin/ps", "-o", "etime="]:
            return subprocess.CompletedProcess(argv, 0, "  01:23\n", "")
        raise AssertionError(argv)

    monkeypatch.setattr(proc.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(proc.subprocess, "run", fake_run)

    result = ProcProbeAdapter().collect()

    assert result.status == "ok"
    assert result.data["items"] == [
        {"pid": 101, "host_kind": "cc", "etime": "01:23"},
        {"pid": 202, "host_kind": "codex_app", "etime": "01:23"},
        {"pid": 303, "host_kind": "cursor", "etime": "01:23"},
    ]
    serialized = json.dumps(result.to_dict(), ensure_ascii=False)
    _assert_clean_text(serialized)
    assert "/Applications" not in serialized


def test_proc_probe_no_process_is_empty(monkeypatch):
    def fake_run(argv, capture_output, text, timeout, check):
        if argv[0] == "/usr/bin/pgrep":
            return subprocess.CompletedProcess(argv, 1, "", "")
        raise AssertionError(argv)

    monkeypatch.setattr(proc.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(proc.subprocess, "run", fake_run)

    result = ProcProbeAdapter().collect()

    assert result.status == "empty"
    assert result.data["count"] == 0


def test_proc_probe_templates_execute_only_probe_binaries(monkeypatch):
    monkeypatch.setattr(proc.shutil, "which", lambda name: f"/usr/bin/{name}")

    for template in ["proc_probe_pgrep_cc", "proc_probe_pgrep_codex", "proc_probe_pgrep_cursor"]:
        argv, _timeout = proc._argv_for_template(template, socket_name=None, cwd=None, query=None, pid=None)
        assert Path(argv[0]).name == "pgrep"
        assert argv[1] == "-fl"
    assert proc.PROC_PROBE_PATTERNS["cursor"] == "(^|/)Cursor\\.app/Contents/MacOS/Cursor$"
    assert re.search(proc.PROC_PROBE_PATTERNS["cursor"], "/Applications/Cursor.app/Contents/MacOS/Cursor")
    assert not re.search(proc.PROC_PROBE_PATTERNS["cursor"], "/System/Library/PrivateFrameworks/CursorUIViewService.xpc/Contents/MacOS/CursorUIViewService")
    assert not re.search(proc.PROC_PROBE_PATTERNS["cursor"], "/Applications/Cursor.app/Contents/Frameworks/Cursor Helper.app/Contents/MacOS/Cursor Helper")
    assert proc.PROC_PROBE_PATTERNS["codex_app"] == "(^|/)Codex\\.app/Contents/MacOS/Codex$"
    assert re.search(proc.PROC_PROBE_PATTERNS["codex_app"], "/Applications/Codex.app/Contents/MacOS/Codex")
    assert not re.search(proc.PROC_PROBE_PATTERNS["codex_app"], "/usr/local/bin/codex")
    assert proc.PROC_PROBE_PATTERNS["cc"] == "(^|/)claude(\\s|$)"
    assert re.search(proc.PROC_PROBE_PATTERNS["cc"], "/opt/homebrew/bin/claude --token redacted")
    assert not re.search(proc.PROC_PROBE_PATTERNS["cc"], "/opt/homebrew/bin/claude-helper")
    argv, _timeout = proc._argv_for_template("proc_probe_ps_etime", socket_name=None, cwd=None, query=None, pid="123")
    assert Path(argv[0]).name == "ps"
    assert argv == ["/usr/bin/ps", "-o", "etime=", "-p", "123"]
