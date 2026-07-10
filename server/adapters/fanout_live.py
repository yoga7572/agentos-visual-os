from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

from server.contracts import SourceResult
from server.redact import redact_string

DEFAULT_CLAUDE_PROJECTS_ROOT = Path.home() / ".claude" / "projects"
ACTIVE_WINDOW_SECONDS = 600
GROWING_WINDOW_SECONDS = 60
MAX_ACTIVE_SESSIONS = 20
MAX_SESSION_FILES = 50
TAIL_BYTES = 64 * 1024
HASH_HEX_CHARS = 24
TIMESTAMP_KEYS = ("timestamp", "created_at", "createdAt", "time", "datetime")


def _short_hash(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()[:HASH_HEX_CHARS]


def _session_id(path: Path) -> str:
    return redact_string(path.stem[:12])


def _project_title(path: Path) -> str:
    return redact_string(path.name[:200])


def _safe_name(value: str) -> str:
    return redact_string(value[:160])


def _timestamp(row: dict[str, Any]) -> str | None:
    for key in TIMESTAMP_KEYS:
        value = row.get(key)
        if isinstance(value, str) and value:
            return redact_string(value[:120])
    return None


def _tail_lines(path: Path) -> list[str]:
    size = path.stat().st_size
    with path.open("rb") as handle:
        if size > TAIL_BYTES:
            handle.seek(size - TAIL_BYTES)
        return handle.read().decode("utf-8", errors="replace").splitlines()


def _read_tail_projection(path: Path) -> tuple[str | None, int]:
    last_ts: str | None = None
    result_lines = 0
    for line in _tail_lines(path):
        if not line.strip():
            continue
        try:
            loaded = json.loads(line)
        except json.JSONDecodeError:
            result_lines += line.lower().count('"result"') + line.lower().count("result_lines")
            continue
        if not isinstance(loaded, dict):
            continue
        ts = _timestamp(loaded)
        if ts:
            last_ts = ts
        event_type = str(loaded.get("type") or loaded.get("event") or "")
        if "result" in event_type.lower() or "result" in loaded:
            result_lines += 1
    return last_ts, result_lines


class FanoutLiveAdapter:
    id = "fanout-live"
    interval = 10

    def __init__(self, root: str | Path = DEFAULT_CLAUDE_PROJECTS_ROOT) -> None:
        self.root = Path(root).expanduser()
        self._file_state: dict[str, dict[str, Any]] = {}

    def collect(self) -> SourceResult:
        if not self.root.exists() or not self.root.is_dir():
            return SourceResult(
                status="error",
                error_code="permission_denied",
                reason=f"claude projects root not readable: {self.root}",
                data={"items": [], "count": 0},
            )

        now = time.time()
        errors: list[dict[str, str]] = []
        items: list[dict[str, Any]] = []
        disappeared_count = 0
        active_sessions = self._active_sessions(now, errors)
        live_keys: set[str] = set()

        for session_path, session_stat in active_sessions:
            project_dir = session_path.parent
            fanout_files = self._fanout_files(session_path, errors)
            agents: list[dict[str, Any]] = []
            workflows: list[dict[str, Any]] = []
            for path in fanout_files[:MAX_SESSION_FILES]:
                key = str(path.resolve(strict=False))
                live_keys.add(key)
                try:
                    stat = path.stat()
                    last_ts, result_lines = _read_tail_projection(path)
                except FileNotFoundError:
                    disappeared_count += 1
                    self._file_state.pop(key, None)
                    continue
                except PermissionError:
                    errors.append({"file": _short_hash(key.encode("utf-8"))[:16], "reason": "permission denied"})
                    continue
                except OSError as exc:
                    errors.append({"file": _short_hash(key.encode("utf-8"))[:16], "reason": f"read failed: {exc.__class__.__name__}"})
                    continue
                previous = self._file_state.get(key)
                grew_recently = previous is not None and int(stat.st_size) > int(previous.get("size", 0)) and now - float(previous.get("seen_at", now)) <= GROWING_WINDOW_SECONDS
                growing = grew_recently or now - float(stat.st_mtime) <= GROWING_WINDOW_SECONDS
                self._file_state[key] = {"size": int(stat.st_size), "mtime": float(stat.st_mtime), "seen_at": now}
                if path.parent.name == "subagents":
                    agents.append({"label_or_id": _safe_name(path.stem), "growing": growing, "last_ts": last_ts})
                else:
                    name = path.parent.name if path.parent.parent.name == "workflows" else path.stem
                    workflows.append({"name": _safe_name(name), "result_lines": result_lines})

            items.append(
                {
                    "session_id": _session_id(session_path),
                    "project": _project_title(project_dir),
                    "agents": agents,
                    "workflows": workflows,
                    "fanout_file_count": len(fanout_files[:MAX_SESSION_FILES]),
                    "mtime": float(session_stat.st_mtime),
                }
            )

        for key in list(self._file_state):
            if key not in live_keys:
                self._file_state.pop(key, None)
                disappeared_count += 1

        data = {
            "items": items,
            "count": len(items),
            "active_session_count": len(active_sessions),
            "disappeared_count": disappeared_count,
            "max_session_files": MAX_SESSION_FILES,
            "tail_bytes": TAIL_BYTES,
        }
        if errors:
            data["errors"] = errors
            return SourceResult(status="degraded", error_code="parse_error", reason="fanout live collected with skipped files", partial=True, data=data)
        if not items:
            return SourceResult.empty("no active Claude Code fanout sessions discovered", data=data)
        return SourceResult(status="ok", reason="fanout live collected", data=data)

    def _active_sessions(self, now: float, errors: list[dict[str, str]]) -> list[tuple[Path, os.stat_result]]:
        rows: list[tuple[Path, os.stat_result]] = []
        try:
            projects = [path for path in self.root.iterdir() if path.is_dir()]
        except PermissionError:
            raise
        except OSError as exc:
            raise PermissionError(exc) from exc
        for project in projects:
            try:
                children = sorted(project.glob("*.jsonl"), key=lambda path: path.name)
            except OSError as exc:
                errors.append({"project": _project_title(project), "reason": f"glob failed: {exc.__class__.__name__}"})
                continue
            for path in children:
                try:
                    stat = path.stat()
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    errors.append({"session": _session_id(path), "reason": f"stat failed: {exc.__class__.__name__}"})
                    continue
                if now - float(stat.st_mtime) <= ACTIVE_WINDOW_SECONDS:
                    rows.append((path, stat))
        rows.sort(key=lambda item: item[1].st_mtime, reverse=True)
        return rows[:MAX_ACTIVE_SESSIONS]

    def _fanout_files(self, session_path: Path, errors: list[dict[str, str]]) -> list[Path]:
        files: list[Path] = []
        project_dir = session_path.parent
        session_dir = project_dir / session_path.stem
        scan_roots = [session_dir] if session_dir.is_dir() else [project_dir]
        if project_dir not in scan_roots:
            scan_roots.append(project_dir)
        seen: set[str] = set()
        for root in scan_roots:
            try:
                for path in (root / "subagents").glob("agent-*.jsonl"):
                    if path.is_file():
                        key = str(path.resolve(strict=False))
                        if key not in seen:
                            seen.add(key)
                            files.append(path)
            except OSError as exc:
                errors.append({"project": _project_title(project_dir), "reason": f"subagents scan failed: {exc.__class__.__name__}"})
            workflows = root / "workflows"
            if not workflows.is_dir():
                continue
            try:
                for dirpath, dirnames, filenames in os.walk(workflows):
                    dirnames[:] = [name for name in dirnames if not name.startswith(".")]
                    base = Path(dirpath)
                    for filename in filenames:
                        lower = filename.lower()
                        is_journal = "journal" in lower or lower.startswith("wf_")
                        if is_journal and lower.endswith((".json", ".jsonl", ".log", ".ndjson")):
                            path = base / filename
                            key = str(path.resolve(strict=False))
                            if key not in seen:
                                seen.add(key)
                                files.append(path)
            except OSError as exc:
                errors.append({"project": _project_title(project_dir), "reason": f"workflows scan failed: {exc.__class__.__name__}"})
        files.sort(key=lambda path: path.stat().st_mtime if path.exists() else 0, reverse=True)
        return files[:MAX_SESSION_FILES]
