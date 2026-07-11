from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from executor.durable import mutate_durable
from executor.io import atomic_write_json, locked, read_json, utc_now


ACTIVE_JOB_STATES = {"running", "paused", "stopping"}
TERMINAL_GOAL_STATES = {"ARCHIVED", "REJECTED", "FAILED", "FILED", "COMPLETED"}


class _ProcBsdInfo(ctypes.Structure):
    _fields_ = [
        ("pbi_flags", ctypes.c_uint32),
        ("pbi_status", ctypes.c_uint32),
        ("pbi_xstatus", ctypes.c_uint32),
        ("pbi_pid", ctypes.c_uint32),
        ("pbi_ppid", ctypes.c_uint32),
        ("pbi_uid", ctypes.c_uint32),
        ("pbi_gid", ctypes.c_uint32),
        ("pbi_ruid", ctypes.c_uint32),
        ("pbi_rgid", ctypes.c_uint32),
        ("pbi_svuid", ctypes.c_uint32),
        ("pbi_svgid", ctypes.c_uint32),
        ("pbi_rfu_1", ctypes.c_uint32),
        ("pbi_comm", ctypes.c_char * 16),
        ("pbi_name", ctypes.c_char * 32),
        ("pbi_nfiles", ctypes.c_uint32),
        ("pbi_pgid", ctypes.c_uint32),
        ("pbi_pjobc", ctypes.c_uint32),
        ("e_tdev", ctypes.c_uint32),
        ("e_tpgid", ctypes.c_uint32),
        ("pbi_nice", ctypes.c_int32),
        ("pbi_start_tvsec", ctypes.c_uint64),
        ("pbi_start_tvusec", ctypes.c_uint64),
    ]


def _darwin_birth_marker(pid: int) -> str | None:
    if sys.platform != "darwin":
        return None
    try:
        libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        proc_pidinfo = libproc.proc_pidinfo
        proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        proc_pidinfo.restype = ctypes.c_int
        info = _ProcBsdInfo()
        size = ctypes.sizeof(info)
        if proc_pidinfo(pid, 3, 0, ctypes.byref(info), size) != size or info.pbi_pid != pid:
            return None
        return f"darwin:{info.pbi_start_tvsec}:{info.pbi_start_tvusec}"
    except (AttributeError, OSError):
        return None


def process_birth_marker(pid: int) -> str | None:
    proc_stat = Path(f"/proc/{pid}/stat")
    try:
        if proc_stat.is_file():
            raw = proc_stat.read_text(encoding="utf-8")
            end = raw.rfind(")")
            fields = raw[end + 2 :].split() if end >= 0 else []
            return f"proc:{fields[19]}" if len(fields) > 19 else None
    except OSError:
        return None
    darwin_marker = _darwin_birth_marker(pid)
    if darwin_marker is not None:
        return darwin_marker
    try:
        completed = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    marker = completed.stdout.strip()
    return f"ps:{marker}" if completed.returncode == 0 and marker else None


def process_identity(pid: int, node_id: str) -> dict[str, Any]:
    try:
        pgid = os.getpgid(pid)
    except OSError:
        pgid = None
    return {
        "pid": pid,
        "pgid": pgid,
        "birth_marker": process_birth_marker(pid),
        "node_id": node_id,
    }


