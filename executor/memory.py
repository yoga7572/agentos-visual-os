from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from executor.config import REPO_ROOT
from executor.io import atomic_write_bytes, locked, utc_now
from server.redact import redact_string


GOAL_ID_RE = re.compile(r"^g-[a-z0-9-]{5,60}$")
ITEM_ID_RE = re.compile(r"^k-[a-f0-9]{12}$")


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
            resolved = root.resolve(strict=True)
            self._reject_handwritten_root(resolved)
            return resolved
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
        self._reject_handwritten_root(resolved)
        return resolved

    @staticmethod
    def _reject_handwritten_root(root: Path) -> None:
        handwritten = Path.home() / ".claude" / "projects" / _claude_project_key(REPO_ROOT.parent) / "memory"
        if root == handwritten.resolve(strict=False) or root.is_relative_to(handwritten.resolve(strict=False)):
            raise ValueError("user handwritten project memory is never writable by AgentOS")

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

    def write_distilled(self, goal: dict[str, Any], proposal: dict[str, Any]) -> dict[str, Any]:
        if not self.config.memory_write_enabled:
            raise ValueError("memory card writing is disabled")
        goal_id = str(goal.get("goal_id") or "")
        if not GOAL_ID_RE.fullmatch(goal_id) or proposal.get("goal_id") != goal_id:
            raise ValueError("distilled card goal identity is invalid")
        items = proposal.get("items") if isinstance(proposal.get("items"), list) else []
        if not 1 <= len(items) <= 12:
            raise ValueError("distilled card requires 1-12 approved items")
        root = self.resolve_root(Path(str(goal["project_root"])))
        slug = f"agentos-distilled-{goal_id}"
        card_path = root / f"{slug}.md"
        index_path = root / "MEMORY.md"
        if card_path.is_symlink() or index_path.is_symlink():
            raise ValueError("memory target cannot be a symlink")
        title = _clean_inline(proposal.get("title") or goal.get("redacted_title"), 180) or goal_id
        lines = [
            "---",
            f"name: {slug}",
            f"description: {json.dumps(_clean_inline(title, 240), ensure_ascii=False)}",
            "metadata:",
            "  node_type: memory",
            "  type: project",
            "  origin: agentos-companion-approved",
            f"  goal_id: {goal_id}",
            f"  proposal_id: {proposal.get('proposal_id')}",
            "---",
            "",
            f"# {_safe_markdown_label(title)}",
            "",
            f"- goal_id: `{goal_id}`",
            f"- approved_at: `{proposal.get('approved_at') or utc_now()}`",
            "",
            "## 可复用增量",
            "",
        ]
        for item in items:
            item_id = str(item.get("id") or "")
            text = _clean_inline(item.get("text"), 1000)
            provenance = item.get("provenance") if isinstance(item.get("provenance"), list) else []
            if not ITEM_ID_RE.fullmatch(item_id) or len(text) < 8 or not provenance:
                raise ValueError("distilled item failed self-check")
            lines.append(f"- [{item_id}] {text}")
            for source in provenance:
                if not isinstance(source, dict) or source.get("run_id") != goal_id or not source.get("artifact_path"):
                    raise ValueError("distilled item provenance is invalid")
                source_label = _clean_inline(source.get("artifact_path"), 500)
                source_sha = _clean_inline(source.get("sha256"), 64)
                lines.append(f"  - provenance: `{source_label}` · sha256 `{source_sha}`")
                if source.get("url"):
                    lines.append(
                        f"  - external: {_clean_inline(source.get('url'), 1000)} · accessed `{_clean_inline(source.get('accessed_at'), 20)}`"
                    )
        body = ("\n".join(lines).rstrip() + "\n").encode("utf-8")
        with locked(root / ".agentos-memory.lock"):
            if card_path.exists():
                existing = card_path.read_text(encoding="utf-8", errors="replace")
                if f"proposal_id: {proposal.get('proposal_id')}" not in existing:
                    raise ValueError("distilled memory filename collision")
            else:
                atomic_write_bytes(card_path, body)
            index = index_path.read_text(encoding="utf-8") if index_path.exists() else "# Memory Index\n"
            entry = f"- [{_safe_markdown_label(title)}]({card_path.name}) — approved distilled deltas from {goal_id}"
            if f"]({card_path.name})" not in index:
                atomic_write_bytes(index_path, (index.rstrip() + "\n" + entry + "\n").encode("utf-8"))
        return {
            "backend": "claude-project-memory",
            "memory_key": slug,
            "memory_md_path": str(card_path),
            "index_path": str(index_path),
        }
