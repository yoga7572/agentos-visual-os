from __future__ import annotations

from pathlib import Path
from typing import Any

from executor.io import atomic_write_json, utc_now


class ArtifactHandoffController:
    def write_policy(self, goal_dir: Path, plan: dict[str, Any], bindings: dict[str, str]) -> dict[str, Any]:
        nodes = plan.get("nodes") if isinstance(plan.get("nodes"), list) else []
        node_ids = [str(node.get("id")) for node in nodes if isinstance(node, dict)]
        if set(node_ids) != set(bindings):
            raise ValueError("handoff bindings must cover every plan node")
        value = {
            "schema_version": "agentos.artifact-handoff.v1",
            "created_at": utc_now(),
            "run_tag": plan.get("runTag"),
            "bindings": bindings,
            "event_ownership": "provider-events-not-git-status",
            "liveness_rule": "shell-exit-does-not-imply-provider-exit; inspect provider event ledger",
            "workdir_rule": "dispatcher-validates-approved-project-root",
            "scheduling_rule": "foreground-dispatch-with-plan-token-budget",
            "artifact_exchange": "declared-files-only",
            "commit_policy": "forbidden-without-separate-human-gate",
            "merge_policy": "no-automatic-merge",
        }
        atomic_write_json(goal_dir / "handoff-policy.json", value)
        return value
