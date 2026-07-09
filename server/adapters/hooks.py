from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

from server.contracts import SourceResult


DEFAULT_SETTINGS_PATH = Path.home() / ".claude" / "settings.json"
DEFAULT_HOOKS_DIR = Path.home() / ".claude" / "hooks"
INTERPRETER_BASENAMES = {"node", "python", "python3", "bash", "sh", "zsh"}
SCRIPT_SUFFIXES = {".py", ".js", ".sh", ".rb", ".pl", ".zsh", ".bash"}


def _script_token_value(token: str) -> str:
    if token.startswith("--") and "=" in token:
        return token.split("=", 1)[1]
    return token


def _script_candidates(command: str) -> list[str]:
    try:
        parts = shlex.split(command)
    except ValueError:
        parts = command.split()
    if not parts:
        return []

    candidates: list[str] = []
    first_basename = Path(parts[0]).name
    start = 1 if first_basename in INTERPRETER_BASENAMES else 0
    for token in parts[start:]:
        value = _script_token_value(token)
        if "://" in value:
            continue
        if any(value.endswith(suffix) for suffix in SCRIPT_SUFFIXES):
            candidates.append(value)
    return candidates


def _script_entry(token: str, hooks_dir: Path) -> dict[str, Any]:
    path = Path(token).expanduser()
    basename = path.name
    entry: dict[str, Any] = {"basename": basename}
    if "guard" in basename.lower():
        entry["category"] = "guard"
    try:
        resolved_parent = path.resolve(strict=False).parent
        hooks_root = hooks_dir.expanduser().resolve(strict=False)
        if not path.is_absolute() or resolved_parent != hooks_root:
            entry["path_unverified"] = True
    except OSError:
        entry["path_unverified"] = True
    return entry


class HooksAdapter:
    id = "hooks"
    interval = 600

    def __init__(
        self,
        settings_path: str | Path = DEFAULT_SETTINGS_PATH,
        hooks_dir: str | Path = DEFAULT_HOOKS_DIR,
    ) -> None:
        self.settings_path = Path(settings_path).expanduser()
        self.hooks_dir = Path(hooks_dir).expanduser()

    def collect(self) -> SourceResult:
        try:
            loaded = json.loads(self.settings_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return SourceResult(
                status="error",
                error_code="permission_denied",
                reason=f"settings.json not found: {self.settings_path}",
                data={"items": [], "count": 0},
            )
        except PermissionError as exc:
            return SourceResult(status="error", error_code="permission_denied", reason=str(exc), data={"items": [], "count": 0})
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            return SourceResult(
                status="error",
                error_code="parse_error",
                reason=f"cannot parse settings.json: {exc.__class__.__name__}",
                data={"items": [], "count": 0},
            )

        hooks = loaded.get("hooks") if isinstance(loaded, dict) else None
        if hooks is None:
            return SourceResult.empty("settings.json has no hooks key", data={"items": [], "count": 0})
        if not isinstance(hooks, dict):
            return SourceResult(
                status="error",
                error_code="parse_error",
                reason="settings.json hooks key must be an object",
                data={"items": [], "count": 0},
            )

        items: list[dict[str, Any]] = []
        for event, entries in hooks.items():
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                matcher = entry.get("matcher", "")
                hook_defs = entry.get("hooks", [])
                if not isinstance(hook_defs, list):
                    continue
                for hook_def in hook_defs:
                    if not isinstance(hook_def, dict):
                        continue
                    raw_type = str(hook_def.get("type", "command"))
                    hook_type = "http" if raw_type == "http" or event == "PermissionRequest" else "command"
                    scripts: list[dict[str, Any]] = []
                    if hook_type == "command" and isinstance(hook_def.get("command"), str):
                        scripts = [_script_entry(token, self.hooks_dir) for token in _script_candidates(hook_def["command"])]
                    items.append(
                        {
                            "event": str(event),
                            "matcher": str(matcher),
                            "scripts": scripts,
                            "type": hook_type,
                        }
                    )

        data = {"items": items, "count": len(hooks), "item_count": len(items)}
        if not hooks:
            return SourceResult.empty("hooks key is empty", data=data)
        return SourceResult(status="ok", reason="hooks collected", data=data)
