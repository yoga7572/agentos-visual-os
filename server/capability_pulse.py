from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from typing import Any


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _bucket(tool_name: str) -> tuple[str, str] | None:
    lower = tool_name.lower()
    if lower.startswith("mcp__") or lower.startswith("mcp."):
        return "mcp_calls", tool_name.split("__", 2)[1] if "__" in tool_name else tool_name
    if "hook" in lower:
        return "hook_hits", tool_name
    if lower == "skill" or lower.startswith("skill"):
        return "skill_calls", tool_name
    return None


class CapabilityPulse:
    def __init__(self) -> None:
        self._date = _today()
        self._counts: dict[str, dict[str, dict[str, Any]]] = {
            "skill_calls": defaultdict(lambda: {"count": 0, "last_ts": None}),
            "mcp_calls": defaultdict(lambda: {"count": 0, "last_ts": None}),
            "hook_hits": defaultdict(lambda: {"count": 0, "last_ts": None}),
        }

    def update(self, events: list[dict[str, Any]]) -> dict[str, Any]:
        current = _today()
        if current != self._date:
            self._date = current
            for bucket in self._counts.values():
                bucket.clear()
        for event in events:
            tool_name = event.get("last_tool_name") or event.get("tool_name")
            if not isinstance(tool_name, str) or not tool_name:
                continue
            target = _bucket(tool_name)
            if target is None:
                continue
            bucket_name, name = target
            row = self._counts[bucket_name][name]
            row["count"] += 1
            last_ts = event.get("last_activity_ts") or event.get("timestamp")
            if isinstance(last_ts, str) and last_ts:
                row["last_ts"] = last_ts[:120]
        return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        data: dict[str, Any] = {"date": self._date}
        for bucket_name, rows in self._counts.items():
            data[bucket_name] = [
                {"name": name, "count": int(row["count"]), "last_ts": row.get("last_ts")}
                for name, row in sorted(rows.items(), key=lambda item: (-int(item[1]["count"]), item[0]))
            ]
        return data
