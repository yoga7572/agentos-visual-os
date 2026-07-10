from __future__ import annotations

import subprocess

from executor.assets import merge_launchd_observations
from executor.config import ExecutorConfig
from executor.io import read_ndjson_tail
from executor.launchd import LaunchdObserver, probe_launch_agent


def test_launchd_probe_projects_only_allowlisted_runtime_fields(monkeypatch):
    output = """
gui/501/com.demo.agent = {
    state = waiting
    runs = 7
    pid = 4321
    last exit code = 9
    environment variables = {
        API_TOKEN = should-never-be-projected
    }
}
"""

    def fake_run(argv, **_kwargs):
        assert argv == ["launchctl", "print", "gui/501/com.demo.agent"]
        return subprocess.CompletedProcess(argv, 0, stdout=output, stderr="")

    monkeypatch.setattr("executor.launchd.subprocess.run", fake_run)

    result = probe_launch_agent("com.demo.agent", uid=501)

    assert result["runtime_state"] == "waiting"
    assert result["pid"] == 4321
    assert result["runs"] == 7
    assert result["last_exit_code"] == 9
    assert "API_TOKEN" not in str(result)
    assert "should-never-be-projected" not in str(result)


def test_launchd_observer_records_only_state_changes(monkeypatch, tmp_path):
    config = ExecutorConfig(
        data_root=tmp_path / "platform",
        launchd_probe_limit=10,
        launchd_probe_workers=2,
        launchd_probe_timeout_s=0.1,
    )
    observer = LaunchdObserver(config)
    state = {"exit": 0}
    monkeypatch.setattr("executor.launchd.scan_launch_agents", lambda: [{"label": "com.demo.agent"}])

    def fake_probe(label, **_kwargs):
        return {
            "label": label,
            "observed_at": "2026-07-10T00:00:00Z",
            "probe_state": "observed",
            "loaded": True,
            "runtime_state": "waiting",
            "pid": None,
            "last_exit_code": state["exit"],
            "runs": 2,
        }

    monkeypatch.setattr("executor.launchd.probe_launch_agent", fake_probe)

    assert observer.scan_once()["summary"]["changes_recorded"] == 1
    assert observer.scan_once()["summary"]["changes_recorded"] == 0
    state["exit"] = 7
    assert observer.scan_once()["summary"]["changes_recorded"] == 1

    events = read_ndjson_tail(observer.history_path, limit=10)
    assert [event["last_exit_code"] for event in events] == [0, 7]
    assert observer.status()["summary"]["nonzero_exit"] == 1


def test_launchd_observations_make_nonzero_exit_visible():
    rows = [{"label": "com.demo.agent", "state": "declared_health_unknown"}]
    status = {
        "items": {
            "com.demo.agent": {
                "probe_state": "observed",
                "runtime_state": "waiting",
                "last_exit_code": 5,
                "runs": 4,
                "observed_at": "2026-07-10T00:00:00Z",
            }
        }
    }

    merged = merge_launchd_observations(rows, status)

    assert merged[0]["state"] == "exit_nonzero_observed"
    assert merged[0]["last_exit_code"] == 5
    assert merged[0]["runs"] == 4
