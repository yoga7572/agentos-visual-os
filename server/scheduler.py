from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import Any

from server.contracts import SourceResult
from server.registry import Adapter, SourceDefinition


def _empty_source(source: SourceDefinition, limit: int | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": source.id,
        "name": source.name,
        "adapter": source.adapter,
        "items": [],
    }
    if limit is not None:
        data["limit"] = limit
    if source.id == "claude-sessions":
        data.update({"building": True, "project_count": 0, "session_file_count": 0, "memory_file_count": 0})
        return SourceResult.empty("claude sessions index building in background", data=data).to_dict()
    return SourceResult.empty("adapter not collected yet", data=data).to_dict()


def _exception_result(exc: BaseException) -> SourceResult:
    if isinstance(exc, PermissionError):
        error_code = "permission_denied"
    elif isinstance(exc, TimeoutError):
        error_code = "timeout"
    else:
        error_code = "parse_error"
    return SourceResult(
        status="error",
        error_code=error_code,
        reason=f"{exc.__class__.__name__}: {exc}",
        partial=False,
        data={"items": [], "count": 0},
    )


def overview_summary(results: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"ok_count": 0, "degraded_count": 0, "error_count": 0, "empty_count": 0}
    for result in results:
        status = result.get("status")
        if status == "ok":
            counts["ok_count"] += 1
        elif status == "error":
            counts["error_count"] += 1
        elif status == "degraded" or result.get("partial") is True:
            counts["degraded_count"] += 1
        elif status == "empty":
            counts["empty_count"] += 1
    return counts


class SourceScheduler:
    def __init__(self, sources: list[SourceDefinition], adapters: dict[str, Adapter]) -> None:
        self.sources = sources
        self.adapters = adapters
        self._cache: dict[str, dict[str, Any]] = {source.id: _empty_source(source) for source in sources}
        self._tasks: list[asyncio.Task[None]] = []
        self._stopping = asyncio.Event()

    async def collect_once(self, source_id: str) -> None:
        adapter = self.adapters[source_id]
        try:
            result = await asyncio.to_thread(adapter.collect)
        except BaseException as exc:
            result = _exception_result(exc)
        payload = result.to_dict()
        source = next(item for item in self.sources if item.id == source_id)
        if isinstance(payload.get("data"), dict):
            payload["data"].setdefault("id", source.id)
            payload["data"].setdefault("name", source.name)
            payload["data"].setdefault("adapter", source.adapter)
        self._cache[source_id] = payload

    async def collect_initial(self) -> None:
        for source_id in self.adapters:
            await self.collect_once(source_id)

    async def _loop(self, source_id: str) -> None:
        adapter = self.adapters[source_id]
        while not self._stopping.is_set():
            await self.collect_once(source_id)
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=adapter.interval)
            except asyncio.TimeoutError:
                continue

    async def start(self) -> None:
        self._stopping.clear()
        self._tasks = [asyncio.create_task(self._loop(source_id)) for source_id in self.adapters]

    async def stop(self) -> None:
        self._stopping.set()
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

    def overview(self) -> dict[str, Any]:
        sources = [deepcopy(self._cache[source.id]) for source in self.sources]
        return {"summary": overview_summary(sources), "sources": sources}

    def source(self, source_id: str) -> dict[str, Any]:
        return deepcopy(self._cache[source_id])
