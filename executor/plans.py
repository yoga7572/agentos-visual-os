from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path
from typing import Any

from executor.config import ExecutorConfig
from executor.io import sha256_file


ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _replace(value: Any, replacements: list[tuple[str, str]]) -> Any:
    if isinstance(value, str):
        for old, new in replacements:
            value = value.replace(old, new)
        return value
    if isinstance(value, list):
        return [_replace(item, replacements) for item in value]
    if isinstance(value, dict):
        return {key: _replace(item, replacements) for key, item in value.items()}
    return value


def build_plan(
    config: ExecutorConfig,
    *,
    envelope: dict[str, Any],
    redacted_goal: str,
    goal_id: str,
    run_tag: str,
    goal_dir: Path,
    project_root: Path,
) -> dict[str, Any] | None:
    template_kind = envelope.get("template_kind")
    if not isinstance(template_kind, str):
        return None
    template_path = config.template_path(template_kind)
    if not template_path.is_file():
        raise ValueError(f"plan template '{template_kind}' is unavailable; set AGENTOS_ENGINE_ROOT to the plan engine")
    template = json.loads(template_path.read_text(encoding="utf-8"))
    artifact_root = (goal_dir / "runs").resolve(strict=False)
    run_root = (artifact_root / run_tag).resolve(strict=False)
    old_run_root = Path(template["artifacts_dir"]) / template["runTag"]
    target_text = "目标系统（完整请求见 plan.goal）" if template_kind == "ops" else redacted_goal
    replacements = [
        (str(old_run_root), str(run_root)),
        ("<TOPIC>", redacted_goal),
        ("<FEATURE>", redacted_goal),
        ("<TARGET>", target_text),
    ]
    plan = _replace(copy.deepcopy(template), replacements)
    plan["plan_id"] = f"goal-{goal_id}"[:64]
    plan["goal"] = redacted_goal
    plan["runTag"] = run_tag
    plan["artifacts_dir"] = str(artifact_root)
    plan["schema_version"] = envelope.get("schema_version_hint", "p0")
    plan["limits"]["node_timeout_s"] = int(envelope.get("budget", {}).get("node_timeout_s", 400))

    common_root = Path(os.path.commonpath([project_root, run_root])).resolve(strict=True)
    if not any(
        common_root.is_relative_to(root.expanduser().resolve(strict=False))
        for root in config.allowed_project_roots
    ):
        raise ValueError("project and platform data do not share an allowed execution root")
    wiki_context = envelope.get("wiki_context") if isinstance(envelope.get("wiki_context"), dict) else {}
    wiki_rows = wiki_context.get("results") if isinstance(wiki_context.get("results"), list) else []
    wiki_lines = []
    for item in wiki_rows[:3]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "untitled").replace("\n", " ")[:160]
        path = str(item.get("path") or "unknown").replace("\n", " ")[:500]
        snippet = str(item.get("snippet") or "").replace("\n", " ")[:500]
        wiki_lines.append(f"- {title} [{path}]: {snippet}")
    wiki_note = "\nWiki context (QMD, read-only; verify before relying on it):\n" + "\n".join(wiki_lines) if wiki_lines else ""
    for node in plan.get("nodes", []):
        if node.get("agent", {}).get("type") == "codex-runner":
            node["workdir"] = str(common_root)
            node.get("agent", {}).pop("isolation", None)
        context = node.get("brief", {}).get("context")
        if isinstance(context, str):
            node["brief"]["context"] = f"目标项目：{project_root}\n{context}{wiki_note}"

    if template_kind == "ops":
        apply_nodes = [node for node in plan["nodes"] if node.get("id") == "apply_operation"]
        if apply_nodes:
            apply_nodes[0]["brief"]["objective"] = f"仅在人工 gate 批准后，执行获批运维目标：{redacted_goal}"

    gate = envelope.get("gate_suggestion")
    if isinstance(gate, dict) and gate.get("type"):
        candidates = [node for node in plan["nodes"] if node.get("id") in {"apply_change", "apply_operation"}]
        if not candidates:
            candidates = [node for node in plan["nodes"] if not node.get("is_critic")]
        target = candidates[-1]
        target["gate"] = {
            "type": gate["type"],
            "question": f"是否批准执行此节点：{target['brief']['objective']}",
            "options": [
                {"id": "approve", "label": "批准继续"},
                {"id": "reject", "label": "拒绝并停止"},
            ],
        }
    return plan


