from __future__ import annotations

import json

from server.adapters import sessions_status
from server.adapters.sessions_status import SessionsStatusAdapter
from server.redact import redact_json
from server.registry import SOURCE_DEFINITIONS, connected_adapters

SECRET = "sk-ant-api03-" + "x" * 80
LONG_TEXT = "this text must never leave the session status allowlist " * 200


def _write_session(root, pid: int, payload: dict) -> None:
    (root / f"{pid}.json").write_text(json.dumps(payload), encoding="utf-8")


def test_sessions_status_projects_three_liveness_states(tmp_path):
    _write_session(tmp_path, 100, {"status": "idle", "updatedAt": "2026-07-09T01:00:00Z"})
    _write_session(tmp_path, 101, {"status": "busy", "updatedAt": "2026-07-09T01:01:00Z"})
    _write_session(tmp_path, 102, {"status": "idle", "updatedAt": "2026-07-09T01:02:00Z"})

    result = SessionsStatusAdapter(tmp_path, liveness_checker=lambda pid: pid in {100, 101}).collect()

    assert result.status == "ok"
    assert result.data["items"] == [
        {"pid": 100, "status": "idle", "updatedAt": "2026-07-09T01:00:00Z", "liveness": "alive_idle"},
        {"pid": 101, "status": "busy", "updatedAt": "2026-07-09T01:01:00Z", "liveness": "alive_busy"},
        {"pid": 102, "status": "idle", "updatedAt": "2026-07-09T01:02:00Z", "liveness": "dead_stale"},
    ]
    assert all(set(item) == {"pid", "status", "updatedAt", "liveness"} for item in result.data["items"])


def test_sessions_status_unknown_status_stays_string_and_alive_busy(tmp_path):
    _write_session(tmp_path, 200, {"status": "waiting_for_remote", "updatedAt": "2026-07-09T01:03:00Z"})

    result = SessionsStatusAdapter(tmp_path, liveness_checker=lambda _pid: True).collect()

    assert result.status == "ok"
    assert result.data["items"] == [
        {"pid": 200, "status": "waiting_for_remote", "updatedAt": "2026-07-09T01:03:00Z", "liveness": "alive_busy"}
    ]


def test_sessions_status_bad_json_degrades_without_leaking_paths(tmp_path):
    _write_session(tmp_path, 300, {"status": "idle", "updatedAt": "2026-07-09T01:04:00Z"})
    (tmp_path / "301.json").write_text("{", encoding="utf-8")

    result = SessionsStatusAdapter(tmp_path, liveness_checker=lambda _pid: True).collect()

    assert result.status == "degraded"
    assert result.error_code == "parse_error"
    assert result.partial is True
    assert result.data["count"] == 1
    assert result.data["errors"] == [{"pid": "301", "error_code": "parse_error", "reason": "parse failed: JSONDecodeError"}]
    assert str(tmp_path) not in json.dumps(result.to_dict())


def test_sessions_status_permission_denied_degrades(monkeypatch, tmp_path):
    _write_session(tmp_path, 400, {"status": "idle", "updatedAt": "2026-07-09T01:05:00Z"})

    original = sessions_status.Path.read_text

    def fake_read_text(self, *args, **kwargs):
        if self.name == "400.json":
            raise PermissionError("blocked")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(sessions_status.Path, "read_text", fake_read_text)

    result = SessionsStatusAdapter(tmp_path, liveness_checker=lambda _pid: True).collect()

    assert (result.status, result.error_code, result.partial) == ("degraded", "permission_denied", True)
    assert result.data["items"] == []
    assert result.data["errors"] == [{"pid": "400", "error_code": "permission_denied", "reason": "permission denied"}]


def test_sessions_status_missing_directory_is_error(tmp_path):
    result = SessionsStatusAdapter(tmp_path / "missing").collect()

    assert (result.status, result.error_code) == ("error", "permission_denied")
    assert result.data == {"items": [], "count": 0}


def test_sessions_status_allowlist_blocks_nested_and_secret_fields(tmp_path):
    _write_session(
        tmp_path,
        500,
        {
            "status": "idle",
            "updatedAt": "2026-07-09T01:06:00Z",
            "cwd": "/Users/example/secret/project",
            "title": LONG_TEXT,
            "nested": {"token": SECRET, "object": {"deep": LONG_TEXT}},
            "credential": f"Authorization=Bearer {'y' * 80}",
            "statusObject": {"status": "busy"},
        },
    )

    result = SessionsStatusAdapter(tmp_path, liveness_checker=lambda _pid: True).collect()
    serialized = json.dumps(result.to_dict(), ensure_ascii=False)
    redacted = json.dumps(redact_json(result.to_dict()), ensure_ascii=False)

    assert result.status == "ok"
    assert result.data["items"] == [{"pid": 500, "status": "idle", "updatedAt": "2026-07-09T01:06:00Z", "liveness": "alive_idle"}]
    for forbidden in ["cwd", "title", "nested", "credential", "statusObject", SECRET, LONG_TEXT[:40], "Authorization", "Bearer"]:
        assert forbidden not in serialized
        assert forbidden not in redacted


def test_sessions_status_registered():
    definitions = {source.id: source for source in SOURCE_DEFINITIONS}

    assert definitions["sessions-status"].adapter == "sessions_status"
    assert isinstance(connected_adapters()["sessions-status"], SessionsStatusAdapter)
