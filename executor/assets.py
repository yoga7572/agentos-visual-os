from __future__ import annotations

import json
import plistlib
import re
import time
from xml.parsers.expat import ExpatError
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable

from executor.config import ExecutorConfig
from executor.io import read_json
from server.adapters.hooks import HooksAdapter
from server.adapters.mcp_config import McpConfigAdapter
from server.adapters.skills import SkillsAdapter
from server.adapters.trellis_tasks import TrellisTasksAdapter
from server.redact import redact_string


SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,160}$")
THIRTY_DAYS = 30 * 86400
MAX_PLIST_BYTES = 1024 * 1024


def _tool_uses(value: Any) -> Iterable[dict[str, Any]]:
    if not isinstance(value, dict):
        return []
    message = value.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("content"), list):
        return []
    return [item for item in message["content"] if isinstance(item, dict) and item.get("type") == "tool_use"]


def scan_usage(
    root: Path = Path.home() / ".claude" / "projects",
    *,
    now: float | None = None,
    max_files: int = 2000,
    max_bytes: int = 64 * 1024 * 1024,
) -> dict[str, Any]:
    now = time.time() if now is None else now
    cutoff = now - THIRTY_DAYS
    candidates: list[Path] = []
    if root.is_dir():
        for path in root.glob("*/*.jsonl"):
            try:
                if path.stat().st_mtime >= cutoff:
                    candidates.append(path)
            except OSError:
                continue
    candidates.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    counters: dict[str, Counter[str]] = {"skills": Counter(), "mcp": Counter(), "tools": Counter()}
    last_used: dict[str, dict[str, float]] = defaultdict(dict)
    bytes_seen = 0
    files_seen = 0
    partial = False
    for path in candidates[:max_files]:
        try:
            stat = path.stat()
            if bytes_seen + stat.st_size > max_bytes:
                partial = True
                break
            files_seen += 1
            bytes_seen += stat.st_size
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    for use in _tool_uses(event):
                        name = use.get("name")
                        if not isinstance(name, str) or not SAFE_NAME_RE.fullmatch(name):
                            continue
                        counters["tools"][name] += 1
                        last_used["tools"][name] = max(last_used["tools"].get(name, 0), stat.st_mtime)
                        if name.startswith("mcp__"):
                            server = name.split("__", 2)[1] if "__" in name else name
                            if SAFE_NAME_RE.fullmatch(server):
                                counters["mcp"][server] += 1
                                last_used["mcp"][server] = max(last_used["mcp"].get(server, 0), stat.st_mtime)
                        if name.lower() == "skill":
                            inputs = use.get("input")
                            skill = inputs.get("skill") if isinstance(inputs, dict) else None
                            if isinstance(skill, str) and SAFE_NAME_RE.fullmatch(skill):
                                counters["skills"][skill] += 1
                                last_used["skills"][skill] = max(last_used["skills"].get(skill, 0), stat.st_mtime)
        except OSError:
            partial = True
            continue
    if len(candidates) > max_files:
        partial = True
    return {
        "window_days": 30,
        "files_seen": files_seen,
        "bytes_seen": bytes_seen,
        "partial": partial,
        "counts": {kind: dict(rows) for kind, rows in counters.items()},
        "last_used": {kind: rows for kind, rows in last_used.items()},
    }


def scan_launch_agents(root: Path = Path.home() / "Library" / "LaunchAgents") -> list[dict[str, Any]]:
    rows = []
    if not root.is_dir():
        return rows
    for path in sorted(root.glob("*.plist"))[:500]:
        try:
            if path.is_symlink() or path.stat().st_size > MAX_PLIST_BYTES:
                continue
            with path.open("rb") as handle:
                value = plistlib.load(handle)
            if not isinstance(value, dict):
                continue
            label = value.get("Label") if isinstance(value.get("Label"), str) else path.stem
            program = value.get("Program") if isinstance(value.get("Program"), str) else None
            if program is None and isinstance(value.get("ProgramArguments"), list) and value["ProgramArguments"]:
                first = value["ProgramArguments"][0]
                program = first if isinstance(first, str) else None
            schedule = "manual"
            if "StartInterval" in value:
                schedule = "interval"
            elif "StartCalendarInterval" in value:
                schedule = "calendar"
            elif value.get("RunAtLoad") is True:
                schedule = "run-at-load"
            rows.append(
                {
                    "label": redact_string(label)[:200],
                    "program_basename": redact_string(Path(program).name)[:160] if program else None,
                    "schedule": schedule,
                    "state": "declared_health_unknown",
                }
            )
        except (OSError, plistlib.InvalidFileException, ExpatError, ValueError, TypeError):
            continue
    return rows


