from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ACTIVE_WINDOW_SECONDS = 600
RECENT_ENDED_LIMIT = 3
ATTENTION_RANK = {"waiting": 2, "stuck": 1, "none": 0}
STUCK_RUN_STATES = {"crashed", "failed"}
STUCK_PANEL_HEALTH = {"stale_heartbeat", "pid_dead"}


def _data(result: dict[str, Any] | None) -> dict[str, Any]:
    data = result.get("data") if isinstance(result, dict) else None
    return data if isinstance(data, dict) else {}


def _items(result: dict[str, Any] | None) -> list[dict[str, Any]]:
    items = _data(result).get("items")
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _text(value: Any, limit: int = 160) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:limit] if text else None


def _epoch_from_iso(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _epoch(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    return _epoch_from_iso(value)


def _ago_seconds(value: Any, now: float) -> int | None:
    epoch = _epoch(value)
    if epoch is None:
        return None
    return max(0, int(now - epoch))


def _row(
    *,
    host_kind: str,
    project: Any,
    short_id: Any,
    action_type: Any,
    tool_name: Any,
    last_epoch: float | None,
    started_value: Any,
    fanout: dict[str, Any] | None = None,
    attention: str = "none",
    attention_reason: Any = None,
    now: float,
) -> dict[str, Any]:
    return {
        "host_kind": host_kind,
        "project": _text(project),
        "short_id": _text(short_id, 80),
        "last_action": {
            "type": _text(action_type, 120),
            "tool_name": _text(tool_name, 120),
            "ago_seconds": max(0, int(now - last_epoch)) if last_epoch is not None else None,
        },
        "started_ago_seconds": _ago_seconds(started_value, now),
        "fanout": fanout or {"workflows": [], "agents": []},
        "attention": attention if attention in ATTENTION_RANK else "none",
        "attention_reason": _text(attention_reason, 200),
    }


def _fanout_by_session(result: dict[str, Any] | None) -> dict[tuple[str | None, str | None], dict[str, Any]]:
    grouped: dict[tuple[str | None, str | None], dict[str, Any]] = {}
    for item in _items(result):
        key = (_text(item.get("project")), _text(item.get("session_id"), 80))
        agents = []
        for agent in item.get("agents") if isinstance(item.get("agents"), list) else []:
            if isinstance(agent, dict):
                agents.append({"label": _text(agent.get("label_or_id") or agent.get("label"), 120), "growing": agent.get("growing") is True})
        workflows = []
        for workflow in item.get("workflows") if isinstance(item.get("workflows"), list) else []:
            if isinstance(workflow, dict):
                result_lines = workflow.get("result_lines")
                workflows.append({"name": _text(workflow.get("name"), 120), "result_lines": int(result_lines) if isinstance(result_lines, int) else None})
        grouped[key] = {"workflows": workflows, "agents": agents}
    return grouped


def _codex_project_from_basename(basename: Any) -> str | None:
    name = _text(basename, 160)
    if not name:
        return None
    stem = name.removesuffix(".events.jsonl").removesuffix(".jsonl")
    if stem.startswith("last-"):
        return None
    for sep in ("--", "__"):
        if sep in stem:
            prefix = stem.split(sep, 1)[0].strip()
            return prefix or None
    return None


def _run_project(item: dict[str, Any]) -> str | None:
    plan = _text(item.get("plan_id"), 120)
    if plan:
        return plan
    root = _text(item.get("runRoot"), 240)
    if not root:
        return None
    return Path(root).parent.name or None


def _recent_ended_item(host_kind: str, project: Any, short_id: Any, status: Any, ended_epoch: float | None, now: float) -> dict[str, Any]:
    return {
        "host_kind": host_kind,
        "project": _text(project),
        "short_id": _text(short_id, 80),
        "status": _text(status, 80),
        "ended_ago_seconds": max(0, int(now - ended_epoch)) if ended_epoch is not None else None,
    }


def build_fleet(source_cache: dict[str, dict[str, Any]], now: float | None = None) -> dict[str, Any]:
    """Build the fleet projection from scheduler cache only; never reads source files."""
    now = time.time() if now is None else now
    rows: list[dict[str, Any]] = []
    recent_ended: list[dict[str, Any]] = []
    fanout = _fanout_by_session(source_cache.get("fanout-live"))
    seen_fanout_keys: set[tuple[str | None, str | None]] = set()

    for item in _items(source_cache.get("cc-live")):
        project = _text(item.get("project"))
        session_id = _text(item.get("session_id"), 80)
        key = (project, session_id)
        seen_fanout_keys.add(key)
        attention = "waiting" if item.get("waiting_hint") is True else "none"
        rows.append(
            _row(
                host_kind="cc",
                project=project,
                short_id=session_id,
                action_type=item.get("last_event_type"),
                tool_name=item.get("last_tool_name"),
                last_epoch=_epoch(item.get("mtime")) or _epoch(item.get("last_activity_ts")),
                started_value=item.get("started_ts"),
                fanout=fanout.get(key),
                attention=attention,
                attention_reason="cc_live waiting_hint" if attention == "waiting" else None,
                now=now,
            )
        )

    for key, fanout_payload in fanout.items():
        if key in seen_fanout_keys:
            continue
        rows.append(
            _row(
                host_kind="cc",
                project=key[0],
                short_id=key[1],
                action_type="fanout_live",
                tool_name=None,
                last_epoch=None,
                started_value=None,
                fanout=fanout_payload,
                now=now,
            )
        )

    for item in _items(source_cache.get("codex-events")):
        mtime = _epoch(item.get("mtime"))
        if mtime is None:
            continue
        basename = item.get("basename")
        if now - mtime < ACTIVE_WINDOW_SECONDS:
            rows.append(
                _row(
                    host_kind="codex",
                    project=_codex_project_from_basename(basename),
                    short_id=_text(str(basename or "").removesuffix(".events.jsonl"), 80),
                    action_type="codex_event_file",
                    tool_name=None,
                    last_epoch=mtime,
                    started_value=None,
                    now=now,
                )
            )
        else:
            recent_ended.append(_recent_ended_item("codex", _codex_project_from_basename(basename), str(basename or "").removesuffix(".events.jsonl"), "stopped", mtime, now))

    for item in _items(source_cache.get("agentos-runs")):
        if item.get("platform_state") in {
            "NEEDS_CLARIFICATION",
            "PENDING_APPROVAL",
            "APPROVED",
            "COMPILE_FAILED",
            "COMPILE_BLOCKED",
            "READY_TO_LAUNCH",
            "READY_TO_RESUME",
            "AWAITING_MANUAL_START",
            "PROCESS_EXITED_UNVERIFIED",
            "REJECTED",
            "FILED",
            "ARCHIVED",
        }:
            continue
        state = _text(item.get("state"), 80)
        panel_health = _text(item.get("panel_health"), 80)
        stuck = state in STUCK_RUN_STATES or panel_health in STUCK_PANEL_HEALTH
        updated_epoch = _epoch(item.get("updated_at")) or _epoch(item.get("heartbeat_at"))
        if state == "completed":
            recent_ended.append(_recent_ended_item("plan_graph", _run_project(item), item.get("runTag"), state, updated_epoch, now))
            continue
        next_action = item.get("next_action") if isinstance(item.get("next_action"), dict) else {}
        rows.append(
            _row(
                host_kind="plan_graph",
                project=_run_project(item),
                short_id=item.get("runTag"),
                action_type=next_action.get("kind") or state,
                tool_name=None,
                last_epoch=updated_epoch,
                started_value=None,
                attention="stuck" if stuck else "none",
                attention_reason=state if state in STUCK_RUN_STATES else panel_health if panel_health in STUCK_PANEL_HEALTH else None,
                now=now,
            )
        )

    active_host_kinds = {row["host_kind"] for row in rows}
    for item in _items(source_cache.get("proc-probe")):
        raw_kind = item.get("host_kind")
        host_kind = "codex" if raw_kind == "codex_app" else _text(raw_kind, 40)
        if host_kind not in {"cc", "codex", "cursor"} or host_kind in active_host_kinds and host_kind != "cursor":
            continue
        rows.append(
            _row(
                host_kind=host_kind,
                project=None,
                short_id=f"pid-{item.get('pid')}" if item.get("pid") is not None else None,
                action_type="process_alive",
                tool_name=None,
                last_epoch=None,
                started_value=None,
                now=now,
            )
        )
        active_host_kinds.add(host_kind)

    rows.sort(
        key=lambda row: (
            ATTENTION_RANK.get(row.get("attention"), 0),
            -10**12 if row.get("last_action", {}).get("ago_seconds") is None else -int(row["last_action"]["ago_seconds"]),
        ),
        reverse=True,
    )
    recent_ended.sort(key=lambda item: item["ended_ago_seconds"] if item["ended_ago_seconds"] is not None else 10**12)
    return {
        "rows": rows,
        "recent_ended": recent_ended[:RECENT_ENDED_LIMIT],
        "collected_at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
    }
