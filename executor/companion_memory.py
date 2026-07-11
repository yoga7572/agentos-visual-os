from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Any

from executor.io import atomic_write_bytes, atomic_write_json, create_json_once, read_json, sha256_file, utc_now
from server.redact import redact_string


PROPOSAL_ID_RE = re.compile(r"^m-g-[a-z0-9-]{5,60}$")
ITEM_ID_RE = re.compile(r"^k-[a-f0-9]{12}$")
URL_RE = re.compile(r"https?://[^\s<>()\[\]{}\"']{4,1000}")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
INJECTION_RE = re.compile(
    r"(?:<script|\{\{|\$\{|ignore\s+previous\s+instructions|begin\s+(?:system|assistant)\s+prompt)",
    re.I,
)
MAX_SOURCE_BYTES = 4 * 1024 * 1024


def _first_nonempty(text: str) -> str:
    return next((line.strip() for line in text.lstrip("\ufeff").splitlines() if line.strip()), "")


def _clean_text(value: Any, *, limit: int = 1000) -> str:
    text = re.sub(r"\s+", " ", redact_string(str(value or ""))).strip()
    if CONTROL_RE.search(text) or INJECTION_RE.search(text):
        return ""
    return text[:limit]


def _candidate_lines(text: str) -> list[str]:
    candidates = []
    paragraph = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            if paragraph:
                candidates.append(" ".join(paragraph))
                paragraph = []
            continue
        if line.startswith(("#", "```", "|", ">")):
            continue
        if re.match(r"^(?:[-*+] |\d+[.)] )", line):
            line = re.sub(r"^(?:[-*+] |\d+[.)] )", "", line).strip()
            if line:
                candidates.append(line)
            continue
        paragraph.append(line)
    if paragraph:
        candidates.append(" ".join(paragraph))
    result = []
    for value in candidates:
        clean = _clean_text(value)
        if 20 <= len(clean) <= 1000 and clean not in result:
            result.append(clean)
        if len(result) >= 10:
            break
    return result