def merge_launchd_observations(rows: list[dict[str, Any]], status: dict[str, Any] | None) -> list[dict[str, Any]]:
    items = status.get("items") if isinstance(status, dict) and isinstance(status.get("items"), dict) else {}
    merged = []
    for row in rows:
        value = dict(row)
        observation = items.get(row.get("label"))
        if isinstance(observation, dict):
            probe_state = observation.get("probe_state")
            last_exit = observation.get("last_exit_code")
            runtime_state = observation.get("runtime_state")
            if probe_state == "observed" and str(runtime_state).lower() == "running":
                health = "running"
            elif probe_state == "observed" and isinstance(last_exit, int) and last_exit != 0:
                health = "exit_nonzero_observed"
            elif probe_state == "observed" and last_exit == 0:
                health = "last_exit_zero"
            elif probe_state == "observed":
                health = "loaded_observed"
            elif probe_state == "not_loaded":
                health = "not_loaded_observed"
            else:
                health = "probe_unavailable"
            value.update(
                {
                    "state": health,
                    "runtime_state": runtime_state,
                    "pid": observation.get("pid"),
                    "last_exit_code": last_exit,
                    "runs": observation.get("runs"),
                    "runtime_observed_at": observation.get("observed_at"),
                    "probe_state": probe_state,
                }
            )
        merged.append(value)
    return merged


class AssetInventory:
    def __init__(self, config: ExecutorConfig, store: Any) -> None:
        self.config = config
        self.store = store

    def collect(self) -> dict[str, Any]:
        usage = scan_usage()
        skills_result = SkillsAdapter().collect()
        mcp_result = McpConfigAdapter().collect()
        hooks_result = HooksAdapter().collect()
        trellis_result = TrellisTasksAdapter().collect()
        skill_counts = usage["counts"]["skills"]
        skill_last = usage["last_used"]["skills"]
        skills = []
        for item in skills_result.data.get("items", []):
            name = item.get("name") or item.get("dir_name")
            count = int(skill_counts.get(name, 0))
            skills.append(
                {
                    "name": name,
                    "dir_name": item.get("dir_name"),
                    "calls_30d": count,
                    "last_used_epoch": skill_last.get(name),
                    "health": "active" if count else "not_observed_in_sample" if usage["partial"] else "idle_30d",
                    "actions": [{"kind": "skill.run", "label": "生成执行计划", "requires_goal_approval": True}],
                }
            )
        mcp_counts = usage["counts"]["mcp"]
        mcp = []
        for item in mcp_result.data.get("items", []):
            name = item.get("name")
            count = int(mcp_counts.get(name, 0))
            mcp.append(
                {
                    "name": name,
                    "type": item.get("type"),
                    "host": item.get("url_host"),
                    "calls_30d": count,
                    "health": "observed" if count else "declared_unobserved",
                    "actions": [{"kind": "mcp.probe", "label": "生成探活计划", "requires_goal_approval": True}],
                }
            )
        trellis_items = trellis_result.data.get("items", [])
        incomplete = [item for item in trellis_items if str(item.get("status", "")).lower() not in {"done", "completed", "archived"}]
        for item in incomplete:
            item["action_target"] = f"{item.get('project')}::{item.get('task_id')}"
            item["actions"] = [{"kind": "trellis.cleanup", "label": "生成清理计划", "requires_goal_approval": True}]
        goals = self.store.list()
        launched = [goal for goal in goals if goal.get("state") not in {"PENDING_APPROVAL", "APPROVED", "REJECTED"}]
        launchd_status = None
        try:
            launchd_status = read_json(self.config.data_root / "runtime" / "launchd-status.json")
        except (OSError, ValueError):
            pass
        launch_agents = merge_launchd_observations(scan_launch_agents(), launchd_status)
        for item in launch_agents:
            item["actions"] = [
                {"kind": "launchd.diagnose", "label": "生成诊断计划", "requires_goal_approval": True},
                {"kind": "launchd.propose_disable", "label": "提议禁用", "requires_goal_approval": True, "irreversible_gate": True},
            ]
        summary = {
            "skills_total": len(skills),
            "skills_idle_30d": sum(1 for item in skills if item["health"] == "idle_30d"),
            "skills_unobserved_sample": sum(1 for item in skills if item["health"] == "not_observed_in_sample"),
            "mcp_total": len(mcp),
            "mcp_unobserved": sum(1 for item in mcp if item["health"] == "declared_unobserved"),
            "hooks_total": int(hooks_result.data.get("item_count", 0)),
            "trellis_incomplete": len(incomplete),
            "platform_goals_launched": len(launched),
            "launch_agents_total": len(launch_agents),
            "launch_agents_nonzero_exit": sum(1 for item in launch_agents if item.get("state") == "exit_nonzero_observed"),
            "usage_scan_partial": usage["partial"],
        }
        return {
            "summary": summary,
            "skills": skills,
            "mcp": mcp,
            "hooks": hooks_result.data.get("items", []),
            "trellis_incomplete": incomplete[:100],
            "launch_agents": launch_agents,
            "credential_pointers": [
                {
                    "name": "isolated-claude-config",
                    "present": (self.config.data_root / "runtime" / "claude-config").is_dir(),
                    "state": "presence_only_auth_unverified",
                }
            ],
            "usage": {key: usage[key] for key in ("window_days", "files_seen", "bytes_seen", "partial")},
            "limitations": [
                "Usage scan is bounded; when partial, zero calls means not observed in the sample, not proven idle for 30 days.",
                "Trellis count is raw task rows and can include duplicated or backup repositories.",
                "Launchd history starts when the executor observer first runs; it does not reconstruct events from before ledger creation.",
            ],
            "launchd_history": {
                "available": isinstance(launchd_status, dict),
                "last_scan_at": launchd_status.get("last_scan_at") if isinstance(launchd_status, dict) else None,
                "ledger": "runtime/launchd-history.ndjson",
            },
        }
