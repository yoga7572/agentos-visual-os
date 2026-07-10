from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from executor.config import REPO_ROOT
from executor.io import atomic_write_bytes, locked, utc_now
from server.redact import redact_string


GOAL_ID_RE = re.compile(r"^g-[a-z0-9-]{5,60}$")


def _claude_project_key(path: Path) -> str:
    return str(path.resolve(strict=True)).replace("/", "-")


def _clean_inline(value: Any, limit: int) -> str:
    cleaned = re.sub(r"\s+", " ", redact_string(str(value or ""))).strip()
    return cleaned[:limit]


def _safe_markdown_label(value: str) -> str:
    return value.replace("[", "(").replace("]", ")").replace("\n", " ").strip()


class MemoryCardWriter:
    def __init__(self, config: Any) -> None:
        self.config = config

    def resolve_root(self, _project_root: Path) -> Path:
        if self.config.memory_root is not None:
            root = self.config.memory_root.expanduser()
            if root.is_symlink():
                raise ValueError("memory root cannot be a symlink")
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
            return root.resolve(strict=True)
        projects_root = Path.home() / ".claude" / "projects"
        projects_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if projects_root.is_symlink():
            raise ValueError("Claude projects root cannot be a symlink")
        project_dir = projects_root / _claude_project_key(REPO_ROOT)
        if project_dir.is_symlink():
            raise ValueError("agentOS memory project directory cannot be a symlink")
        project_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        root = project_dir / "memory"
        if root.is_symlink():
            raise ValueError("memory root cannot be a symlink")
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        resolved = root.resolve(strict=True)
        if not resolved.is_relative_to(projects_root.resolve(strict=True)):
            raise ValueError("memory root escapes Claude projects root")
        return resolved

    def status(self, project_root: Path | None = None) -> dict[str, Any]:
        if not self.config.memory_write_enabled:
            return {"enabled": False, "ready": False, "reason": "disabled", "backend": "claude-project-memory"}
        if project_root is None:
            return {"enabled": True, "ready": True, "reason": "agentos_dedicated_root", "backend": "claude-project-memory"}
        try:
            root = self.resolve_root(project_root)
        except (OSError, ValueError):
            return {"enabled": True, "ready": False, "reason": "memory_root_unavailable", "backend": "claude-project-memory"}
        return {"enabled": True, "ready": True, "reason": "ready", "backend": "claude-project-memory", "root": str(root)}

    def write(self, goal: dict[str, Any], retro_summary: str) -> dict[str, Any]:
        if not self.config.memory_write_enabled:
            raise ValueError("memory card writing is disabled")
        summary = _clean_inline(retro_summary, 2000)
        if len(summary) < 8:
            raise ValueError("memory card requires a concrete retro_summary")
        project_root = Path(str(goal["project_root"]))
        root = self.resolve_root(project_root)
        if root.is_symlink():
            raise ValueError("memory root cannot be a symlink")
        goal_id = str(goal["goal_id"])
        if not GOAL_ID_RE.fullmatch(goal_id):
            raise ValueError("memory card goal_id is invalid")
        slug = f"agentos-{goal_id}"
        card_path = root / f"{slug}.md"
        if card_path.is_symlink():
            raise ValueError("memory card target cannot be a symlink")
        title = _clean_inline(goal.get("redacted_title"), 180) or goal_id
        description = _clean_inline(summary, 240)
        body = (
            "---\n"
            f"name: {slug}\n"
            f"description: {json.dumps(description, ensure_ascii=False)}\n"
            "metadata:\n"
            "  node_type: memory\n"
            "  type: project\n"
            "  origin: agentos-cockpit\n"
            f"  goal_id: {goal_id}\n"
            "---\n\n"
            f"# {_safe_markdown_label(title)}\n\n"
            f"- goal_id: `{goal_id}`\n"
            f"- project_root: `{project_root}`\n"
            f"- route: `{_clean_inline(goal.get('route'), 80)}`\n"
            f"- risk: `{_clean_inline(goal.get('risk'), 80)}`\n"
            f"- filed_at: `{utc_now()}`\n\n"
            "## 复盘摘要\n\n"
            f"{summary}\n"
        ).encode("utf-8")
        index_path = root / "MEMORY.md"
        if index_path.is_symlink():
            raise ValueError("memory index cannot be a symlink")
        with locked(root / ".agentos-memory.lock"):
            if card_path.exists():
                existing = card_path.read_text(encoding="utf-8", errors="replace")
                if f"goal_id: {goal_id}" not in existing:
                    raise ValueError("memory card filename collision")
            else:
                atomic_write_bytes(card_path, body)
            index = index_path.read_text(encoding="utf-8") if index_path.exists() else "# Memory Index\n"
            entry = f"- [{_safe_markdown_label(title)}]({card_path.name}) — {description}"
            if f"]({card_path.name})" not in index:
                atomic_write_bytes(index_path, (index.rstrip() + "\n" + entry + "\n").encode("utf-8"))
        return {
            "backend": "claude-project-memory",
            "memory_key": slug,
            "memory_md_path": str(card_path),
            "index_path": str(index_path),
        }
