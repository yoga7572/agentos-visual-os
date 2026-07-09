from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from server.contracts import SourceResult
from server.proc import ProcCompleted, ProcError, run_template

Runner = Callable[..., ProcCompleted]
PROJECT_LINE_RE = re.compile(r"^(?P<updated>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s+sessions=\s*(?P<sessions>\d+)\s+\(claude:\s*(?P<claude>\d+)\)\s+(?P<cwd>.+)$")
MAX_QUERY_CHARS = 100
MAX_EXCERPT_CHARS = 300


@dataclass(frozen=True)
class MemBucket:
    id: str
    cwd: str
    label: str
    updated: str
    sessions: int


def _bucket_id(cwd: str) -> str:
    return "b_" + hashlib.sha256(cwd.encode("utf-8")).hexdigest()[:12]


def _expand_cwd(cwd: str) -> str:
    if cwd == "~":
        return str(Path.home())
    if cwd.startswith("~/"):
        return str(Path.home() / cwd[2:])
    return cwd


def _parse_projects(stdout: str) -> list[MemBucket]:
    buckets: list[MemBucket] = []
    for line in stdout.splitlines():
        match = PROJECT_LINE_RE.match(line.strip())
        if not match:
            continue
        cwd = _expand_cwd(match.group("cwd"))
        buckets.append(
            MemBucket(
                id=_bucket_id(cwd),
                cwd=cwd,
                label=match.group("cwd"),
                updated=match.group("updated"),
                sessions=int(match.group("sessions")),
            )
        )
    return buckets


def _validate_query(q: str) -> str:
    if not isinstance(q, str):
        raise ValueError("q must be a string")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in q):
        raise ValueError("q contains control characters")
    q = q.strip()
    if not q:
        raise ValueError("q is empty")
    if q[0] == "-":
        raise ValueError("q must not start with '-'")
    if len(q) > MAX_QUERY_CHARS:
        raise ValueError("q is too long")
    return q


def _project_result(row: Any) -> dict[str, Any] | None:
    if not isinstance(row, dict):
        return None
    session = row.get("session") if isinstance(row.get("session"), dict) else {}
    excerpts: list[str] = []
    raw_excerpts = row.get("excerpts")
    if isinstance(raw_excerpts, list):
        for excerpt in raw_excerpts:
            if isinstance(excerpt, dict):
                snippet = excerpt.get("snippet")
            else:
                snippet = excerpt
            if isinstance(snippet, str):
                excerpts.append(snippet[:MAX_EXCERPT_CHARS])
    return {
        "session_id": session.get("id") if isinstance(session.get("id"), str) else None,
        "cwd": session.get("cwd") if isinstance(session.get("cwd"), str) else None,
        "updated": session.get("updated") if isinstance(session.get("updated"), str) else None,
        "score": row.get("score") if isinstance(row.get("score"), (int, float)) else None,
        "hit_count": row.get("hit_count") if isinstance(row.get("hit_count"), int) else 0,
        "excerpts": excerpts,
    }


class TrellisMemService:
    def __init__(self, runner: Runner = run_template, cache_ttl_seconds: int = 300) -> None:
        self.runner = runner
        self.cache_ttl_seconds = cache_ttl_seconds
        self._buckets: dict[str, MemBucket] = {}
        self._fetched_at = 0.0

    def refresh_buckets(self, force: bool = False) -> SourceResult:
        now = time.monotonic()
        if not force and self._buckets and now - self._fetched_at < self.cache_ttl_seconds:
            return self._buckets_result("trellis mem buckets cached")
        try:
            completed = self.runner("trellis_mem_projects")
        except ProcError as exc:
            return exc.to_source_result({"items": [], "count": 0})
        buckets = _parse_projects(completed.stdout)
        self._buckets = {bucket.id: bucket for bucket in buckets}
        self._fetched_at = now
        return self._buckets_result("trellis mem buckets collected")

    def _buckets_result(self, reason: str) -> SourceResult:
        items = [
            {"id": bucket.id, "label": bucket.label, "updated": bucket.updated, "sessions": bucket.sessions}
            for bucket in sorted(self._buckets.values(), key=lambda item: item.updated, reverse=True)
        ]
        data = {"items": items, "count": len(items)}
        if not items:
            return SourceResult.empty("no trellis mem buckets discovered", data=data)
        return SourceResult(status="ok", reason=reason, data=data)

    def search(self, bucket_id: str, q: str) -> SourceResult:
        if not self._buckets:
            buckets_result = self.refresh_buckets(force=True)
            if buckets_result.status == "error":
                return buckets_result
        bucket = self._buckets.get(bucket_id)
        if bucket is None:
            return SourceResult(status="error", error_code="permission_denied", reason="unknown trellis mem bucket id", data={"items": [], "count": 0})
        try:
            query = _validate_query(q)
        except ValueError as exc:
            return SourceResult(status="error", error_code="parse_error", reason=str(exc), data={"items": [], "count": 0})
        try:
            completed = self.runner("trellis_mem_search", cwd=bucket.cwd, query=query)
            loaded = json.loads(completed.stdout)
        except ProcError as exc:
            return exc.to_source_result({"items": [], "count": 0, "bucket": bucket_id})
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            return SourceResult(status="error", error_code="parse_error", reason=f"trellis mem JSON parse failed: {exc.__class__.__name__}", data={"items": [], "count": 0})
        if not isinstance(loaded, list):
            return SourceResult(status="error", error_code="parse_error", reason="trellis mem search JSON must be an array", data={"items": [], "count": 0})
        items = [item for item in (_project_result(row) for row in loaded) if item is not None]
        data = {"items": items, "count": len(items), "bucket": bucket_id, "query": query}
        if not items:
            return SourceResult.empty("trellis mem search returned no hits", data=data)
        return SourceResult(status="ok", reason="trellis mem search collected", data=data)


class TrellisMemAdapter:
    id = "trellis-mem"
    interval = 86400

    def collect(self) -> SourceResult:
        return SourceResult.empty("trellis mem is user-triggered; use buckets/search endpoints", data={"items": [], "count": 0})