def _parse_age_seconds(value: Any, *, now: datetime | None = None) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    current = now or datetime.now(timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return max(0.0, (current - parsed.astimezone(timezone.utc)).total_seconds())


def _identity_matches(record: dict[str, Any]) -> bool:
    pid = record.get("pid")
    pgid = record.get("pgid")
    marker = record.get("birth_marker")
    if not isinstance(pid, int) or pid <= 0 or not isinstance(pgid, int) or pgid <= 0 or not isinstance(marker, str):
        return False
    try:
        os.kill(pid, 0)
        if os.getpgid(pid) != pgid or pgid != pid:
            return False
    except OSError:
        return False
    return process_birth_marker(pid) == marker


class ProcessReaper:
    def __init__(self, config: Any, store: Any, jobs: Any) -> None:
        self.config = config
        self.store = store
        self.jobs = jobs
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._mutex = threading.RLock()
        self._last_status: dict[str, Any] = {
            "enabled": bool(config.reaper_enabled),
            "running": False,
            "last_scan_at": None,
            "last_results": [],
        }

    def start(self) -> None:
        if not self.config.reaper_enabled:
            return
        with self._mutex:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self.scan_once(startup=True)
            self._thread = threading.Thread(target=self._loop, daemon=True, name="agentos-process-reaper")
            self._thread.start()
            self._last_status["running"] = True
            atomic_write_json(self.config.data_root / "runtime" / "reaper-status.json", self._last_status)

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(1.0, float(self.config.reaper_interval_s) + 1.0))
        with self._mutex:
            self._thread = None
            self._last_status["running"] = False

    def _loop(self) -> None:
        with self._mutex:
            self._last_status["running"] = True
        while not self._stop.wait(float(self.config.reaper_interval_s)):
            self.scan_once(startup=False)

    def status(self) -> dict[str, Any]:
        with self._mutex:
            return dict(self._last_status)

    def _persist_status(self, results: list[dict[str, Any]]) -> None:
        status = {
            "enabled": bool(self.config.reaper_enabled),
            "running": bool(self._thread and self._thread.is_alive()),
            "last_scan_at": utc_now(),
            "last_results": results[-50:],
        }
        with self._mutex:
            self._last_status = status
        atomic_write_json(self.config.data_root / "runtime" / "reaper-status.json", status)

    def _reason(self, job: dict[str, Any], durable: dict[str, Any] | None, *, startup: bool) -> str | None:
        owner = job.get("executor_pid")
        if isinstance(owner, int) and owner != os.getpid() and not self._owner_alive(job):
            return "sidecar_restart_orphan"
        if job.get("state") == "paused":
            age = _parse_age_seconds(job.get("paused_at") or job.get("updated_at"))
            if age is not None and age >= float(self.config.reaper_pause_ttl_s):
                return "pause_ttl_exceeded"
        if isinstance(durable, dict) and durable.get("state") == "running":
            age = _parse_age_seconds(durable.get("heartbeat_at"))
            if age is not None and age >= float(self.config.reaper_heartbeat_ttl_s):
                return "heartbeat_ttl_exceeded"
        return None

    def _owner_alive(self, job: dict[str, Any]) -> bool:
        owner = job.get("executor_pid")
        marker = job.get("executor_birth_marker")
        if not isinstance(owner, int) or owner <= 0 or not isinstance(marker, str) or not marker:
            return False
        return process_birth_marker(owner) == marker

    def _collect_direct_children(self, pids: list[int]) -> list[int]:
        deadline = time.monotonic() + max(0.1, min(float(self.config.reaper_term_grace_s), 1.0))
        pending = set(pids)
        while pending:
            for pid in tuple(pending):
                try:
                    waited, _status = os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    # Another owner already collected it, or the ledger was not a direct child.
                    pending.discard(pid)
                    continue
                except OSError:
                    pending.discard(pid)
                    continue
                if waited == pid:
                    pending.discard(pid)
            if not pending or time.monotonic() >= deadline:
                break
            time.sleep(0.01)
        return sorted(pending)

    def _terminate_records(
        self,
        records: list[dict[str, Any]],
        *,
        collect_direct_children: bool,
    ) -> tuple[list[int], list[int], list[int]]:
        verified = [record for record in records if _identity_matches(record)]
        unverified = [record.get("pid") for record in records if record not in verified and isinstance(record.get("pid"), int)]
        for record in verified:
            try:
                os.killpg(record["pgid"], signal.SIGCONT)
                os.killpg(record["pgid"], signal.SIGTERM)
            except OSError:
                continue
        if verified and float(self.config.reaper_term_grace_s) > 0:
            time.sleep(float(self.config.reaper_term_grace_s))
        for record in verified:
            try:
                os.kill(record["pid"], 0)
                os.killpg(record["pgid"], signal.SIGKILL)
            except OSError:
                continue
        collect_pending = self._collect_direct_children([record["pid"] for record in verified]) if collect_direct_children else []
        terminated = [record["pid"] for record in verified if record["pid"] not in collect_pending]
        return terminated, unverified, collect_pending

    def _finalize_durable(self, goal_id: str, *, reason: str, pid_dead: bool) -> None:
        try:
            goal = self.store.get(goal_id)
            run_root = self.store.goal_dir(goal_id) / "runs" / goal["runTag"]
            durable_path = run_root / "_durable.json"
            durable = read_json(durable_path) if durable_path.exists() else None
            if isinstance(durable, dict):
                statuses = durable.get("node_status") if isinstance(durable.get("node_status"), dict) else {}
                for node_id, status in list(statuses.items()):
                    if status == "running":
                        statuses[node_id] = "pending"
                mutate_durable(
                    run_root,
                    {
                        "state": "crashed" if pid_dead else "running",
                        "health": "pid_dead" if pid_dead else "ok",
                        "current_nodes": [],
                        "node_status": statuses,
                        "heartbeat_at": utc_now(),
                        "last_error": {"at": utc_now(), "class": reason, "node_id": None},
                        "next_action": {
                            "kind": "inspect_crash" if pid_dead else "resume_workflow",
                            "reason": reason,
                            "command_hint": "",
                        },
                    },
                    writer="reaper",
                )
            if goal.get("state") not in TERMINAL_GOAL_STATES:
                self.store.set_state(
                    goal_id,
                    "CRASHED" if pid_dead else "STOPPED",
                    actor="system",
                    action="reaper.job_finalized",
                    result="error" if pid_dead else "ok",
                    details={"reason": reason},
                    force=True,
                )
        except (OSError, ValueError, KeyError):
            return

    def scan_once(self, *, startup: bool = False) -> list[dict[str, Any]]:
        if not self.config.reaper_enabled:
            return []
        results: list[dict[str, Any]] = []
        for job_path in sorted(self.config.data_root.glob("goals/*/codex-job.json")):
            goal_id = job_path.parent.name
            try:
                job = read_json(job_path)
                goal_id = str(job.get("goal_id", ""))
                if job.get("state") not in ACTIVE_JOB_STATES or not goal_id:
                    continue
                goal = self.store.get(goal_id)
                run_root = self.store.goal_dir(goal_id) / "runs" / goal["runTag"]
                durable_path = run_root / "_durable.json"
                durable = read_json(durable_path) if durable_path.exists() else None
                records = job.get("processes") if isinstance(job.get("processes"), list) else []
                alive_records = []
                for record in records:
                    if not isinstance(record, dict) or not isinstance(record.get("pid"), int):
                        continue
                    try:
                        os.kill(record["pid"], 0)
                        alive_records.append(record)
                    except OSError:
                        continue
                if not alive_records:
                    owned = self.jobs.status(goal_id)
                    external_owner = job.get("executor_pid") != os.getpid() and self._owner_alive(job)
                    if (owned and owned.get("alive") and job.get("executor_pid") == os.getpid()) or external_owner:
                        # A live worker can be between DAG nodes and legitimately have no child yet.
                        continue
                    with locked(job_path.parent / ".job.lock"):
                        current = read_json(job_path)
                        current.update({"state": "exited", "ended_at": utc_now(), "outcome": "pid_dead", "pids": [], "processes": [], "active_nodes": []})
                        atomic_write_json(job_path, current)
                    self._finalize_durable(goal_id, reason="pid_dead", pid_dead=True)
                    results.append({"goal_id": goal_id, "action": "finalized", "reason": "pid_dead"})
                    continue
                owned = self.jobs.status(goal_id)
                external_owner = job.get("executor_pid") != os.getpid() and self._owner_alive(job)
                reason = self._reason(job, durable, startup=startup)
                if reason is None and not (owned and owned.get("alive")) and not external_owner:
                    reason = "orphaned_job_ledger"
                if reason is None:
                    continue
                if owned and owned.get("alive"):
                    try:
                        self.store.set_state(goal_id, "STOP_REQUESTED", actor="system", action="reaper.stop_requested", details={"reason": reason}, force=True)
                    except ValueError:
                        pass
                    acted = self.jobs.control(goal_id, "stop")
                    results.append({"goal_id": goal_id, "action": "stop_requested", "reason": reason, "acted": acted})
                    continue
                terminated, unverified, collect_pending = self._terminate_records(
                    alive_records,
                    collect_direct_children=job.get("executor_pid") == os.getpid(),
                )
                if collect_pending:
                    with locked(job_path.parent / ".job.lock"):
                        current = read_json(job_path)
                        current.update(
                            {
                                "state": "stopping",
                                "pids": collect_pending,
                                "processes": [record for record in alive_records if record.get("pid") in collect_pending],
                                "active_nodes": [],
                                "updated_at": utc_now(),
                            }
                        )
                        atomic_write_json(job_path, current)
                    results.append(
                        {
                            "goal_id": goal_id,
                            "action": "collection_pending",
                            "reason": reason,
                            "terminated_pids": terminated,
                            "pending_pids": collect_pending,
                        }
                    )
                    continue
                outcome = "reaped" if terminated and not unverified else "identity_unverified" if unverified else "pid_dead"
                with locked(job_path.parent / ".job.lock"):
                    current = read_json(job_path)
                    current.update(
                        {
                            "state": "reaped" if outcome == "reaped" else "quarantined",
                            "ended_at": utc_now(),
                            "outcome": outcome,
                            "reap_reason": reason,
                            "pids": unverified,
                            "processes": [record for record in alive_records if record.get("pid") in unverified],
                            "active_nodes": [],
                        }
                    )
                    atomic_write_json(job_path, current)
                self._finalize_durable(goal_id, reason=reason if outcome == "reaped" else "orphan_identity_unverified", pid_dead=outcome != "reaped")
                self.store.record_event(
                    goal_id,
                    actor="system",
                    action="reaper.orphan_processed",
                    result="ok" if outcome == "reaped" else "blocked",
                    details={"reason": reason, "outcome": outcome, "terminated_pids": terminated, "unverified_pids": unverified},
                )
                results.append({"goal_id": goal_id, "action": outcome, "reason": reason, "terminated_pids": terminated, "unverified_pids": unverified})
            except (OSError, ValueError, KeyError) as exc:
                results.append({"goal_id": goal_id, "action": "scan_error", "error_class": exc.__class__.__name__})
        self._persist_status(results)
        return results
