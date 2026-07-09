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
DEFAULT_INDEX_PATH = Path(__file__).resolve().parents[2] / "var" / "index" / "claude_sessions.json"
MAX_DETAIL_LINES = 500
HASH_HEX_CHARS = 24
TOOL_NAME_KEYS = ("tool_name", "name")
TIMESTAMP_KEYS = ("timestamp", "created_at", "createdAt", "time", "datetime")


def _short_hash(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()[:HASH_HEX_CHARS]


def _file_id(project_name: str, relative_path: str) -> str:
    return "cs_" + _short_hash(f"{project_name}/{relative_path}".encode("utf-8"))[:16]


def _project_id(project_name: str) -> str:
    return "cp_" + _short_hash(project_name.encode("utf-8"))[:16]


def _title_from_path(path: Path) -> str:
    return redact_string(path.stem[:160])


def _safe_int(value: Any, default: int = 0) -> int:
    return value if isinstance(value, int) else default


def _extract_timestamp(row: dict[str, Any]) -> str | None:
    for key in TIMESTAMP_KEYS:
        value = row.get(key)
        if isinstance(value, str) and value:
            return value
    message = row.get("message")
    if isinstance(message, dict):
        for key in TIMESTAMP_KEYS:
            value = message.get(key)
            if isinstance(value, str) and value:
                return value
    return None


def _extract_tool_name(row: dict[str, Any]) -> str | None:
    for key in TOOL_NAME_KEYS:
        value = row.get(key)
        if isinstance(value, str) and value:
            return redact_string(value[:120])
    message = row.get("message")
    if isinstance(message, dict):
        for key in TOOL_NAME_KEYS:
            value = message.get(key)
            if isinstance(value, str) and value:
                return redact_string(value[:120])
        content = message.get("content")
        if isinstance(content, list):
            for item in content:
                if not isinstance(item, dict):
                    continue
                if item.get("type") in {"tool_use", "tool_result"}:
                    name = item.get("name")
                    if isinstance(name, str) and name:
                        return redact_string(name[:120])
    tool_use = row.get("toolUseResult") or row.get("tool_use")
    if isinstance(tool_use, dict):
        name = tool_use.get("name")
        if isinstance(name, str) and name:
            return redact_string(name[:120])
    return None


def _project_memory_present(project_dir: Path) -> bool:
    return (project_dir / "MEMORY.md").is_file()


class ClaudeSessionsAdapter:
    id = "claude-sessions"
    interval = 300

    def __init__(self, root: str | Path = DEFAULT_CLAUDE_PROJECTS_ROOT, index_path: str | Path = DEFAULT_INDEX_PATH) -> None:
        self.root = Path(root).expanduser()
        self.index_path = Path(index_path)
        self._files: dict[str, dict[str, Any]] = {}
        self._projects: dict[str, dict[str, Any]] = {}
        self._last_result: SourceResult | None = None

    def collect(self) -> SourceResult:
        if not self.root.exists() or not self.root.is_dir():
            result = SourceResult(
                status="error",
                error_code="permission_denied",
                reason=f"claude projects root not readable: {self.root}",
                data={"items": [], "count": 0, "project_count": 0, "session_file_count": 0, "memory_file_count": 0, "building": False},
            )
            self._last_result = result
            return result

        try:
            result = self._build_index()
        except PermissionError as exc:
            result = SourceResult(
                status="error",
                error_code="permission_denied",
                reason=f"claude sessions permission denied: {exc}",
                data={"items": [], "count": 0, "project_count": 0, "session_file_count": 0, "memory_file_count": 0, "building": False},
            )
        except OSError as exc:
            result = SourceResult(
                status="error",
                error_code="parse_error",
                reason=f"claude sessions scan failed: {exc.__class__.__name__}",
                data={"items": [], "count": 0, "project_count": 0, "session_file_count": 0, "memory_file_count": 0, "building": False},
            )
        self._last_result = result
        return result

    def building_result(self) -> SourceResult:
        return SourceResult.empty(
            "claude sessions index building in background",
            data={"items": [], "count": 0, "project_count": 0, "session_file_count": 0, "memory_file_count": 0, "building": True},
        )

    def _build_index(self) -> SourceResult:
        started = time.monotonic()
        previous = self._load_previous_files()
        project_items: list[dict[str, Any]] = []
        files: dict[str, dict[str, Any]] = {}
        projects: dict[str, dict[str, Any]] = {}
        memory_file_count = 0
        bad_line_count = 0
        unreadable_count = 0

        try:
            project_dirs = [path for path in sorted(self.root.iterdir(), key=lambda item: item.name) if path.is_dir()]
        except PermissionError:
            raise
        except OSError as exc:
            raise PermissionError(exc) from exc

        for project_dir in project_dirs:
            project_name = project_dir.name
            project_id = _project_id(project_name)
            session_count = 0
            latest_mtime = 0.0
            project_memory = False
            project_bad_lines = 0
            project_unreadable = 0
            session_files: list[dict[str, Any]] = []
            for child in self._iter_project_files(project_dir):
                if child.suffix == ".md":
                    memory_file_count += 1
                    if child.name == "MEMORY.md" and child.parent == project_dir:
                        project_memory = True
                if child.suffix != ".jsonl":
                    continue
                relative_path = child.relative_to(project_dir).as_posix()
                file_id = _file_id(project_name, relative_path)
                try:
                    stat = child.stat()
                    prev = previous.get(file_id)
                    file_index = self._index_file(child, stat, prev)
                except PermissionError:
                    unreadable_count += 1
                    project_unreadable += 1
                    continue
                except OSError:
                    unreadable_count += 1
                    project_unreadable += 1
                    continue
                file_index.update(
                    {
                        "id": file_id,
                        "project_id": project_id,
                        "project_title": redact_string(project_name[:200]),
                        "title": _title_from_path(child),
                    }
                )
                files[file_id] = {**file_index, "path": child}
                session_count += 1
                latest_mtime = max(latest_mtime, float(stat.st_mtime))
                bad_line_count += int(file_index["bad_line_count"])
                project_bad_lines += int(file_index["bad_line_count"])
                session_files.append(
                    {
                        "id": file_id,
                        "title": file_index["title"],
                        "line_count": file_index["line_count"],
                        "bad_line_count": file_index["bad_line_count"],
                        "mtime": file_index["mtime"],
                        "size": file_index["size"],
                    }
                )

            item = {
                "id": project_id,
                "title": redact_string(project_name[:200]),
                "session_count": session_count,
                "latest_mtime": latest_mtime or None,
                "memory_md_present": project_memory or _project_memory_present(project_dir),
                "bad_line_count": project_bad_lines,
                "unreadable_count": project_unreadable,
            }
            project_items.append(item)
            projects[project_id] = {**item, "files": sorted(session_files, key=lambda row: (row["mtime"] or 0), reverse=True)}

        project_items.sort(key=lambda item: (item["latest_mtime"] or 0), reverse=True)
        self._files = files
        self._projects = projects
        data = {
            "items": project_items,
            "count": len(project_items),
            "project_count": len(project_items),
            "session_file_count": len(files),
            "memory_file_count": memory_file_count,
            "bad_line_count": bad_line_count,
            "unreadable_count": unreadable_count,
            "building": False,
            "scan_ms": int((time.monotonic() - started) * 1000),
        }
        self._write_index(data)
        if unreadable_count or bad_line_count:
            return SourceResult(
                status="degraded",
                error_code="parse_error",
                reason="claude sessions indexed with skipped bad or unreadable rows",
                partial=True,
                data=data,
            )
        if not files:
            return SourceResult.empty("no claude session jsonl files discovered", data=data)
        return SourceResult(status="ok", reason="claude sessions indexed", data=data)

    def _load_previous_files(self) -> dict[str, dict[str, Any]]:
        try:
            loaded = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, UnicodeDecodeError, json.JSONDecodeError):
            return {}
        if not isinstance(loaded, dict):
            return {}
        files = loaded.get("files")
        if not isinstance(files, dict):
            return {}
        return {str(key): value for key, value in files.items() if isinstance(value, dict)}

    def _iter_project_files(self, project_dir: Path) -> list[Path]:
        files: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(project_dir):
            dirnames[:] = [name for name in dirnames if not name.startswith(".")]
            base = Path(dirpath)
            for filename in filenames:
                if filename.endswith((".jsonl", ".md")):
                    files.append(base / filename)
        return sorted(files, key=lambda path: path.relative_to(project_dir).as_posix())

    def _index_file(self, path: Path, stat: os.stat_result, prev: dict[str, Any] | None) -> dict[str, Any]:
        line_count = 0
        bad_line_count = 0
        offset = 0
        if prev and prev.get("inode") == stat.st_ino and prev.get("dev") == stat.st_dev and _safe_int(prev.get("size")) <= stat.st_size:
            line_count = _safe_int(prev.get("line_count"))
            bad_line_count = _safe_int(prev.get("bad_line_count"))
            offset = _safe_int(prev.get("offset"))
        if offset > stat.st_size:
            line_count = 0
            bad_line_count = 0
            offset = 0
        with path.open("rb") as handle:
            handle.seek(offset)
            while True:
                raw = handle.readline()
                if not raw:
                    break
                offset = handle.tell()
                if not raw.strip():
                    continue
                try:
                    json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    bad_line_count += 1
                    continue
                line_count += 1
        return {
            "dev": int(stat.st_dev),
            "inode": int(stat.st_ino),
            "size": int(stat.st_size),
            "mtime": float(stat.st_mtime),
            "offset": int(offset),
            "line_count": int(line_count),
            "bad_line_count": int(bad_line_count),
            "meta_hash": _short_hash(f"{stat.st_dev}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}:{line_count}:{bad_line_count}".encode("utf-8")),
        }

    def _write_index(self, data: dict[str, Any]) -> None:
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        safe_files: dict[str, Any] = {}
        for file_id, item in self._files.items():
            safe_files[file_id] = {
                key: value
                for key, value in item.items()
                if key
                in {
                    "dev",
                    "inode",
                    "size",
                    "mtime",
                    "offset",
                    "line_count",
                    "bad_line_count",
                    "meta_hash",
                    "project_id",
                    "project_title",
                    "title",
                }
            }
        payload = {
            "schema": "claude_sessions_index_v1",
            "written_at": int(time.time()),
            "summary": {key: data[key] for key in ["project_count", "session_file_count", "memory_file_count", "bad_line_count", "unreadable_count", "scan_ms"]},
            "projects": self._projects,
            "files": safe_files,
        }
        tmp = self.index_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, self.index_path)

    def project_files_result(self, project_id: str) -> SourceResult:
        project = self._projects.get(project_id)
        if project is None:
            return SourceResult(status="error", error_code="permission_denied", reason="unknown claude sessions project id", data={"items": [], "count": 0})
        items = project.get("files", [])
        return SourceResult(status="ok", reason="claude session files listed", data={"items": items, "count": len(items), "project": project_id})

    def session_result(self, project_id: str, file_id: str) -> SourceResult:
        project = self._projects.get(project_id)
        item = self._files.get(file_id)
        if project is None or item is None or item.get("project_id") != project_id:
            return SourceResult(status="error", error_code="permission_denied", reason="unknown claude session project/file id", data={"items": [], "count": 0})
        path = item.get("path")
        if not isinstance(path, Path):
            return SourceResult(status="error", error_code="parse_error", reason="session path not registered in memory", data={"items": [], "count": 0})
        rows: list[dict[str, Any]] = []
        bad_lines = 0
        try:
            with path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    if len(rows) >= MAX_DETAIL_LINES:
                        break
                    if not line.strip():
                        continue
                    try:
                        loaded = json.loads(line)
                    except json.JSONDecodeError:
                        bad_lines += 1
                        continue
                    if not isinstance(loaded, dict):
                        bad_lines += 1
                        continue
                    row: dict[str, Any] = {"type": str(loaded.get("type") or "unknown")}
                    ts = _extract_timestamp(loaded)
                    if ts:
                        row["timestamp"] = redact_string(ts[:120])
                    tool_name = _extract_tool_name(loaded)
                    if tool_name:
                        row["tool_name"] = tool_name
                    rows.append(row)
        except PermissionError as exc:
            return SourceResult(status="error", error_code="permission_denied", reason=str(exc), data={"items": [], "count": 0})
        except (OSError, UnicodeDecodeError) as exc:
            return SourceResult(status="error", error_code="parse_error", reason=f"session read failed: {exc.__class__.__name__}", data={"items": [], "count": 0})
        data = {"items": rows, "count": len(rows), "bad_line_count": bad_lines, "limit": MAX_DETAIL_LINES, "project": project_id, "file": file_id}
        if bad_lines:
            return SourceResult(status="degraded", error_code="parse_error", reason="session detail skipped bad jsonl lines", partial=True, data=data)
        return SourceResult(status="ok", reason="session detail loaded without message content", data=data)
