from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from executor.config import ExecutorConfig
from executor.io import atomic_write_json, read_json, utc_now
from executor.reaper import process_birth_marker, process_identity
from executor.service import ExecutorService


ENGINE_ROOT = Path.home() / "agentos-engine"


def _service(tmp_path: Path) -> tuple[ExecutorService, Path]:
    project = tmp_path / "project"
    project.mkdir()
    config = ExecutorConfig(
        data_root=tmp_path / "platform",
        agentos_root=ENGINE_ROOT,
        allowed_project_roots=(tmp_path,),
        reaper_interval_s=60,
        reaper_pause_ttl_s=0,
        reaper_heartbeat_ttl_s=180,
        reaper_term_grace_s=0.05,
        memory_root=tmp_path / "memory",
    )
    return ExecutorService(config), project


def _ledger(service: ExecutorService, project: Path) -> tuple[str, Path, Path]:
    created = service.store.create("调研本地 reaper 行为并复核", project)
    goal_id = created["goal_id"]
    goal_dir = service.store.goal_dir(goal_id)
    run_root = goal_dir / "runs" / created["runTag"]
    run_root.mkdir(parents=True, exist_ok=True)
    atomic_write_json(
        run_root / "_durable.json",
        {
            "schema_version": "agentos.durable.v1",
            "plan_id": f"plan-{goal_id}",
            "runTag": created["runTag"],
            "runRoot": str(run_root),
            "artifacts_dir": str(goal_dir / "runs"),
            "plan_path": str(goal_dir / "plan.json"),
            "plan_sha256": "a" * 64,
            "compiler_path": str(ENGINE_ROOT / "plan-compile.js"),
            "compiler_sha256": "b" * 64,
            "compiled_path": str(run_root / "_compiled.js"),
            "compiled_sha256": "c" * 64,
            "generation": 1,
            "workflow_run_id": None,
            "state": "running",
            "health": "ok",
            "pause_kind": None,
            "pid": os.getpid(),
            "host": "test-host",
            "started_at": utc_now(),
            "updated_at": utc_now(),
            "heartbeat_at": utc_now(),
            "heartbeat_ttl_s": 180,
            "current_layer": 0,
            "node_status": {"root": "running"},
            "current_nodes": ["root"],
            "last_completed_layer": -1,
            "artifacts": {},
            "pending_gates": [],
            "paused_envelope_path": None,
            "last_error": None,
            "last_return_envelope": {},
            "next_action": {"kind": "resume_workflow", "reason": "test run active", "command_hint": ""},
        },
    )
    service.store.set_state(goal_id, "RUNNING", actor="system", action="fixture.running", force=True)
    return goal_id, goal_dir, run_root


def _sleep_process() -> subprocess.Popen[bytes]:
    return subprocess.Popen(["sleep", "30"], start_new_session=True)


def _term_ignoring_process() -> subprocess.Popen[bytes]:
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); time.sleep(30)",
        ],
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    assert process.stdout is not None
    assert process.stdout.readline() == b"ready\n"
    return process


def _write_job(goal_id: str, goal_dir: Path, process: subprocess.Popen[bytes], *, owner: int, state: str = "running") -> None:
    identity = process_identity(process.pid, "root")
    atomic_write_json(
        goal_dir / "codex-job.json",
        {
            "schema_version": "agentos.codex-job.v2",
            "goal_id": goal_id,
            "channel": "codex",
            "state": state,
            "executor_pid": owner,
            "pids": [process.pid],
            "processes": [identity],
            "active_nodes": ["root"],
            "paused_at": "2000-01-01T00:00:00Z" if state == "paused" else None,
            "updated_at": utc_now(),
        },
    )


def _cleanup(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        try:
            os.killpg(process.pid, 15)
        except OSError:
            pass
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, 9)
        except OSError:
            pass
        process.wait(timeout=2)


def test_reaper_recovers_sidecar_restart_orphan_process_group(tmp_path):
    service, project = _service(tmp_path)
    goal_id, goal_dir, run_root = _ledger(service, project)
    process = _sleep_process()
    try:
        _write_job(goal_id, goal_dir, process, owner=os.getpid() + 100000)

        results = service.reaper.scan_once(startup=True)
        process.wait(timeout=2)

        assert results[0]["action"] == "reaped"
        assert results[0]["reason"] == "sidecar_restart_orphan"
        assert read_json(goal_dir / "codex-job.json")["state"] == "reaped"
        assert service.store.get(goal_id)["state"] == "STOPPED"
        durable = read_json(run_root / "_durable.json")
        assert durable["health"] == "ok"
        assert durable["node_status"]["root"] == "pending"
    finally:
        _cleanup(process)


def test_reaper_keeps_job_owned_by_live_external_cli(tmp_path):
    service, project = _service(tmp_path)
    goal_id, goal_dir, _run_root = _ledger(service, project)
    manager = _sleep_process()
    worker = _sleep_process()
    try:
        _write_job(goal_id, goal_dir, worker, owner=manager.pid)
        job = read_json(goal_dir / "codex-job.json")
        job["executor_birth_marker"] = process_birth_marker(manager.pid)
        atomic_write_json(goal_dir / "codex-job.json", job)

        assert service.reaper.scan_once() == []
        assert manager.poll() is None
        assert worker.poll() is None
        assert read_json(goal_dir / "codex-job.json")["state"] == "running"
    finally:
        _cleanup(worker)
        _cleanup(manager)


