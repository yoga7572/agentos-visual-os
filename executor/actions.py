from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from executor.io import atomic_write_json, utc_now
from server.redact import redact_string


CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
ACTION_KINDS = {"skill.run", "mcp.probe", "trellis.cleanup", "launchd.diagnose", "launchd.propose_disable"}


def _clean(value: str, *, limit: int, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit or CONTROL_RE.search(value):
        raise ValueError(f"{field} is invalid")
    return redact_string(value.strip())


class ActionBridge:
    def __init__(self, store: Any, assets: Any) -> None:
        self.store = store
        self.assets = assets

    def _inventory(self) -> tuple[dict[str, dict[str, Any]], dict[str, set[str]]]:
        inventory = self.assets.collect()
        skill_rows = {
            item["name"]: item
            for item in inventory.get("skills", [])
            if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"]
        }
        targets = {
            "skill.run": set(skill_rows),
            "mcp.probe": {
                item["name"]
                for item in inventory.get("mcp", [])
                if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"]
            },
            "trellis.cleanup": {
                f"{item.get('project')}::{item.get('task_id')}"
                for item in inventory.get("trellis_incomplete", [])
                if isinstance(item, dict) and item.get("project") and item.get("task_id")
            },
            "launchd.diagnose": {
                item["label"]
                for item in inventory.get("launch_agents", [])
                if isinstance(item, dict) and isinstance(item.get("label"), str) and item["label"]
            },
            "launchd.propose_disable": {
                item["label"]
                for item in inventory.get("launch_agents", [])
                if isinstance(item, dict) and isinstance(item.get("label"), str) and item["label"]
            },
        }
        return skill_rows, targets

    def create_goal(
        self,
        *,
        kind: str,
        target: str,
        objective: str,
        project_root: str | Path | None,
    ) -> dict[str, Any]:
        if kind not in ACTION_KINDS:
            raise ValueError("action kind is not allowlisted")
        target = _clean(target, limit=240, field="target")
        objective = _clean(objective, limit=4000, field="objective")
        skill_rows, targets = self._inventory()
        if target not in targets[kind]:
            raise ValueError("action target is not present in the current inventory")

        instruction = ""
        if kind == "skill.run":
            row = skill_rows[target]
            skills_root = (Path.home() / ".claude" / "skills").resolve(strict=False)
            skill_path = (skills_root / str(row.get("dir_name") or target) / "SKILL.md").resolve(strict=False)
            if not skill_path.is_relative_to(skills_root):
                raise ValueError("selected skill path escaped the skills root")
            raw_goal = f"实现以下目标，并使用本机 skill {target} 的流程：{objective}"
            instruction = f"Selected skill: {target}. Read and follow {skill_path} before doing work."
        elif kind == "mcp.probe":
            raw_goal = f"调研并真实探活 MCP server {target}，完成握手级健康核验：{objective}"
            instruction = f"Selected MCP declaration: {target}. Probe health without reading or printing credentials."
        elif kind == "trellis.cleanup":
            raw_goal = f"清理 Trellis 烂尾任务 {target}，先审计再做最小可逆状态修复：{objective}"
            instruction = f"Selected Trellis task: {target}. Do not delete task history; prefer an audited status/archive transition."
        elif kind == "launchd.diagnose":
            raw_goal = f"调研 launchd LaunchAgent {target} 的真实运行和退出状态：{objective}"
            instruction = f"Selected LaunchAgent label: {target}. This action is diagnosis-only; do not load, unload, disable, or edit a plist."
        else:
            raw_goal = f"执行 launchctl 禁用 LaunchAgent {target} 前先审计、写回滚方案并等待不可逆 gate：{objective}"
            instruction = f"Selected LaunchAgent label: {target}. Never disable it before the explicit irreversible gate is answered."

        created = self.store.create(raw_goal, project_root)
        goal_id = created["goal_id"]
        goal_dir = self.store.goal_dir(goal_id)
        action = {
            "schema_version": "agentos.capability-action.v1",
            "created_at": utc_now(),
            "kind": kind,
            "target": target,
            "objective": objective,
            "execution": "goal-plan-graph-only",
        }
        atomic_write_json(goal_dir / "action.json", action)
        plan = created.get("plan_draft")
        if not isinstance(plan, dict):
            raise ValueError("action did not route to a reviewable plan")
        roots = [node for node in plan.get("nodes", []) if isinstance(node, dict) and not node.get("deps")]
        if not roots:
            raise ValueError("action plan has no root node")
        root = roots[0]
        brief = root.get("brief") if isinstance(root.get("brief"), dict) else {}
        brief["context"] = f"{instruction}\n{brief.get('context', '')}"
        constraints = brief.get("constraints") if isinstance(brief.get("constraints"), list) else []
        brief["constraints"] = [
            "This goal originated from a Cockpit capability action; use the selected target rather than substituting another capability.",
            *constraints,
        ]
        root["brief"] = brief
        updated = self.store.update_plan(goal_id, plan, created["plan_sha256"])
        self.store.record_event(
            goal_id,
            actor="human",
            action="capability.action_goal_created",
            artifact_path=goal_dir / "action.json",
            details={"kind": kind, "target": target},
        )
        return updated
