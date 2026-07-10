from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

from server.capability_pulse import CapabilityPulse
from server.contracts import SourceResult
from server.redact import redact_string

DEFAULT_CLAUDE_PROJECTS_ROOT = Path.home() / ".claude" / "projects"
DEFAULT_INDEX_PATH = Path(__file__).resolve().parents[2] / "var" / "index" / "cc_live.json"
ACTIVE_WINDOW_SECONDS = 600
WAITING_STALL_SECONDS = 60
MAX_ACTIVE_FILES = 20
MAX_TAIL_LINES = 200
HASH_HEX_CHARS = 24
TIMESTAMP_KEYS = ("timestamp", "created_at", "createdAt", "time", "datetime")


def _short_hash(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()[:HASH_HEX_CHARS]


def _file_id(project_name: str, filename: str) -> str:
    return "cc_" + _short_hash(f"{project_name}/{filename}".encode("utf-8"))[:16]


def _session_short_id(path: Path) -> str:
    return redact_string(path.stem[:12])


def _project_title(project_name: str) -> str:
    return redact_string(project_name[:200])


def _timestamp(row: dict[str, Any]) -> str | None:
    for key in TIMESTAMP_KEYS:
        value = row.get(key)
        if isinstance(value, str) and value:
            return redact_string(value[:120])
    message = row.get("message")
    if isinstance(message, dict):
        for key in TIMESTAMP_KEYS:
            value = message.get(key)
            if isinstance(value, str) and value:
                return redact_string(value[:120])
    return None


def _tool_name(row: dict[str, Any]) -> str | None:
    for key in ("tool_name", "name"):
        value = row.get(key)
        if isinstance(value, str) and value:
            return redact_string(value[:120])
    message = row.get("message")
    if isinstance(message, dict):
        for key in ("tool_name", "name"):
            value = message.get(key)
            if isinstance(value, str) and value:
                return redact_string(value[:120])
        content = message.get("content")
        if isinstance(content, list):
            for item in content:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "tool_use":
                    name = item.get("name")
                    if isinstance(name, str) and name:
                        return redact_string(name[:120])
    tool_use = row.get("toolUseResult") or row.get("tool_use")
    if isinstance(tool_use, dict):
        name = tool_use.get("name")
        if isinstance(name, str) and name:
            return redact_string(name[:120])
    return None


def _event_projection(row: dict[str, Any]) -> dict[str, Any]:
    event: dict[str, Any] = {"last_event_type": str(row.get("type") or "unknown")[:120]}
    ts = _timestamp(row)
    if ts:
        event["last_activity_ts"] = ts
    tool_name = _tool_name(row)
    if tool_name:
        event["last_tool_name"] = tool_name
    return event


class CCLiveAdapter:
    id = "cc-live"
    interval = 10

    def __init__(self, root: str | Path = DEFAULT_CLAUDE_PROJECTS_ROOT, index_path: str | Path = DEFAULT_INDEX_PATH, pulse: CapabilityPulse | None = None) -> None:
        self.root = Path(root).expanduser()
        self.index_path = Path(index_path)
        self.pulse = pulse or CapabilityPulse()
        self._states: dict[str, dict[str, Any]] = self._load_states()

    def collect(self) -> SourceResult:
        if not self.root.exists() or not self.root.is_dir():
            return SourceResult(
                status="error",
                error_code="permission_denied",
                reason=f"claude projects root not readable: {self.root}",
                data={"items": [], "count": 0, "active_file_count": 0},
            )

        now = time.time()
        errors: list[dict[str, str]] = []
        active_files = self._active_files(now, errors)
        current_ids: set[str] = set()
        items: list[dict[str, Any]] = []
        new_events: list[dict[str, Any]] = []
        bad_line_count = 0
        disappeared_count = 0

        for path, stat in active_files:
            project_name = path.parent.name
            file_id = _file_id(project_name, path.name)
            current_ids.add(file_id)
            state = self._states.get(file_id, {})
            try:
                item, events, bad_lines = self._tail_file(file_id, path, stat, state, now)
            except FileNotFoundError:
                disappeared_count += 1
                self._states.pop(file_id, None)
                continue
            except PermissionError:
                errors.append({"file": file_id, "reason": "permission denied"})
                continue
            except OSError as exc:
                errors.append({"file": file_id, "reason": f"read failed: {exc.__class__.__name__}"})
                continue
            self._states[file_id] = state
            items.append(item)
            new_events.extend(events)
            bad_line_count += bad_lines

        stale_ids = [file_id for file_id in self._states if file_id not in current_ids]
        for file_id in stale_ids:
            self._states.pop(file_id, None)
            disappeared_count += 1

        items.sort(key=lambda item: (not item["waiting_hint"], -(item.get("mtime") or 0)))
        pulse = self.pulse.update(new_events)
        data = {
            "items": items,
            "count": len(items),
            "active_file_count": len(active_files),
            "bad_line_count": bad_line_count,
            "disappeared_count": disappeared_count,
            "max_active_files": MAX_ACTIVE_FILES,
            "tail_line_limit": MAX_TAIL_LINES,
            "capability_pulse": pulse,
        }
        self._write_index(data)
        if errors or bad_line_count:
            data["errors"] = errors
            return SourceResult(status="degraded", error_code="parse_error", reason="cc live collected with skipped rows or files", partial=True, data=data)
        if not items:
            return SourceResult.empty("no active Claude Code sessions discovered", data=data)
        return SourceResult(status="ok", reason="cc live sessions collected", data=data)

    def _active_files(self, now: float, errors: list[dict[str, str]]) -> list[tuple[Path, os.stat_result]]:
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
                errors.append({"project": _project_title(project.name), "reason": f"glob failed: {exc.__class__.__name__}"})
                continue
            for path in children:
                try:
                    stat = path.stat()
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    errors.append({"file": _file_id(project.name, path.name), "reason": f"stat failed: {exc.__class__.__name__}"})
                    continue
                if now - float(stat.st_mtime) <= ACTIVE_WINDOW_SECONDS:
                    rows.append((path, stat))
        rows.sort(key=lambda item: item[1].st_mtime, reverse=True)
        return rows[:MAX_ACTIVE_FILES]

    def _tail_file(
        self,
        file_id: str,
        path: Path,
        stat: os.stat_result,
        state: dict[str, Any],
        now: float,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], int]:
        same_file = state.get("inode") == stat.st_ino and state.get("dev") == stat.st_dev and int(state.get("offset", 0)) <= stat.st_size
        if not same_file:
            state.clear()
            state["offset"] = 0
            state["started_ts"] = None
        offset = int(state.get("offset", 0))
        events: list[dict[str, Any]] = []
        bad_lines = 0
        with path.open("rb") as handle:
            handle.seek(offset)
            for _ in range(MAX_TAIL_LINES):
                raw = handle.readline()
                if not raw:
                    break
                offset = handle.tell()
                if not raw.strip():
                    continue
                try:
                    loaded = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    bad_lines += 1
                    continue
                if not isinstance(loaded, dict):
                    bad_lines += 1
                    continue
                projected = _event_projection(loaded)
                if state.get("started_ts") is None:
                    state["started_ts"] = projected.get("last_activity_ts")
                state["last_event_type"] = projected["last_event_type"]
                state["last_activity_ts"] = projected.get("last_activity_ts") or state.get("last_activity_ts")
                if "last_tool_name" in projected:
                    state["last_tool_name"] = projected["last_tool_name"]
                events.append(projected)

        if state.get("started_ts") is None:
            state["started_ts"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stat.st_ctime))
        state.update(
            {
                "dev": int(stat.st_dev),
                "inode": int(stat.st_ino),
                "size": int(stat.st_size),
                "mtime": float(stat.st_mtime),
                "offset": int(offset),
                "session_id": _session_short_id(path),
                "project": _project_title(path.parent.name),
            }
        )
        last_event_type = str(state.get("last_event_type") or "unknown")
        waiting_hint = last_event_type == "assistant" and now - float(stat.st_mtime) > WAITING_STALL_SECONDS
        item = {
            "session_id": state["session_id"],
            "project": state["project"],
            "last_event_type": last_event_type,
            "last_tool_name": state.get("last_tool_name"),
            "last_activity_ts": state.get("last_activity_ts"),
            "started_ts": state.get("started_ts"),
            "waiting_hint": waiting_hint,
            "mtime": float(stat.st_mtime),
        }
        return item, events, bad_lines

    def _load_states(self) -> dict[str, dict[str, Any]]:
        try:
            loaded = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, UnicodeDecodeError, json.JSONDecodeError):
            return {}
        files = loaded.get("files") if isinstance(loaded, dict) else None
        if not isinstance(files, dict):
            return {}
        return {str(key): value for key, value in files.items() if isinstance(value, dict)}

    def _write_index(self, data: dict[str, Any]) -> None:
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        safe_files = {
            file_id: {
                key: item.get(key)
                for key in (
                    "dev",
                    "inode",
                    "size",
                    "mtime",
                    "offset",
                    "session_id",
                    "project",
                    "last_event_type",
                    "last_tool_name",
                    "last_activity_ts",
                    "started_ts",
                )
            }
            for file_id, item in self._states.items()
        }
        payload = {
            "schema": "cc_live_index_v1",
            "written_at": int(time.time()),
            "summary": {"count": data.get("count", 0), "bad_line_count": data.get("bad_line_count", 0), "disappeared_count": data.get("disappeared_count", 0)},
            "files": safe_files,
        }
        tmp = self.index_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, self.index_path)
