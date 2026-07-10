from __future__ import annotations

import math
import os
import re
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from executor.assets import SAFE_NAME_RE, scan_launch_agents
from executor.io import append_ndjson, atomic_write_json, read_json, utc_now


FIELD_PATTERNS = {
    "state": re.compile(r"^\s*state\s*=\s*(.+?)\s*$", re.MULTILINE),
    "pid": re.compile(r"^\s*pid\s*=\s*(\d+)\s*$", re.MULTILINE),
    "last_exit_code": re.compile(r"^\s*last exit code\s*=\s*(-?\d+)\s*$", re.MULTILINE),
    "runs": re.compile(r"^\s*runs\s*=\s*(\d+)\s*$", re.MULTILINE),
}
MAX_CAPTURE_CHARS = 1024 * 1024
MAX_HISTORY_BYTES = 8 * 1024 * 1024


def _int_match(text: str, field: str) -> int | None:
    match = FIELD_PATTERNS[field].search(text)
    return int(match.group(1)) if match else None


def probe_launch_agent(label: str, *, timeout_s: float = 1.0, uid: int | None = None) -> dict[str, Any]:
    observed_at = utc_now()
    if not SAFE_NAME_RE.fullmatch(label) or "/" in label or ":" in label:
        return {"label": label, "observed_at": observed_at, "probe_state": "invalid_label", "loaded": None}
    domain = f"gui/{os.getuid() if uid is None else uid}/{label}"
    try:
        completed = subprocess.run(
            ["launchctl", "print", domain],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=max(0.1, float(timeout_s)),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"label": label, "observed_at": observed_at, "probe_state": "timeout", "loaded": None}
    except OSError:
        return {"label": label, "observed_at": observed_at, "probe_state": "unavailable", "loaded": None}
    if completed.returncode != 0:
        return {
            "label": label,
            "observed_at": observed_at,
            "probe_state": "not_loaded",
            "loaded": False,
            "launchctl_return_code": completed.returncode,
        }
    text = completed.stdout[:MAX_CAPTURE_CHARS]
    state_match = FIELD_PATTERNS["state"].search(text)
    return {
        "label": label,
        "observed_at": observed_at,
        "probe_state": "observed",
        "loaded": True,
        "runtime_state": state_match.group(1)[:80] if state_match else "loaded_state_unknown",
        "pid": _int_match(text, "pid"),
        "last_exit_code": _int_match(text, "last_exit_code"),
        "runs": _int_match(text, "runs"),
        "launchctl_return_code": completed.returncode,
    }


def _fingerprint(item: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(item.get(key) for key in ("probe_state", "loaded", "runtime_state", "pid", "last_exit_code", "runs"))


class LaunchdObserver:
    def __init__(self, config: Any) -> None:
        self.config = config
        self.status_path = config.data_root / "runtime" / "launchd-status.json"
        self.history_path = config.data_root / "runtime" / "launchd-history.ndjson"
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._mutex = threading.RLock()
        self._status: dict[str, Any] = {
            "enabled": bool(config.launchd_observer_enabled),
            "running": False,
            "last_scan_at": None,
            "summary": {"declared": 0, "observed": 0, "nonzero_exit": 0, "changes_recorded": 0},
            "items": {},
        }
        try:
            previous = read_json(self.status_path)
            if isinstance(previous, dict) and isinstance(previous.get("items"), dict):
                self._status = previous
                self._status["running"] = False
        except (OSError, ValueError):
            pass

    def start(self) -> None:
        if not self.config.launchd_observer_enabled:
            return
        with self._mutex:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, daemon=True, name="agentos-launchd-observer")
            self._thread.start()
            self._status["running"] = True

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            workers = max(1, min(int(self.config.launchd_probe_workers), 16))
            batches = math.ceil(max(1, int(self.config.launchd_probe_limit)) / workers)
            thread.join(timeout=max(2.0, batches * max(0.1, float(self.config.launchd_probe_timeout_s)) + 2.0))
        with self._mutex:
            self._thread = None
            self._status["running"] = False

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.scan_once()
            except (OSError, ValueError, RuntimeError) as exc:
                with self._mutex:
                    self._status["last_scan_at"] = utc_now()
                    self._status["last_error"] = exc.__class__.__name__
            if self._stop.wait(max(1.0, float(self.config.launchd_observer_interval_s))):
                break

    def status(self) -> dict[str, Any]:
        with self._mutex:
            return {
                "enabled": self._status.get("enabled"),
                "running": self._status.get("running"),
                "last_scan_at": self._status.get("last_scan_at"),
                "summary": dict(self._status.get("summary") or {}),
            }

    def _append_changes(self, changes: list[dict[str, Any]]) -> None:
        if not changes:
            return
        try:
            if self.history_path.exists() and self.history_path.stat().st_size >= MAX_HISTORY_BYTES:
                archive = self.history_path.with_name("launchd-history.1.ndjson")
                if self.history_path.is_symlink() or archive.is_symlink():
                    raise ValueError("launchd history cannot be a symlink")
                os.replace(self.history_path, archive)
        except OSError:
            pass
        for item in changes:
            append_ndjson(self.history_path, item)

    def scan_once(self) -> dict[str, Any]:
        rows = scan_launch_agents()[: max(0, int(self.config.launchd_probe_limit))]
        labels = [str(row.get("label")) for row in rows if isinstance(row.get("label"), str)]
        observations: dict[str, dict[str, Any]] = {}
        workers = max(1, min(int(self.config.launchd_probe_workers), 16, len(labels) or 1))
        if labels:
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="agentos-launchd-probe") as pool:
                futures = {
                    pool.submit(probe_launch_agent, label, timeout_s=self.config.launchd_probe_timeout_s): label
                    for label in labels
                }
                for future in as_completed(futures):
                    label = futures[future]
                    try:
                        observations[label] = future.result()
                    except (OSError, ValueError):
                        observations[label] = {"label": label, "observed_at": utc_now(), "probe_state": "unavailable", "loaded": None}
        with self._mutex:
            previous_items = self._status.get("items") if isinstance(self._status.get("items"), dict) else {}
        changes = []
        for label, item in observations.items():
            previous = previous_items.get(label)
            if not isinstance(previous, dict) or _fingerprint(previous) != _fingerprint(item):
                changes.append({"schema_version": "agentos.launchd-history.v1", "event": "runtime_state_changed", **item})
        self._append_changes(changes)
        summary = {
            "declared": len(rows),
            "observed": sum(1 for item in observations.values() if item.get("probe_state") == "observed"),
            "nonzero_exit": sum(1 for item in observations.values() if isinstance(item.get("last_exit_code"), int) and item["last_exit_code"] != 0),
            "changes_recorded": len(changes),
        }
        status = {
            "schema_version": "agentos.launchd-status.v1",
            "enabled": bool(self.config.launchd_observer_enabled),
            "running": bool(self._thread and self._thread.is_alive()),
            "last_scan_at": utc_now(),
            "summary": summary,
            "items": observations,
        }
        atomic_write_json(self.status_path, status)
        with self._mutex:
            self._status = status
        return status
