from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from server.contracts import SourceResult

DEFAULT_BASE_DIRS = [
    Path.home() / "projects",
    Path.home() / "workspace",
    Path.home() / "work",
]


def _base_dirs_from_env() -> list[Path]:
    raw = os.environ.get("TRELLIS_TASKS_BASE_DIRS")
    if not raw:
        return DEFAULT_BASE_DIRS
    return [Path(part).expanduser() for part in raw.split(os.pathsep) if part.strip()]


def _to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        return " ; ".join(_to_text(item) for item in value if item is not None)
    return str(value)


def _project_label(base: Path, project_dir: Path) -> str:
    if project_dir == base:
        return f"{base.name} (self)"
    try:
        return os.path.relpath(project_dir, base.parent)
    except ValueError:
        return project_dir.name


def find_task_roots(base_dirs: list[Path]) -> list[tuple[str, Path, Path]]:
    roots: list[tuple[str, Path, Path]] = []
    seen: set[str] = set()
    for base in base_dirs:
        candidates = [base]
        try:
            for child in sorted(base.iterdir(), key=lambda path: path.name):
                if child.is_dir():
                    candidates.append(child)
        except OSError:
            pass
        for project_dir in candidates:
            tasks_dir = project_dir / ".trellis" / "tasks"
            real_tasks = os.path.realpath(tasks_dir)
            if tasks_dir.is_dir() and real_tasks not in seen:
                seen.add(real_tasks)
                roots.append((_project_label(base, project_dir), project_dir, tasks_dir))
    return roots


def _scan_task(project: str, task_dir: Path) -> tuple[dict[str, Any] | None, str | None]:
    task_json = task_dir / "task.json"
    if not task_json.is_file():
        return None, "missing task.json"
    try:
        with task_json.open("r", encoding="utf-8") as handle:
            loaded = json.load(handle)
    except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
        return None, f"task.json parse failed: {exc.__class__.__name__}"
    if not isinstance(loaded, dict):
        return None, f"task.json top-level is not object: {type(loaded).__name__}"
    try:
        mtime = task_dir.stat().st_mtime
    except OSError:
        mtime = 0.0
    return {
        "project": project,
        "task_id": _to_text(loaded.get("id") or loaded.get("name")) or task_dir.name,
        "title": _to_text(loaded.get("title")),
        "status": _to_text(loaded.get("status")) or "<none>",
        "priority": _to_text(loaded.get("priority")),
        "assignee": _to_text(loaded.get("assignee")),
        "mtime": mtime,
    }, None


class TrellisTasksAdapter:
    id = "trellis-tasks"
    interval = 60

    def __init__(self, base_dirs: list[str | Path] | None = None) -> None:
        self.base_dirs = [Path(path).expanduser() for path in (base_dirs if base_dirs is not None else _base_dirs_from_env())]

    def collect(self) -> SourceResult:
        started = time.monotonic()
        items: list[dict[str, Any]] = []
        failures: list[dict[str, str]] = []
        roots = find_task_roots(self.base_dirs)

        for label, _project_dir, tasks_dir in roots:
            try:
                entries = sorted(tasks_dir.iterdir(), key=lambda path: path.name)
            except OSError as exc:
                failures.append({"project": label, "path": str(tasks_dir), "reason": f"tasks dir unreadable: {exc.__class__.__name__}"})
                continue
            for task_dir in entries:
                if not task_dir.is_dir() or task_dir.is_symlink() or task_dir.name == "archive":
                    continue
                item, error = _scan_task(label, task_dir)
                if error:
                    failures.append({"project": label, "path": str(task_dir), "reason": error})
                elif item is not None:
                    items.append(item)

        items.sort(key=lambda item: item["mtime"], reverse=True)
        data: dict[str, Any] = {
            "items": items,
            "count": len(items),
            "roots_count": len(roots),
            "base_dirs": [str(path) for path in self.base_dirs],
            "scan_ms": int((time.monotonic() - started) * 1000),
            "parse_failures": failures,
        }
        if failures:
            return SourceResult(
                status="degraded",
                error_code="parse_error",
                reason="one or more trellis task.json files failed to parse",
                partial=True,
                data=data,
            )
        if not items:
            return SourceResult.empty("no trellis tasks discovered", data=data)
        return SourceResult(status="ok", reason="trellis tasks collected", data=data)
