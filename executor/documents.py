from __future__ import annotations

import re
import time
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import yaml

from executor.io import atomic_write_json, sha256_file, utc_now
from executor.knowledge import ProjectDocumentIndex
from server.redact import redact_string


PROCESS_PART_RE = re.compile(r"^(?:scratchpad|\.reverse|\.codex|workbench|raw|drafts?|tmp|temp|research|audit(?:[-_].*)?)$", re.I)
ARCHIVE_PART_RE = re.compile(r"^_?archive(?:d)?$", re.I)
SSOT_NAME_RE = re.compile(r"(?:^|[-_.])(?:AGENTS|README|NOW|HANDOFF|SSOT|DESIGN-SSOT|ARCHITECTURE|CONTRIBUTING)(?:[-_.]|$)", re.I)
QUERY_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
EXCLUDED_PARTS = {".git", ".pytest_cache", ".venv", "venv", "node_modules", "vendor", "dist", "build"}
FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.S)
WIKI_LINK_RE = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|[^\]]+)?\]\]")
MARKDOWN_LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)(?:\s+[\"'][^\"']*[\"'])?\)")
SUPERSEDED_BODY_RE = re.compile(
    r"(?im)^\s*(?:status\s*[:：]\s*)?(?:superseded|deprecated|obsolete|已废弃|已作废)\b|"
    r"^\s*(?:superseded\s+by|replaced\s+by|已被.{0,12}(?:取代|替代)|由.{0,20}(?:取代|替代))\s*[:：]"
)
SUPERSEDED_VALUES = {"superseded", "deprecated", "obsolete", "stale", "archived", "retired", "废弃", "已废弃", "已作废"}
COMPLETED_VALUES = {"complete", "completed", "done", "closed", "resolved", "完成", "已完成", "已关闭"}
SSOT_VALUES = {"ssot", "canonical", "source-of-truth", "source_of_truth", "single-source-of-truth", "truth"}


def _frontmatter(text: str) -> dict[str, Any]:
    match = FRONTMATTER_RE.match(text)
    if not match:
        return {}
    try:
        loaded = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _metadata_values(metadata: dict[str, Any], *keys: str) -> set[str]:
    values: set[str] = set()
    for key in keys:
        value = metadata.get(key)
        items = value if isinstance(value, list) else [value]
        for item in items:
            if isinstance(item, (str, int, float)):
                normalized = str(item).strip().lower().replace(" ", "-")
                if normalized:
                    values.add(normalized)
    return values


def _truthy(value: Any) -> bool:
    return value is True or str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def content_signals(text: str, metadata: dict[str, Any] | None = None) -> dict[str, bool]:
    metadata = metadata if isinstance(metadata, dict) else _frontmatter(text)
    status_values = _metadata_values(metadata, "status", "state", "lifecycle")
    marker_values = _metadata_values(metadata, "type", "kind", "role", "tags") | status_values
    superseded_by = metadata.get("superseded_by", metadata.get("replaced_by"))
    superseded = bool(status_values & SUPERSEDED_VALUES) or bool(superseded_by) or any(
        _truthy(metadata.get(key)) for key in ("superseded", "deprecated", "obsolete")
    ) or bool(SUPERSEDED_BODY_RE.search(text[:200_000]))
    explicit_ssot = bool(marker_values & SSOT_VALUES) or any(
        _truthy(metadata.get(key)) for key in ("ssot", "canonical", "source_of_truth")
    )
    completed = bool(status_values & COMPLETED_VALUES)
    return {"superseded": superseded, "explicit_ssot": explicit_ssot, "completed": completed}


def classify_document(
    relative: Path,
    *,
    mtime: float,
    now: float | None = None,
    metadata: dict[str, Any] | None = None,
    text: str = "",
    incoming_references: int = 0,
) -> tuple[str, str]:
    parts = relative.parts
    if any(ARCHIVE_PART_RE.fullmatch(part) for part in parts):
        return "archived", "already under an archive directory"
    signals = content_signals(text, metadata)
    reference_note = f"; referenced by {incoming_references} document(s)" if incoming_references else ""
    if signals["superseded"]:
        return "stale", f"content/frontmatter explicitly marks this document superseded or deprecated{reference_note}"
    if signals["explicit_ssot"]:
        return "ssot", f"frontmatter explicitly marks this document as canonical/SSOT{reference_note}"
    if signals["completed"]:
        return "stale", f"frontmatter explicitly marks this document completed{reference_note}"
    if any(PROCESS_PART_RE.fullmatch(part) for part in parts[:-1]) or PROCESS_PART_RE.fullmatch(relative.stem):
        age_days = max(0.0, ((now or time.time()) - mtime) / 86400)
        if age_days >= 30:
            return "stale", f"process document inactive for {int(age_days)} days{reference_note}"
        return "process", f"path marks this as a process or audit document{reference_note}"
    if SSOT_NAME_RE.search(relative.name):
        return "ssot", f"filename is an explicit project truth or handoff anchor{reference_note}"
    return "formal", f"project document without a process/archive marker{reference_note}"


def _query_tokens(value: str) -> set[str]:
    normalized = re.sub(r"\s+", "", value.lower())
    ascii_words = set(re.findall(r"[a-z0-9_-]{2,}", value.lower()))
    cjk = "".join(re.findall(r"[\u4e00-\u9fff]", normalized))
    return ascii_words | {cjk[index : index + 2] for index in range(max(0, len(cjk) - 1))}


class DocumentGovernance:
    def __init__(self, config: Any, store: Any) -> None:
        self.config = config
        self.store = store
        self.semantic_index = ProjectDocumentIndex(config)

    def _markdown_files(self, project_root: str | Path) -> tuple[Path, list[Path], bool]:
        root = self.config.validate_project_root(project_root)
        rows: list[Path] = []
        truncated = False
        limit = max(100, min(int(self.config.document_scan_limit), 20000))
        for path in root.rglob("*.md"):
            if len(rows) >= limit:
                truncated = True
                break
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                relative = path.relative_to(root)
                if EXCLUDED_PARTS.intersection(relative.parts):
                    continue
                resolved = path.resolve(strict=True)
                if resolved.is_relative_to(root):
                    rows.append(resolved)
            except (OSError, ValueError):
                continue
        return root, rows, truncated

    @staticmethod
    def _read_markdown(path: Path) -> tuple[str, dict[str, Any]]:
        if path.stat().st_size > 2 * 1024 * 1024:
            return "", {}
        text = path.read_text(encoding="utf-8", errors="replace")
        return text, _frontmatter(text)

    @staticmethod
    def _incoming_references(root: Path, paths: list[Path], texts: dict[Path, str]) -> dict[Path, int]:
        canonical = {path.relative_to(root).as_posix().lower(): path for path in paths}
        aliases: dict[str, set[Path]] = defaultdict(set)
        for relative_name, path in canonical.items():
            relative = Path(relative_name)
            for alias in (relative_name, relative.with_suffix("").as_posix(), relative.name, relative.stem):
                aliases[alias.lower()].add(path)

        referenced_by: dict[Path, set[Path]] = defaultdict(set)
        for source, text in texts.items():
            source_relative = source.relative_to(root)
            targets = [(value, True) for value in WIKI_LINK_RE.findall(text)]
            targets.extend((value, False) for value in MARKDOWN_LINK_RE.findall(text))
            for raw_target, wiki_style in targets:
                target = unquote(raw_target.strip().strip("<>")).split("#", 1)[0].split("?", 1)[0]
                if not target or "://" in target or target.startswith(("mailto:", "data:")):
                    continue
                target = target.replace("\\", "/")
                if not wiki_style and not target.lower().endswith(".md"):
                    continue
                candidate_text = target if target.lower().endswith(".md") else f"{target}.md"
                try:
                    base = root if candidate_text.startswith("/") else root / source_relative.parent
                    resolved = (base / candidate_text.lstrip("/")).resolve(strict=False)
                    relative_target = resolved.relative_to(root).as_posix().lower()
                except (OSError, ValueError):
                    continue
                matched = canonical.get(relative_target)
                if matched is None:
                    alias_matches = aliases.get(target.lstrip("/").lower(), set())
                    if len(alias_matches) == 1:
                        matched = next(iter(alias_matches))
                if matched is not None and matched != source:
                    referenced_by[matched].add(source)
        return {path: len(referenced_by.get(path, set())) for path in paths}

    def audit(self, project_root: str | Path) -> dict[str, Any]:
        root, paths, truncated = self._markdown_files(project_root)
        counts = {key: 0 for key in ("ssot", "formal", "process", "stale", "archived")}
        samples = {key: [] for key in counts}
        candidates = []
        process_clusters: dict[str, int] = {}
        now = time.time()
        total_lines = 0
        texts: dict[Path, str] = {}
        metadata_by_path: dict[Path, dict[str, Any]] = {}
        for path in paths:
            try:
                text, metadata = self._read_markdown(path)
                texts[path] = text
                metadata_by_path[path] = metadata
            except OSError:
                texts[path] = ""
                metadata_by_path[path] = {}
        incoming = self._incoming_references(root, paths, texts)
        signal_counts = {"superseded": 0, "explicit_ssot": 0, "completed": 0, "referenced_documents": 0}
        for path in paths:
            try:
                stat = path.stat()
                relative = path.relative_to(root)
                text = texts.get(path, "")
                metadata = metadata_by_path.get(path, {})
                signals = content_signals(text, metadata)
                reference_count = incoming.get(path, 0)
                category, reason = classify_document(
                    relative,
                    mtime=stat.st_mtime,
                    now=now,
                    metadata=metadata,
                    text=text,
                    incoming_references=reference_count,
                )
                for signal, active in signals.items():
                    if active:
                        signal_counts[signal] += 1
                if reference_count:
                    signal_counts["referenced_documents"] += 1
                counts[category] += 1
                if len(samples[category]) < 12:
                    samples[category].append(str(relative))
                if category in {"process", "stale"}:
                    cluster = "/".join(relative.parts[:2]) if len(relative.parts) > 1 else relative.parts[0]
                    process_clusters[cluster] = process_clusters.get(cluster, 0) + 1
                    if len(candidates) < 1000:
                        candidates.append(
                            {
                                "path": str(relative),
                                "category": category,
                                "reason": reason,
                                "size": stat.st_size,
                                "mtime": stat.st_mtime,
                                "incoming_references": reference_count,
                                "signals": signals,
                                "recommended": category == "stale" and reference_count == 0,
                            }
                        )
                if text:
                    total_lines += text.count("\n")
                elif stat.st_size:
                    with path.open("rb") as handle:
                        total_lines += sum(chunk.count(b"\n") for chunk in iter(lambda: handle.read(128 * 1024), b""))
            except OSError:
                continue
        candidates.sort(
            key=lambda item: (
                0 if item["recommended"] else 1,
                0
                if item["path"].lower().startswith("scratchpad/") and "audit" in item["path"].lower()
                else 1
                if "audit" in item["path"].lower()
                else 2
                if item["category"] == "stale"
                else 3,
                item["path"],
            )
        )
        return {
            "project_root": str(root),
            "documents": len(paths),
            "lines": total_lines,
            "counts": counts,
            "samples": samples,
            "process_clusters": [
                {"path": path, "count": count}
                for path, count in sorted(process_clusters.items(), key=lambda item: (-item[1], item[0]))[:30]
            ],
            "archive_candidates": candidates,
            "content_signals": signal_counts,
            "truncated": truncated,
            "policy": "content-aware read-only classification; only unreferenced stale candidates are preselected and every move requires a separate irreversible goal gate",
        }

    def _bounded_search(self, project_root: str | Path, query: str, *, limit: int = 12) -> dict[str, Any]:
        query = str(query or "").strip()
        if not 2 <= len(query) <= 500 or QUERY_CONTROL_RE.search(query):
            raise ValueError("document query is invalid")
        root, paths, truncated = self._markdown_files(project_root)
        tokens = _query_tokens(query)
        results = []
        for path in paths:
            try:
                stat = path.stat()
                if stat.st_size > 2 * 1024 * 1024:
                    continue
                text = path.read_text(encoding="utf-8", errors="replace")
                haystack = f"{path.name}\n{text[:200000]}".lower()
                hits = sum(1 for token in tokens if token and token in haystack)
                exact = query.lower() in haystack
                if not hits and not exact:
                    continue
                position = haystack.find(query.lower()) if exact else min((haystack.find(token) for token in tokens if token in haystack), default=0)
                start = max(0, position - 120)
                snippet = re.sub(r"\s+", " ", text[start : start + 700]).strip()
                results.append(
                    {
                        "path": str(path.relative_to(root)),
                        "score": hits + (3 if exact else 0),
                        "snippet": redact_string(snippet)[:700],
                    }
                )
            except OSError:
                continue
        results.sort(key=lambda item: (-item["score"], item["path"]))
        return {
            "query": redact_string(query),
            "project_root": str(root),
            "mode": "bounded-local-text",
            "results": results[: max(1, min(int(limit), 30))],
            "truncated": truncated,
        }

    def search(self, project_root: str | Path, query: str, *, limit: int = 12) -> dict[str, Any]:
        index = self.semantic_index.status(project_root)
        if index.get("state") == "READY":
            try:
                return self.semantic_index.search(project_root, query, limit=limit)
            except ValueError:
                result = self._bounded_search(project_root, query, limit=limit)
                result["mode"] = "bounded-local-text-fallback"
                result["semantic_note"] = "the isolated QMD vector query failed; bounded text fallback is explicit"
                result["index"] = index
                return result
        result = self._bounded_search(project_root, query, limit=limit)
        result["index"] = index
        result["semantic_note"] = "build the isolated project index explicitly to enable vector search"
        return result

    def index_status(self, project_root: str | Path) -> dict[str, Any]:
        return self.semantic_index.status(project_root)

    def start_index(self, project_root: str | Path) -> dict[str, Any]:
        return self.semantic_index.start(project_root)

    def stop(self) -> None:
        self.semantic_index.stop()

    def create_archive_proposal(self, project_root: str | Path, relative_paths: list[str]) -> dict[str, Any]:
        root = self.config.validate_project_root(project_root)
        if not isinstance(relative_paths, list) or not 1 <= len(relative_paths) <= 200:
            raise ValueError("archive proposal requires 1-200 document paths")
        selected = []
        seen: set[str] = set()
        for raw in relative_paths:
            if not isinstance(raw, str) or not raw or len(raw) > 1000:
                raise ValueError("archive proposal path is invalid")
            candidate = root / raw
            if candidate.is_symlink():
                raise ValueError("archive proposal cannot target a symlink")
            path = candidate.resolve(strict=True)
            if not path.is_file() or path.suffix.lower() != ".md" or not path.is_relative_to(root):
                raise ValueError("archive proposal path escaped the project or is not markdown")
            relative = path.relative_to(root)
            if ".git" in relative.parts:
                raise ValueError("archive proposal cannot target .git")
            text, metadata = self._read_markdown(path)
            category, reason = classify_document(relative, mtime=path.stat().st_mtime, metadata=metadata, text=text)
            if category not in {"process", "stale"}:
                raise ValueError(f"archive proposal refuses non-process document: {relative}")
            if str(relative) in seen:
                raise ValueError(f"archive proposal contains a duplicate document: {relative}")
            seen.add(str(relative))
            selected.append(
                {
                    "path": str(relative),
                    "category": category,
                    "reason": reason,
                    "sha256": sha256_file(path),
                    "bytes": path.stat().st_size,
                }
            )
        raw_goal = f"归档项目过程文档：先复核 {len(selected)} 个候选，再把获批文件移动到 _archive；不得删除，必须等待不可逆 gate"
        created = self.store.create(raw_goal, root)
        goal_id = created["goal_id"]
        goal_dir = self.store.goal_dir(goal_id)
        proposal_path = goal_dir / "document-archive-proposal.json"
        atomic_write_json(
            proposal_path,
            {
                "schema_version": "agentos.document-archive-proposal.v1",
                "created_at": utc_now(),
                "project_root": str(root),
                "destination": "_archive/agentos-proposed/",
                "mode": "move-only-after-human-gate",
                "documents": selected,
            },
        )
        proposal_sha256 = sha256_file(proposal_path)
        plan = created.get("plan_draft")
        if not isinstance(plan, dict):
            raise ValueError("archive proposal did not create a reviewable plan")
        for node in plan.get("nodes", []):
            if not isinstance(node, dict):
                continue
            brief = node.get("brief") if isinstance(node.get("brief"), dict) else {}
            brief["context"] = f"Read the validated proposal at {proposal_path}.\n{brief.get('context', '')}"
            constraints = brief.get("constraints") if isinstance(brief.get("constraints"), list) else []
            brief["constraints"] = [
                "Never delete documents. Move only listed files after the irreversible gate and preserve relative provenance.",
                *constraints,
            ]
            node["brief"] = brief
            if node.get("id") == "apply_operation":
                node["deterministic_action"] = {
                    "kind": "document-archive-move-v1",
                    "proposal_path": str(proposal_path),
                    "proposal_sha256": proposal_sha256,
                }
        updated = self.store.update_plan(goal_id, plan, created["plan_sha256"])
        self.store.record_event(
            goal_id,
            actor="human",
            action="documents.archive_proposal_created",
            artifact_path=proposal_path,
            details={"document_count": len(selected), "execution": "goal-gate-only"},
        )
        return updated
