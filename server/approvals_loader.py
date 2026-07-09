from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import yaml

CONTROL_AND_INVISIBLE_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b\u200c\u200d\ufeff\u202a-\u202e\u2060-\u206f]"
)
# Known limitation: two-step downloads (curl -o, then sh) stay outside this tripwire; copyable-allowlist is the primary control.
DENYLIST_RE = re.compile(r"rm\s+-rf|curl\b[^\n|]*\|\s*(?:sh|bash)|\bsudo\b|\bmkfs\b|DROP\s+TABLE", re.IGNORECASE)
ALLOWED_ROOTS = (Path(__file__).resolve().parents[1], Path.home() / ".claude")


class ApprovalsLoadError(ValueError):
    pass


def strip_control_and_invisible(value: str) -> str:
    return CONTROL_AND_INVISIBLE_RE.sub("", value)


def _sanitize(value: Any) -> Any:
    if isinstance(value, str):
        return strip_control_and_invisible(value)
    if isinstance(value, list):
        return [_sanitize(item) for item in value]
    if isinstance(value, dict):
        return {key: _sanitize(item) for key, item in value.items()}
    return value


def _walk_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        out: list[str] = []
        for item in value:
            out.extend(_walk_strings(item))
        return out
    if isinstance(value, dict):
        out = []
        for item in value.values():
            out.extend(_walk_strings(item))
        return out
    return []


def _is_allowed_path(path: Path) -> bool:
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise ApprovalsLoadError(f"artifact path not found or unresolvable: {path}") from exc
    for root in ALLOWED_ROOTS:
        try:
            resolved.relative_to(root.resolve(strict=True))
            return True
        except ValueError:
            continue
    return False


def _normalize_command(command: Any) -> dict[str, Any]:
    if isinstance(command, str):
        text = command
        explicit_copyable = False
    elif isinstance(command, dict) and isinstance(command.get("text"), str):
        text = command["text"]
        explicit_copyable = command.get("copyable") is True
    else:
        raise ApprovalsLoadError("commands[] must be a string or {text, copyable}")

    normalized: dict[str, Any] = {"text": text, "mode": "copyable" if explicit_copyable else "display-only"}
    if explicit_copyable:
        normalized["copyable"] = True
    return normalized


def load_approvals(path: str | Path) -> list[dict[str, Any]]:
    source_path = Path(path)
    try:
        raw_text = source_path.read_text(encoding="utf-8")
        loaded = yaml.safe_load(strip_control_and_invisible(raw_text))
    except OSError as exc:
        raise ApprovalsLoadError(f"cannot read approvals file: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ApprovalsLoadError(f"cannot parse approvals yaml: {exc}") from exc

    if loaded is None:
        return []
    if not isinstance(loaded, list):
        raise ApprovalsLoadError("approvals.yml must contain a list")

    sanitized = _sanitize(loaded)
    joined = "\n".join(_walk_strings(sanitized))
    if DENYLIST_RE.search(joined):
        raise ApprovalsLoadError("approvals.yml rejected by denylist tripwire")

    results: list[dict[str, Any]] = []
    required = {"id", "title", "status", "summary", "artifact_paths", "deploy_pointer", "commands", "risk_label"}
    for index, item in enumerate(sanitized):
        if not isinstance(item, dict):
            raise ApprovalsLoadError(f"approval #{index} must be a mapping")
        missing = required - set(item)
        if missing:
            raise ApprovalsLoadError(f"approval {item.get('id', index)} missing fields: {sorted(missing)}")

        artifact_paths = item["artifact_paths"]
        if not isinstance(artifact_paths, list) or not all(isinstance(p, str) for p in artifact_paths):
            raise ApprovalsLoadError("artifact_paths must be a list of strings")
        for artifact_path in artifact_paths:
            if not _is_allowed_path(Path(artifact_path)):
                raise ApprovalsLoadError(f"artifact path outside allowed roots: {artifact_path}")

        commands = item["commands"]
        if not isinstance(commands, list):
            raise ApprovalsLoadError("commands must be a list")

        results.append(
            {
                "id": item["id"],
                "title": item["title"],
                "status": item["status"],
                "risk_label": item["risk_label"],
                "summary": item["summary"],
                "artifact_paths": artifact_paths,
                "deploy_pointer": item["deploy_pointer"],
                "commands": [_normalize_command(command) for command in commands],
            }
        )
    return results