def validate_plan_safety(plan: Any, *, goal_dir: Path, project_root: Path) -> None:
    if not isinstance(plan, dict):
        raise ValueError("plan must be an object")
    if len(json.dumps(plan, ensure_ascii=False).encode("utf-8")) > 2 * 1024 * 1024:
        raise ValueError("plan exceeds 2 MiB")
    if not ID_RE.fullmatch(str(plan.get("plan_id", ""))) or not ID_RE.fullmatch(str(plan.get("runTag", ""))):
        raise ValueError("plan_id/runTag must use safe identifiers")
    if plan.get("schema_version") not in {"p0", "p0b"}:
        raise ValueError("unsupported schema_version")
    artifact_root = (goal_dir / "runs").resolve(strict=False)
    if Path(str(plan.get("artifacts_dir", ""))).resolve(strict=False) != artifact_root:
        raise ValueError("artifacts_dir is controlled by the platform")
    run_root = (artifact_root / str(plan["runTag"])).resolve(strict=False)
    nodes = plan.get("nodes")
    if not isinstance(nodes, list) or not 1 <= len(nodes) <= 20:
        raise ValueError("plan must contain 1-20 nodes")
    critic = plan.get("critic")
    if not isinstance(critic, dict) or critic.get("enabled") is not True:
        raise ValueError("plan must enable an explicit Critic")
    if not any(isinstance(node, dict) and node.get("is_critic") is True for node in nodes):
        raise ValueError("plan must contain an explicit Critic node")
    ids: set[str] = set()
    for node in nodes:
        if not isinstance(node, dict) or not ID_RE.fullmatch(str(node.get("id", ""))):
            raise ValueError("node id is invalid")
        if node["id"] in ids:
            raise ValueError("node ids must be unique")
        ids.add(node["id"])
        output = node.get("outputs", {}).get("artifact_path")
        if not isinstance(output, str) or not Path(output).resolve(strict=False).is_relative_to(run_root):
            raise ValueError(f"node {node['id']} output escapes runRoot")
        for input_path in node.get("inputs", []):
            if not isinstance(input_path, str) or not Path(input_path).resolve(strict=False).is_relative_to(run_root):
                raise ValueError(f"node {node['id']} input escapes runRoot")
        workdir = node.get("workdir")
        if workdir:
            resolved_workdir = Path(workdir).resolve(strict=True)
            common = Path(os.path.commonpath([project_root, run_root])).resolve(strict=True)
            if resolved_workdir != common:
                raise ValueError(f"node {node['id']} workdir is not the controlled common root")
        action = node.get("deterministic_action")
        if action is not None:
            if not isinstance(action, dict) or action.get("kind") != "document-archive-move-v1":
                raise ValueError(f"node {node['id']} deterministic action is unsupported")
            if node.get("id") != "apply_operation" or node.get("gate", {}).get("type") != "irreversible":
                raise ValueError("document archive mover must be the irreversible apply_operation gate")
            proposal_path = action.get("proposal_path")
            if not isinstance(proposal_path, str):
                raise ValueError("document archive proposal path is invalid")
            proposal = Path(proposal_path)
            if proposal.is_symlink():
                raise ValueError("document archive proposal cannot be a symlink")
            try:
                resolved_proposal = proposal.resolve(strict=True)
            except OSError as exc:
                raise ValueError("document archive proposal is unavailable") from exc
            if not resolved_proposal.is_relative_to(goal_dir.resolve(strict=True)):
                raise ValueError("document archive proposal escaped goal directory")
            if not SHA256_RE.fullmatch(str(action.get("proposal_sha256", ""))):
                raise ValueError("document archive proposal hash is invalid")
            if sha256_file(resolved_proposal) != action["proposal_sha256"]:
                raise ValueError("document archive proposal hash does not match the approved plan")