def test_reaper_quarantines_identity_mismatch_without_killing(tmp_path):
    service, project = _service(tmp_path)
    goal_id, goal_dir, _run_root = _ledger(service, project)
    process = _sleep_process()
    try:
        _write_job(goal_id, goal_dir, process, owner=os.getpid() + 100000)
        job = read_json(goal_dir / "codex-job.json")
        job["processes"][0]["birth_marker"] = "tampered-birth-marker"
        atomic_write_json(goal_dir / "codex-job.json", job)

        results = service.reaper.scan_once(startup=True)

        assert results[0]["action"] == "identity_unverified"
        assert process.poll() is None
        assert read_json(goal_dir / "codex-job.json")["state"] == "quarantined"
        assert service.store.get(goal_id)["state"] == "CRASHED"
    finally:
        _cleanup(process)


def test_reaper_continues_and_terminates_expired_sigstop(tmp_path):
    service, project = _service(tmp_path)
    goal_id, goal_dir, _run_root = _ledger(service, project)
    process = _sleep_process()
    try:
        _write_job(goal_id, goal_dir, process, owner=os.getpid(), state="paused")
        os.killpg(process.pid, signal.SIGSTOP)

        results = service.reaper.scan_once()
        process.wait(timeout=2)

        assert results[0]["action"] == "reaped"
        assert results[0]["reason"] == "pause_ttl_exceeded"
        assert service.store.get(goal_id)["state"] == "STOPPED"
    finally:
        _cleanup(process)


def test_reaper_collects_direct_child_without_caller_wait(tmp_path):
    service, project = _service(tmp_path)
    goal_id, goal_dir, _run_root = _ledger(service, project)
    process = _term_ignoring_process()
    collected = False
    try:
        _write_job(goal_id, goal_dir, process, owner=os.getpid(), state="paused")

        results = service.reaper.scan_once()

        assert results[0]["action"] == "reaped"
        state = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(process.pid)],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        assert "Z" not in state
        with pytest.raises(ChildProcessError):
            os.waitpid(process.pid, os.WNOHANG)
        collected = True
    finally:
        if collected:
            # The reaper owns waitpid in this path; keep Popen.__del__ from polling it again.
            process.returncode = -signal.SIGKILL
        else:
            _cleanup(process)
        if process.stdout is not None:
            process.stdout.close()


def test_reaper_terminates_stale_heartbeat_with_live_pid(tmp_path):
    service, project = _service(tmp_path)
    goal_id, goal_dir, run_root = _ledger(service, project)
    process = _sleep_process()
    try:
        _write_job(goal_id, goal_dir, process, owner=os.getpid())
        durable = read_json(run_root / "_durable.json")
        durable["heartbeat_at"] = "2000-01-01T00:00:00Z"
        atomic_write_json(run_root / "_durable.json", durable)

        results = service.reaper.scan_once()
        process.wait(timeout=2)

        assert results[0]["action"] == "reaped"
        assert results[0]["reason"] == "heartbeat_ttl_exceeded"
        assert service.store.get(goal_id)["state"] == "STOPPED"
    finally:
        _cleanup(process)


def test_reaper_keeps_fresh_manager_owned_process(tmp_path):
    service, project = _service(tmp_path)
    goal_id, goal_dir, _run_root = _ledger(service, project)
    process = _sleep_process()

    class OwnedJobs:
        def status(self, _goal_id):
            return {"alive": True}

        def control(self, _goal_id, _action):
            raise AssertionError("fresh process must not be controlled")

    try:
        _write_job(goal_id, goal_dir, process, owner=os.getpid())
        service.reaper.jobs = OwnedJobs()

        assert service.reaper.scan_once() == []
        assert process.poll() is None
        assert read_json(goal_dir / "codex-job.json")["state"] == "running"
    finally:
        _cleanup(process)


def test_reaper_finalizes_dead_pid_and_never_signals_reused_identity(tmp_path):
    service, project = _service(tmp_path)
    goal_id, goal_dir, _run_root = _ledger(service, project)
    process = subprocess.Popen(["true"], start_new_session=True)
    identity = process_identity(process.pid, "root")
    process.wait(timeout=2)
    atomic_write_json(
        goal_dir / "codex-job.json",
        {
            "schema_version": "agentos.codex-job.v2",
            "goal_id": goal_id,
            "state": "running",
            "executor_pid": os.getpid() + 100000,
            "pids": [identity["pid"]],
            "processes": [identity],
            "active_nodes": ["root"],
        },
    )

    results = service.reaper.scan_once(startup=True)

    assert results == [{"goal_id": goal_id, "action": "finalized", "reason": "pid_dead"}]
    assert read_json(goal_dir / "codex-job.json")["outcome"] == "pid_dead"
    assert service.store.get(goal_id)["state"] == "CRASHED"


def test_reaper_startup_and_shutdown_do_not_deadlock(tmp_path):
    service, _project = _service(tmp_path)

    service.start_background()
    try:
        assert service.reaper.status()["running"] is True
        assert (service.config.data_root / "runtime" / "reaper-status.json").is_file()
    finally:
        service.stop_background()
    assert service.reaper.status()["running"] is False


def test_reaper_surfaces_corrupt_job_ledger_in_status(tmp_path):
    service, project = _service(tmp_path)
    goal_id, goal_dir, _run_root = _ledger(service, project)
    (goal_dir / "codex-job.json").write_text("{not-json", encoding="utf-8")

    results = service.reaper.scan_once()

    assert results == [{"goal_id": goal_id, "action": "scan_error", "error_class": "JSONDecodeError"}]
    assert service.reaper.status()["last_results"] == results
