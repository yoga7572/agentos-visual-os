from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable

from server.contracts import SourceResult
from server.redact import redact_string

DEFAULT_SESSIONS_ROOT = Path.home() / ".claude" / "sessions"
MAX_FIELD_CHARS = 240

LivenessChecker = Callable[[int], bool]


def _safe_string(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return redact_string(value[:MAX_FIELD_CHARS])


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _liveness(status: str | None, alive: bool) -> str:
    if not alive:
        return "dead_stale"
    if status == "idle":
        return "alive_idle"
    return "alive_busy"


class SessionsStatusAdapter:
    id = "sessions-status"
    interval = 10

    def __init__(self, root: str | Path = DEFAULT_SESSIONS_ROOT, liveness_checker: LivenessChecker = _pid_alive) -> None:
        self.root = Path(root).expanduser()
        self.liveness_checker = liveness_checker

    def collect(self) -> SourceResult:
        if not self.root.exists():
            return SourceResult(
                status="error",
                error_code="permission_denied",
                reason=f"sessions status root not readable: {self.root}",
                data={"items": [], "count": 0},
            )
        if not self.root.is_dir():
            return SourceResult(
                status="error",
                error_code="parse_error",
                reason=f"sessions status root is not a directory: {self.root}",
                data={"items": [], "count": 0},
            )

        items: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        try:
            paths = sorted(self.root.glob("*.json"), key=lambda path: path.name)
        except PermissionError as exc:
            return SourceResult(status="error", error_code="permission_denied", reason=str(exc), data={"items": [], "count": 0})
        except OSError as exc:
            return SourceResult(
                status="error",
                error_code="parse_error",
                reason=f"sessions status scan failed: {exc.__class__.__name__}",
                data={"items": [], "count": 0},
            )

        for path in paths:
            pid = self._pid_from_path(path, errors)
            if pid is None:
                continue
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
            except PermissionError:
                errors.append({"pid": str(pid), "error_code": "permission_denied", "reason": "permission denied"})
                continue
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                errors.append({"pid": str(pid), "error_code": "parse_error", "reason": f"parse failed: {exc.__class__.__name__}"})
                continue
            if not isinstance(loaded, dict):
                errors.append({"pid": str(pid), "error_code": "parse_error", "reason": "session status json must be an object"})
                continue

            status = _safe_string(loaded.get("status"))
            updated_at = _safe_string(loaded.get("updatedAt"))
            alive = self.liveness_checker(pid)
            items.append(
                {
                    "pid": pid,
                    "status": status,
                    "updatedAt": updated_at,
                    "liveness": _liveness(status, alive),
                }
            )

        data: dict[str, Any] = {"items": items, "count": len(items)}
        if errors:
            data["errors"] = errors
            return SourceResult(
                status="degraded",
                error_code="permission_denied" if all(error["error_code"] == "permission_denied" for error in errors) else "parse_error",
                reason="sessions status collected with skipped files",
                partial=True,
                data=data,
            )
        if not items:
            return SourceResult.empty("no Claude session status files discovered", data=data)
        return SourceResult(status="ok", reason="sessions status collected", data=data)

    def _pid_from_path(self, path: Path, errors: list[dict[str, str]]) -> int | None:
        try:
            pid = int(path.stem)
        except ValueError:
            errors.append({"pid": path.stem[:MAX_FIELD_CHARS], "error_code": "parse_error", "reason": "session status filename must be a pid"})
            return None
        if pid <= 0:
            errors.append({"pid": str(pid), "error_code": "parse_error", "reason": "session status pid must be positive"})
            return None
        return pid
