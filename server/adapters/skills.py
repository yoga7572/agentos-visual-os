from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from server.contracts import SourceResult


DEFAULT_SKILLS_ROOT = Path.home() / ".claude" / "skills"
MAX_DESCRIPTION_CHARS = 500


def _item_error(reason: str) -> dict[str, str]:
    return {"error_code": "parse_error", "reason": reason}


def _read_frontmatter(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        first = handle.readline()
        if first.strip() != "---":
            raise ValueError("missing yaml frontmatter")

        lines: list[str] = []
        for line in handle:
            if line.strip() == "---":
                break
            lines.append(line)
        else:
            raise ValueError("unterminated yaml frontmatter")

    try:
        loaded = yaml.safe_load("".join(lines))
    except yaml.YAMLError as exc:
        raise ValueError(f"bad yaml frontmatter: {exc.__class__.__name__}") from exc
    if not isinstance(loaded, dict):
        raise ValueError("frontmatter must be a mapping")
    return loaded


class SkillsAdapter:
    id = "skills"
    interval = 600

    def __init__(self, root: str | Path = DEFAULT_SKILLS_ROOT) -> None:
        self.root = Path(root).expanduser()

    def collect(self) -> SourceResult:
        if not self.root.exists():
            return SourceResult(
                status="error",
                error_code="permission_denied",
                reason=f"skills root not readable: {self.root}",
                data={"items": [], "count": 0},
            )
        if not self.root.is_dir():
            return SourceResult(
                status="error",
                error_code="parse_error",
                reason=f"skills root is not a directory: {self.root}",
                data={"items": [], "count": 0},
            )

        items: list[dict[str, Any]] = []
        degraded = False
        for child in sorted(self.root.iterdir(), key=lambda path: path.name.lower()):
            if child.name.startswith(".") or not child.is_dir() or child.name.startswith("SKILLS-MAP.md"):
                continue

            item: dict[str, Any] = {
                "name": child.name,
                "description": "",
                "dir_name": child.name,
                "mtime": child.stat().st_mtime,
            }
            skill_md = child / "SKILL.md"
            try:
                frontmatter = _read_frontmatter(skill_md)
                name = frontmatter.get("name")
                description = frontmatter.get("description")
                if not isinstance(name, str) or not name.strip():
                    raise ValueError("frontmatter missing name")
                if not isinstance(description, str):
                    raise ValueError("frontmatter missing description")
                item["name"] = name.strip()
                item["description"] = description[:MAX_DESCRIPTION_CHARS]
                item["mtime"] = skill_md.stat().st_mtime
            except FileNotFoundError:
                degraded = True
                item["errors"] = [_item_error("missing SKILL.md")]
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                degraded = True
                item["errors"] = [_item_error(f"{exc.__class__.__name__}: {exc}")]
            items.append(item)

        data = {"items": items, "count": len(items)}
        if not items:
            return SourceResult.empty("no skills found", data=data)
        if degraded:
            return SourceResult(
                status="degraded",
                error_code="parse_error",
                reason="one or more skill directories failed to parse",
                partial=True,
                data=data,
            )
        return SourceResult(status="ok", reason="skills collected", data=data)