class CompanionMemoryProposals:
    def __init__(self, config: Any, store: Any, memory_writer: Any) -> None:
        self.config = config
        self.store = store
        self.memory_writer = memory_writer
        self.root = config.data_root / "companion" / "memory-proposals"

    def _state_root(self, state: str) -> Path:
        if state not in {"pending", "approved", "rejected"}:
            raise ValueError("memory proposal state is invalid")
        root = self.root / state
        if root.is_symlink():
            raise ValueError("memory proposal root cannot be a symlink")
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        return root

    def _path(self, proposal_id: str, state: str = "pending") -> Path:
        if not PROPOSAL_ID_RE.fullmatch(proposal_id):
            raise ValueError("memory proposal id is invalid")
        return self._state_root(state) / f"{proposal_id}.json"

    def list(self) -> dict[str, Any]:
        proposals = []
        for state in ("pending", "approved", "rejected"):
            root = self._state_root(state)
            for path in sorted(root.glob("m-g-*.json"), reverse=True):
                try:
                    if path.is_symlink() or path.stat().st_size > 512 * 1024:
                        continue
                    value = read_json(path, max_bytes=512 * 1024)
                    if isinstance(value, dict) and value.get("status") == state:
                        proposals.append(value)
                except (OSError, ValueError):
                    continue
        proposals.sort(key=lambda item: str(item.get("updated_at") or item.get("created_at") or ""), reverse=True)
        return {"proposals": proposals[:500], "pending_count": sum(item.get("status") == "pending" for item in proposals)}

    def _source(self, goal_id: str, goal_dir: Path, path: Path) -> dict[str, Any]:
        if path.is_symlink() or not path.is_file() or path.stat().st_size <= 0 or path.stat().st_size > MAX_SOURCE_BYTES:
            raise ValueError("memory proposal source artifact is invalid")
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(goal_dir.resolve(strict=True)):
            raise ValueError("memory proposal source escaped the goal directory")
        return {
            "run_id": goal_id,
            "artifact_path": str(resolved.relative_to(goal_dir.resolve(strict=True))),
            "sha256": sha256_file(resolved),
            "observed_at": utc_now(),
        }

    def ensure_for_goal(self, goal_id: str) -> dict[str, Any] | None:
        if not self.config.companion_writeback_enabled:
            return None
        proposal_id = f"m-{goal_id}"
        pending = self._path(proposal_id)
        for state in ("approved", "rejected"):
            archived = self._path(proposal_id, state)
            if archived.exists():
                return read_json(archived, max_bytes=512 * 1024)
        if pending.exists():
            return read_json(pending, max_bytes=512 * 1024)
        goal = self.store.get(goal_id, include_plan=True)
        effective = (goal.get("runtime") or {}).get("effective_state") or goal.get("state")
        if effective != "COMPLETED":
            raise ValueError("only a completed goal can produce a memory draft")
        plan = goal.get("plan") if isinstance(goal.get("plan"), dict) else {}
        nodes = plan.get("nodes") if isinstance(plan.get("nodes"), list) else []
        synthesis_ids = [str(node.get("id")) for node in nodes if str(node.get("id")) == "synthesize"]
        if not synthesis_ids:
            synthesis_ids = [str(node.get("id")) for node in nodes if str(node.get("id", "")).startswith("synthesize")]
        critic_ids = [str(node.get("id")) for node in nodes if node.get("is_critic") is True]
        if not synthesis_ids or not critic_ids:
            return None
        runtime = goal.get("runtime") if isinstance(goal.get("runtime"), dict) else {}
        run_root_value = runtime.get("run_root")
        if not isinstance(run_root_value, str):
            return None
        goal_dir = self.store.goal_dir(goal_id)
        run_root = Path(run_root_value)
        if run_root.is_symlink() or not run_root.resolve(strict=True).is_relative_to(goal_dir.resolve(strict=True)):
            raise ValueError("memory proposal run root is invalid")
        synthesis_path = run_root / f"{synthesis_ids[0]}.md"
        critic_path = run_root / f"{critic_ids[-1]}.md"
        synthesis_source = self._source(goal_id, goal_dir, synthesis_path)
        critic_source = self._source(goal_id, goal_dir, critic_path)
        synthesis_text = synthesis_path.read_text(encoding="utf-8", errors="replace")
        critic_text = critic_path.read_text(encoding="utf-8", errors="replace")
        if not re.fullmatch(r"(?:#{1,6}\s*)?PASS", _first_nonempty(critic_text)):
            raise ValueError("memory proposal requires a terminal Critic PASS artifact")
        items = []
        for text, source in ((synthesis_text, synthesis_source), (critic_text, critic_source)):
            for candidate in _candidate_lines(text):
                digest = hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:12]
                item = {"id": f"k-{digest}", "text": candidate, "provenance": [dict(source)]}
                urls = URL_RE.findall(candidate)
                if urls:
                    item["provenance"][0]["url"] = urls[0]
                    item["provenance"][0]["accessed_at"] = utc_now()[:10]
                if item["id"] not in {row["id"] for row in items}:
                    items.append(item)
                if len(items) >= 10:
                    break
            if len(items) >= 10:
                break
        if not items:
            return None
        proposal = {
            "schema_version": "agentos.memory-proposal.v1",
            "proposal_id": proposal_id,
            "goal_id": goal_id,
            "status": "pending",
            "title": _clean_text(goal.get("redacted_title"), limit=180) or goal_id,
            "items": items,
            "source_artifacts": [synthesis_source, critic_source],
            "self_check": {"passed": True, "provenance_complete": True, "redaction_checked": True},
            "created_at": utc_now(),
            "updated_at": utc_now(),
        }
        self._validate(proposal, goal_dir=goal_dir, verify_sources=True)
        try:
            create_json_once(pending, proposal)
        except FileExistsError:
            return read_json(pending, max_bytes=512 * 1024)
        preview = self._preview(proposal)
        atomic_write_bytes(pending.with_suffix(".md"), preview.encode("utf-8"))
        self.store.record_event(
            goal_id,
            actor="system",
            action="companion.memory_draft_staged",
            artifact_path=pending,
            details={"proposal_id": proposal_id, "item_count": len(items)},
        )
        return proposal

    def _validate(self, proposal: dict[str, Any], *, goal_dir: Path, verify_sources: bool) -> None:
        if proposal.get("schema_version") != "agentos.memory-proposal.v1" or not PROPOSAL_ID_RE.fullmatch(str(proposal.get("proposal_id") or "")):
            raise ValueError("memory proposal schema is invalid")
        items = proposal.get("items") if isinstance(proposal.get("items"), list) else []
        if not 1 <= len(items) <= 12:
            raise ValueError("memory proposal must contain 1-12 items")
        seen = set()
        for item in items:
            item_id = str(item.get("id") or "") if isinstance(item, dict) else ""
            text = _clean_text(item.get("text") if isinstance(item, dict) else "")
            provenance = item.get("provenance") if isinstance(item, dict) and isinstance(item.get("provenance"), list) else []
            if not ITEM_ID_RE.fullmatch(item_id) or item_id in seen or len(text) < 8 or not provenance:
                raise ValueError("memory proposal item failed self-check")
            seen.add(item_id)
            for source in provenance:
                if not isinstance(source, dict):
                    raise ValueError("memory proposal provenance is invalid")
                relative = Path(str(source.get("artifact_path") or ""))
                if source.get("run_id") != proposal.get("goal_id") or relative.is_absolute() or ".." in relative.parts:
                    raise ValueError("memory proposal provenance is invalid")
                if verify_sources:
                    path = (goal_dir / relative).resolve(strict=True)
                    if not path.is_relative_to(goal_dir.resolve(strict=True)) or sha256_file(path) != source.get("sha256"):
                        raise ValueError("memory proposal provenance changed after drafting")

    @staticmethod
    def _preview(proposal: dict[str, Any]) -> str:
        lines = [f"# 待批蒸馏卡 · {proposal['goal_id']}", "", "> 暂存草稿；未写入 memory 主库。", ""]
        for item in proposal["items"]:
            lines.append(f"- [{item['id']}] {item['text']}")
            for source in item["provenance"]:
                lines.append(f"  - provenance: `{source['artifact_path']}` · `{source['sha256']}`")
        return "\n".join(lines).rstrip() + "\n"

    def approve(self, proposal_id: str, *, edited_items: list[dict[str, str]] | None, approved_by: str) -> dict[str, Any]:
        if approved_by != "user":
            raise ValueError("memory proposal approval requires the user")
        pending = self._path(proposal_id)
        if not pending.is_file() or pending.is_symlink():
            raise ValueError("pending memory proposal does not exist")
        proposal = read_json(pending, max_bytes=512 * 1024)
        goal = self.store.get(str(proposal.get("goal_id") or ""), include_plan=True)
        goal_dir = self.store.goal_dir(goal["goal_id"])
        if edited_items is not None:
            originals = {item["id"]: item for item in proposal.get("items", []) if isinstance(item, dict)}
            if not 1 <= len(edited_items) <= 12:
                raise ValueError("edited memory proposal must keep 1-12 items")
            selected = []
            for edit in edited_items:
                item_id = str(edit.get("id") or "") if isinstance(edit, dict) else ""
                if item_id not in originals or item_id in {row["id"] for row in selected}:
                    raise ValueError("edited memory item id is invalid")
                text = _clean_text(edit.get("text"))
                if len(text) < 8:
                    raise ValueError("edited memory item text is invalid")
                selected.append({**originals[item_id], "text": text})
            proposal["items"] = selected
        self._validate(proposal, goal_dir=goal_dir, verify_sources=True)
        proposal.update({"status": "approved", "approved_by": "user", "approved_at": utc_now(), "updated_at": utc_now()})
        card = self.memory_writer.write_distilled(goal, proposal)
        proposal["memory"] = card
        atomic_write_json(pending, proposal)
        target = self._path(proposal_id, "approved")
        os.replace(pending, target)
        preview = pending.with_suffix(".md")
        if preview.exists() and not preview.is_symlink():
            os.replace(preview, target.with_suffix(".md"))
        self.store.record_event(
            goal["goal_id"],
            actor="human",
            action="companion.memory_proposal_approved",
            artifact_path=Path(card["memory_md_path"]),
            details={"proposal_id": proposal_id, "item_count": len(proposal["items"])},
        )
        return proposal

    def reject(self, proposal_id: str, *, rationale: str, rejected_by: str) -> dict[str, Any]:
        if rejected_by != "user" or not (8 <= len(rationale.strip()) <= 2000):
            raise ValueError("memory proposal rejection requires a concrete user rationale")
        pending = self._path(proposal_id)
        if not pending.is_file() or pending.is_symlink():
            raise ValueError("pending memory proposal does not exist")
        proposal = read_json(pending, max_bytes=512 * 1024)
        proposal.update(
            {
                "status": "rejected",
                "rejected_by": "user",
                "rejected_at": utc_now(),
                "rejection_rationale": _clean_text(rationale, limit=2000),
                "updated_at": utc_now(),
            }
        )
        atomic_write_json(pending, proposal)
        target = self._path(proposal_id, "rejected")
        os.replace(pending, target)
        preview = pending.with_suffix(".md")
        if preview.exists() and not preview.is_symlink():
            os.replace(preview, target.with_suffix(".md"))
        self.store.record_event(
            str(proposal["goal_id"]),
            actor="human",
            action="companion.memory_proposal_rejected",
            artifact_path=target,
            details={"proposal_id": proposal_id},
        )
        return proposal
