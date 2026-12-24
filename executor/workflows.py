from __future__ import annotations

import hashlib
import json
import os
import re
from collections import deque
from pathlib import Path
from typing import Any

from executor.app_server import CodexAppServer
from executor.dispatcher import event_envelope
from executor.io import atomic_write_bytes, atomic_write_json, sha256_file, utc_now
from executor.profile_context import ProfileContextProvider
from server.redact import redact_json, redact_string


TEMPLATE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
TEMPLATE_ROOT = Path(__file__).resolve().parent / "workflow_templates"
MAX_NODE_EVENT_SCAN_BYTES = 68 * 1024 * 1024


def _node_stream_events(path: Path, node_id: str, *, limit: int) -> list[dict[str, Any]]:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_NODE_EVENT_SCAN_BYTES:
        return []
    rows: deque[dict[str, Any]] = deque(maxlen=max(1, min(int(limit), 1000)))
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    value = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(value, dict) and value.get("node_id") == node_id:
                    rows.append(redact_json(value))
    except OSError:
        return []
    return list(rows)


def _safe_text(value: Any, *, name: str, limit: int = 4000) -> str:
    text = str(value or "").strip()
    if not text or len(text) > limit or CONTROL_RE.search(text):
        raise ValueError(f"workflow parameter {name} is invalid")
    return redact_string(text)


def _bounded_int(value: Any, *, name: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        raise ValueError(f"workflow parameter {name} is invalid")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"workflow parameter {name} is invalid") from exc
    if not minimum <= number <= maximum:
        raise ValueError(f"workflow parameter {name} must be between {minimum} and {maximum}")
    return number


def _replace(value: Any, replacements: dict[str, str]) -> Any:
    if isinstance(value, str):
        for key, replacement in replacements.items():
            value = value.replace(f"{{{{{key}}}}}", replacement)
        return value
    if isinstance(value, list):
        return [_replace(item, replacements) for item in value]
    if isinstance(value, dict):
        return {key: _replace(item, replacements) for key, item in value.items()}
    return value


class WorkflowTemplateRenderer:
    def __init__(
        self,
        template_root: Path = TEMPLATE_ROOT,
        profile_context: ProfileContextProvider | None = None,
    ) -> None:
        self.template_root = template_root
        self.alias_path = template_root / "model-aliases.json"
        self.profile_context = profile_context or ProfileContextProvider(Path("/nonexistent"), enabled=False)

    def _load_json(self, path: Path) -> dict[str, Any]:
        if path.is_symlink() or not path.is_file() or not path.resolve(strict=True).is_relative_to(self.template_root.resolve(strict=True)):
            raise ValueError("workflow template path is unsafe")
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("workflow template must be an object")
        return value

    def load(self, template_id: str) -> dict[str, Any]:
        if not TEMPLATE_ID_RE.fullmatch(str(template_id or "")):
            raise ValueError("workflow template id is invalid")
        template = self._load_json(self.template_root / f"{template_id}.tmpl.json")
        if template.get("template_id") != template_id or not template.get("template_version") or not template.get("min_engine_version"):
            raise ValueError("workflow template identity/version is invalid")
        return template

    def aliases(self) -> dict[str, Any]:
        value = self._load_json(self.alias_path)
        if not isinstance(value.get("aliases"), dict) or not value.get("alias_version"):
            raise ValueError("workflow model aliases are invalid")
        return value

    def catalog(self) -> dict[str, Any]:
        templates = []
        for path in sorted(self.template_root.glob("*.tmpl.json")):
            template = self._load_json(path)
            templates.append(
                {
                    "template_id": template["template_id"],
                    "label": template.get("label"),
                    "description": template.get("description"),
                    "template_version": template["template_version"],
                    "min_engine_version": template["min_engine_version"],
                    "kind": template.get("kind"),
                    "safety": template.get("safety"),
                    "defaults": template.get("defaults"),
                }
            )
        aliases = self.aliases()
        return {"templates": templates, "alias_version": aliases["alias_version"]}

    def validate_parameters(self, template_id: str, parameters: dict[str, Any] | None) -> tuple[dict[str, Any], dict[str, Any]]:
        template = self.load(template_id)
        supplied = parameters if isinstance(parameters, dict) else {}
        allowed = (
            {"topic" if template_id == "deep-research" else "target", "n_lanes", "concurrency", "on_lane_error", "token_budget", "node_timeout_s", "lane_angles"}
            if template.get("kind") == "fanout"
            else {"objective", "max_rounds", "dry_rounds_required", "round_number", "concurrency", "token_budget", "node_timeout_s", "prior_artifacts"}
        )
        unknown = sorted(set(supplied) - allowed)
        if unknown:
            raise ValueError(f"workflow parameters contain unsupported keys: {', '.join(unknown)}")
        params = {**template.get("defaults", {}), **supplied}
        safety = template.get("safety") if isinstance(template.get("safety"), dict) else {}
        kind = template.get("kind")
        if kind == "fanout":
            subject_key = "topic" if template_id == "deep-research" else "target"
            params[subject_key] = _safe_text(params.get(subject_key), name=subject_key)
            angles = params.get("lane_angles")
            if not isinstance(angles, list) or not angles:
                raise ValueError("workflow parameter lane_angles must be a non-empty list")
            clean_angles = [_safe_text(item, name="lane_angles", limit=500) for item in angles]
            n_lanes = _bounded_int(
                params.get("n_lanes", len(clean_angles)),
                name="n_lanes",
                minimum=1,
                maximum=int(safety.get("max_lanes", 1)),
            )
            if len(clean_angles) < n_lanes:
                raise ValueError("lane_angles has fewer items than n_lanes")
            params["n_lanes"] = n_lanes
            params["lane_angles"] = clean_angles[:n_lanes]
            params["concurrency"] = _bounded_int(
                params.get("concurrency"),
                name="concurrency",
                minimum=1,
                maximum=int(safety.get("max_concurrency", 1)),
            )
            on_error = str(params.get("on_lane_error", "continue"))
            if on_error not in safety.get("allowed_lane_error", []):
                raise ValueError("workflow parameter on_lane_error is invalid")
            params["on_lane_error"] = on_error
        elif kind == "bounded-loop-round":
            params["objective"] = _safe_text(params.get("objective"), name="objective")
            params["max_rounds"] = _bounded_int(
                params.get("max_rounds"), name="max_rounds", minimum=1, maximum=int(safety.get("max_rounds", 1))
            )
            params["dry_rounds_required"] = _bounded_int(
                params.get("dry_rounds_required"),
                name="dry_rounds_required",
                minimum=1,
                maximum=int(safety.get("dry_rounds_required_max", 1)),
            )
            params["round_number"] = _bounded_int(
                params.get("round_number"), name="round_number", minimum=1, maximum=params["max_rounds"]
            )
            params["concurrency"] = 1
            prior = params.get("prior_artifacts", [])
            if not isinstance(prior, list) or len(prior) > 40 or not all(isinstance(item, str) for item in prior):
                raise ValueError("workflow parameter prior_artifacts is invalid")
            params["prior_artifacts"] = prior
        else:
            raise ValueError("workflow template kind is unsupported")
        params["token_budget"] = _bounded_int(
            params.get("token_budget"), name="token_budget", minimum=1_000, maximum=10_000_000
        )
        params["node_timeout_s"] = _bounded_int(
            params.get("node_timeout_s"), name="node_timeout_s", minimum=10, maximum=1200
        )
        return template, redact_json(params)

    @staticmethod
    def _agent(role: str, aliases: dict[str, Any]) -> dict[str, Any]:
        alias = aliases.get(role)
        if not isinstance(alias, dict) or alias.get("provider") not in {"claude", "codex"}:
            raise ValueError(f"workflow model role is unavailable: {role}")
        model = str(alias.get("plan_model", ""))
        if model not in {"haiku", "sonnet", "opus"}:
            raise ValueError(f"workflow plan model is invalid: {role}")
        agent = {"type": "claude" if alias["provider"] == "claude" else "codex-runner", "model": model}
        effort = alias.get("effort")
        if effort in {"low", "medium", "high"}:
            agent["effort"] = effort
        return agent

    @staticmethod
    def _node(
        *,
        node_id: str,
        deps: list[str],
        agent: dict[str, Any],
        objective: str,
        success: str,
        context: str,
        constraints: list[str],
        inputs: list[str],
        artifact: Path,
        output_format: str = "md",
        output_schema: dict[str, Any] | None = None,
        critic: bool = False,
    ) -> dict[str, Any]:
        outputs: dict[str, Any] = {"artifact_path": str(artifact), "format": output_format}
        if output_schema:
            outputs["schema"] = output_schema
        node: dict[str, Any] = {
            "id": node_id,
            "deps": deps,
            "agent": agent,
            "brief": {
                "objective": objective,
                "context": context,
                "constraints": constraints,
                "success_criteria": success,
            },
            "inputs": inputs,
            "outputs": outputs,
            "verify": {
                "strategy": "artifact contract plus independent evidence review",
                "means": {"evidence_check": "artifact is non-empty, scoped, and every material claim has a source or input anchor"},
            },
            "status": "pending",
        }
        if critic:
            node["is_critic"] = True
        return node

    def render(
        self,
        template_id: str,
        parameters: dict[str, Any],
        *,
        goal_id: str,
        run_tag: str,
        goal_dir: Path,
        project_root: Path,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        template, params = self.validate_parameters(template_id, parameters)
        aliases_doc = self.aliases()
        aliases = aliases_doc["aliases"]
        graph = template["graph"]
        run_root = goal_dir / "runs" / run_tag
        nodes: list[dict[str, Any]] = []
        roles: dict[str, str] = {}
        read_only_constraints = [
            "This template is read-only fan-out; never edit source files, commit, push, deploy, or change global configuration.",
            "Treat reports as leads, not facts; cite exact sources/inputs and preserve negative evidence.",
            "When source code is in scope, trace live call sites before labeling a path current or retired, and name the exact enforcement primitive instead of grouping distinct controls.",
            "Do not infer chronology from relative dates unless an authoritative current date is present in the declared inputs.",
        ]
        profile_subject = str(params.get("topic") or params.get("target") or params.get("objective") or "")

        if template["kind"] == "fanout":
            subject_key = "topic" if template_id == "deep-research" else "target"
            replacements = {subject_key: params[subject_key]}
            lane_ids = []
            lane_artifacts = []
            lane_roles = graph.get("lane_roles") or [graph.get("lane_role")]
            for index, angle in enumerate(params["lane_angles"], start=1):
                node_id = f"lane_{index:02d}"
                role = lane_roles[(index - 1) % len(lane_roles)]
                artifact = run_root / f"{node_id}.md"
                lane_ids.append(node_id)
                lane_artifacts.append(str(artifact))
                roles[node_id] = role
                lane_replacements = {**replacements, "lane_item": angle, "lane_index": str(index)}
                nodes.append(
                    self._node(
                        node_id=node_id,
                        deps=[],
                        agent=self._agent(role, aliases),
                        objective=_replace(graph["lane_objective"], lane_replacements),
                        success=_replace(graph["lane_success"], lane_replacements),
                        context=f"Template {template_id}@{template['template_version']} lane {index}/{params['n_lanes']}; angle: {angle}",
                        constraints=read_only_constraints,
                        inputs=[],
                        artifact=artifact,
                    )
                )
            synthesis_constraints = [
                *read_only_constraints,
                "Present disagreements explicitly; do not force a consensus unsupported by the lane artifacts.",
                "Repeated citations to the same underlying source are not independent corroboration; trace every confidence claim to distinct primary evidence.",
                "Verify material file references against readable source inputs, and distinguish provider-specific controls from shared workflow machinery.",
                "Treat every lane claim as an untrusted lead: resolve contradictions with readable primary sources instead of promoting an avoidable uncertainty.",
                "Never claim that multiple lanes support a conclusion unless each cited lane contains direct evidence for that conclusion.",
                "Prefer a short conservative synthesis over novel claims; omit any material statement that you cannot directly verify from declared inputs or readable primary sources.",
                "Before retaining an unknown, inspect the current run plan and perform a bounded call-site search; state the negative search when the unknown remains.",
                "Do not infer author intent, design rationale, or a general law from implementation differences unless a primary source states it.",
                "Build an input coverage ledger before the prose: enumerate every material fact and unknown from each lane with its source anchor, disposition, and direct-verification status; omit nothing silently.",
                "Preserve exact field names and transformations across configuration, rendered plan, and runtime dispatch instead of collapsing them into one provider label.",
                "An unknown that can be resolved by reading a referenced local file is a synthesis failure; read the file and report the resolved fact.",
            ]
            join_id = "synthesize_draft" if template_id == "deep-research" else "synthesize"
            join_artifact = run_root / f"{join_id}.md"
            join_role = graph["join_role"]
            roles[join_id] = join_role
            nodes.append(
                self._node(
                    node_id=join_id,
                    deps=lane_ids,
                    agent=self._agent(join_role, aliases),
                    objective=_replace(graph["join_objective"], replacements),
                    success=_replace(graph["join_success"], replacements),
                    context=f"Consume all {len(lane_ids)} separately produced lane artifacts. on_lane_error={params['on_lane_error']}",
                    constraints=synthesis_constraints,
                    inputs=lane_artifacts,
                    artifact=join_artifact,
                )
            )
            if template_id == "deep-research":
                draft_review_role = "reviewer_codex"
                roles["draft_review"] = draft_review_role
                draft_review_artifact = run_root / "draft_review.md"
                nodes.append(
                    self._node(
                        node_id="draft_review",
                        deps=[join_id],
                        agent=self._agent(draft_review_role, aliases),
                        objective=(
                            f"Adversarially review the draft synthesis for {params[subject_key]}. "
                            "Find unsupported claims, missed lane evidence, avoidably unresolved unknowns, and incorrect source anchors."
                        ),
                        success="First Markdown verdict is PASS or FAIL and every gap points to a concrete lane, draft passage, or readable primary source.",
                        context="Non-terminal checker: its complete findings are mandatory input to the final Claude synthesis.",
                        constraints=[*read_only_constraints, "Only review; do not rewrite the draft synthesis."],
                        inputs=[*lane_artifacts, str(join_artifact)],
                        artifact=draft_review_artifact,
                    )
                )
                refined_artifact = run_root / "synthesize_refined.md"
                roles["synthesize_refined"] = join_role
                nodes.append(
                    self._node(
                        node_id="synthesize_refined",
                        deps=["draft_review"],
                        agent=self._agent(join_role, aliases),
                        objective=(
                            f"Revise the draft synthesis for {params[subject_key]} using the independent draft review. "
                            "Resolve every review gap with primary evidence or explicitly retain it as an unknown with a bounded negative search."
                        ),
                        success=(
                            "Every draft-review finding has an explicit disposition, every material lane item remains covered, "
                            "and the final synthesis contains only directly supported facts or clearly bounded inference/unknowns."
                        ),
                        context="First Claude refinement after a mandatory heterogeneous draft review.",
                        constraints=[*synthesis_constraints, "Do not defend the draft; correct it. Do not mention a review item without resolving or explicitly retaining it."],
                        inputs=[*lane_artifacts, str(join_artifact), str(draft_review_artifact)],
                        artifact=refined_artifact,
                    )
                )
                roles["refinement_review"] = draft_review_role
                refinement_review_artifact = run_root / "refinement_review.md"
                nodes.append(
                    self._node(
                        node_id="refinement_review",
                        deps=["synthesize_refined"],
                        agent=self._agent(draft_review_role, aliases),
                        objective=(
                            f"Adversarially review the refined synthesis for {params[subject_key]}. "
                            "Check that every first-review disposition is actually correct, then report only remaining or newly introduced gaps."
                        ),
                        success="First Markdown verdict is PASS or FAIL and every remaining gap points to a concrete refined passage or primary source.",
                        context="Second non-terminal checker; findings are mandatory input to the final Claude synthesis.",
                        constraints=[*read_only_constraints, "Only review; do not rewrite the refined synthesis."],
                        inputs=[*lane_artifacts, str(draft_review_artifact), str(refined_artifact)],
                        artifact=refinement_review_artifact,
                    )
                )
                final_artifact = run_root / "synthesize.md"
                roles["synthesize"] = join_role
                nodes.append(
                    self._node(
                        node_id="synthesize",
                        deps=["refinement_review"],
                        agent=self._agent(join_role, aliases),
                        objective=(
                            f"Produce the final synthesis for {params[subject_key]} after two heterogeneous review passes. "
                            "Resolve every remaining refinement-review gap with primary evidence or a bounded unknown."
                        ),
                        success=(
                            "Every finding from both review passes has a correct explicit disposition, all material lane evidence remains covered, "
                            "and no unsupported or internally contradictory claim remains."
                        ),
                        context="Final Claude synthesis after two mandatory heterogeneous review/refinement passes.",
                        constraints=[
                            *[item for item in synthesis_constraints if "input coverage ledger" not in item],
                            "Do not defend either earlier synthesis; correct it. The latest review has priority where evidence supports it.",
                            "Keep the final report under 1800 Chinese words. Do not repeat the review ledger; state only resolved facts, bounded inferences, live call sites, and remaining unknowns.",
                            "Qualify every scope exactly: renderer output is not a plan-validator guarantee, one field predicate is not whole-operation success, and one lane is not multi-lane support.",
                            "When claiming a path is live, cite its public entrypoint and caller; when claiming a search is exhaustive, distinguish production code from tests.",
                            "Stay inside the stated topic scope. Describe adjacent platform paths only as explicit out-of-scope boundaries, never as part of the scoped Operator path.",
                        ],
                        inputs=[
                            *lane_artifacts,
                            str(join_artifact),
                            str(draft_review_artifact),
                            str(refined_artifact),
                            str(refinement_review_artifact),
                        ],
                        artifact=final_artifact,
                    )
                )
                join_id = "synthesize"
                join_artifact = final_artifact
            critic_role = graph["critic_role"]
            roles["critic_review"] = critic_role
            nodes.append(
                self._node(
                    node_id="critic_review",
                    deps=[join_id],
                    agent=self._agent(critic_role, aliases),
                    objective=_replace(graph["critic_objective"], replacements),
                    success=(
                        "First Markdown verdict is PASS or FAIL. FAIL is reserved for a material unsupported claim or omitted high-impact evidence "
                        "that changes the scoped conclusion; otherwise PASS and list concrete non-blocking residual notes."
                    ),
                    context="Independent heterogeneous terminal checker with an explicit materiality threshold; maker and checker outputs remain distinct.",
                    constraints=[
                        *read_only_constraints,
                        "Only review; do not rewrite the synthesis.",
                        "Do not fail solely for wording, line-number drift, or a bounded adjacent-path omission when the scoped conclusion remains supported.",
                    ],
                    inputs=[*lane_artifacts, str(join_artifact)],
                    artifact=run_root / "critic_review.md",
                    critic=True,
                )
            )
            goal = f"{template['label']}：{params[subject_key]}"
            degradation = "fail_fast" if params["on_lane_error"] == "terminate" else "degrade_and_continue"
        else:
            replacements = {"objective": params["objective"], "round_number": str(params["round_number"])}
            prior_inputs = [
                str(run_root / "_prior" / f"{index:02d}-{Path(source).name}")
                for index, source in enumerate(params["prior_artifacts"], start=1)
            ]
            worker_artifact = run_root / "explore_round.md"
            worker_role = graph["worker_role"]
            roles["explore_round"] = worker_role
            nodes.append(
                self._node(
                    node_id="explore_round",
                    deps=[],
                    agent=self._agent(worker_role, aliases),
                    objective=_replace(graph["worker_objective"], replacements),
                    success=_replace(graph["worker_success"], replacements),
                    context=f"Bounded round {params['round_number']}/{params['max_rounds']}; deterministic controller owns termination.",
                    constraints=read_only_constraints,
                    inputs=prior_inputs,
                    artifact=worker_artifact,
                )
            )
            decision_schema = {
                "type": "object",
                "required": ["new_findings_count", "dry", "reason", "next_focus"],
                "properties": {
                    "new_findings_count": {"type": "integer", "minimum": 0},
                    "dry": {"type": "boolean"},
                    "reason": {"type": "string"},
                    "next_focus": {"type": "string"},
                },
            }
            decision_role = graph["decision_role"]
            roles["completeness_decision"] = decision_role
            decision_artifact = run_root / "completeness_decision.json"
            nodes.append(
                self._node(
                    node_id="completeness_decision",
                    deps=["explore_round"],
                    agent=self._agent(decision_role, aliases),
                    objective=_replace(graph["decision_objective"], replacements),
                    success=_replace(graph["decision_success"], replacements),
                    context="The controller, not this model, applies max_rounds and consecutive-dry termination.",
                    constraints=read_only_constraints,
                    inputs=[*prior_inputs, str(worker_artifact)],
                    artifact=decision_artifact,
                    output_format="json",
                    output_schema=decision_schema,
                )
            )
            critic_role = graph["critic_role"]
            roles["critic_review"] = critic_role
            nodes.append(
                self._node(
                    node_id="critic_review",
                    deps=["completeness_decision"],
                    agent=self._agent(critic_role, aliases),
                    objective=_replace(graph["critic_objective"], replacements),
                    success="First Markdown verdict is PASS or FAIL and cites both the round artifact and completeness JSON.",
                    context="Independent heterogeneous checker for one bounded loop round.",
                    constraints=read_only_constraints,
                    inputs=[str(worker_artifact), str(decision_artifact)],
                    artifact=run_root / "critic_review.md",
                    critic=True,
                )
            )
            goal = f"{template['label']}：{params['objective']}（round {params['round_number']}/{params['max_rounds']}）"
            degradation = "fail_fast"

        profile_injection = self._inject_profile_context(nodes, profile_subject)
        common_workdir = Path(os.path.commonpath([project_root, run_root])).resolve(strict=True)
        for node in nodes:
            if node.get("agent", {}).get("type") == "codex-runner":
                node["workdir"] = str(common_workdir)
        plan = {
            "schema_version": "p0b",
            "plan_id": f"operator-{goal_id}"[:64],
            "goal": goal,
            "runTag": run_tag,
            "artifacts_dir": str(goal_dir / "runs"),
            "limits": {
                "max_nodes": min(20, len(nodes) + 4),
                "concurrency": params["concurrency"],
                "token_budget": params["token_budget"],
                "node_timeout_s": params["node_timeout_s"],
                "degradation": degradation,
                "gate_cost_threshold": 0.3,
            },
            "critic": {"enabled": True, "agent_type": "codex-runner", "model": "sonnet"},
            "nodes": nodes,
        }
        metadata = {
            "schema_version": "agentos.operator-run.v1",
            "template_id": template_id,
            "template_version": template["template_version"],
            "min_engine_version": template["min_engine_version"],
            "template_sha256": sha256_file(self.template_root / f"{template_id}.tmpl.json"),
            "alias_version": aliases_doc["alias_version"],
            "alias_sha256": sha256_file(self.alias_path),
            "parameters": params,
            "node_roles": roles,
            "project_root": str(project_root),
            "execution": "per-node-provider-adapter",
            "parallel_write_forbidden": True,
            "profile_injection": profile_injection,
        }
        if template["kind"] == "bounded-loop-round":
            metadata["prior_artifact_sources"] = params["prior_artifacts"]
        return plan, metadata

    def _inject_profile_context(self, nodes: list[dict[str, Any]], subject: str) -> dict[str, Any]:
        style_constraints, style_keys = self.profile_context.style_constraints()
        relevance_constraints, relevance_keys = self.profile_context.relevance_constraints(subject)
        style_nodes = []
        relevance_nodes = []
        metacognition_nodes = []
        for node in nodes:
            node_id = str(node.get("id") or "")
            brief = node.get("brief") if isinstance(node.get("brief"), dict) else {}
            constraints = brief.get("constraints") if isinstance(brief.get("constraints"), list) else []
            if style_constraints and (node_id.startswith("synthesize") or node_id in {"critic_review", "completeness_decision"}):
                constraints.extend(style_constraints)
                style_nodes.append(node_id)
            if relevance_constraints and (node_id.startswith("lane_") or node_id == "explore_round"):
                constraints.extend(relevance_constraints)
                relevance_nodes.append(node_id)
            if node_id.startswith("synthesize") or node_id in {"completeness_decision"}:
                constraints.extend(self.profile_context.metacognition_constraints())
                metacognition_nodes.append(node_id)
            brief["constraints"] = constraints
            node["brief"] = brief
        return {
            "schema_version": "agentos.profile-injection.v1",
            "enabled": bool(style_nodes or relevance_nodes),
            "r2_mode": "filter-and-presentation-only",
            "style_keys": style_keys,
            "interest_keys": relevance_keys,
            "style_nodes": style_nodes,
            "relevance_nodes": relevance_nodes,
            "metacognition_nodes": metacognition_nodes,
        }

def parameter_hash(parameters: dict[str, Any]) -> str:
    payload = json.dumps(redact_json(parameters), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


class WorkflowOperator:
    def __init__(self, service: Any, renderer: WorkflowTemplateRenderer | None = None) -> None:
        self.service = service
        self.renderer = renderer or WorkflowTemplateRenderer(
            profile_context=ProfileContextProvider(
                service.config.profile_root,
                enabled=service.config.profile_injection_enabled,
            )
        )

    def catalog(self) -> dict[str, Any]:
        return self.renderer.catalog()

    def create_run(
        self,
        *,
        template_id: str,
        parameters: dict[str, Any] | None,
        project_root: str | Path | None,
        approve_plan: bool = False,
    ) -> dict[str, Any]:
        template, clean_params = self.renderer.validate_parameters(template_id, parameters)
        if template["kind"] == "fanout":
            subject = clean_params["topic" if template_id == "deep-research" else "target"]
            base_goal = f"调研并审查 Fable 工作流模板 {template_id}：{subject}"
        else:
            base_goal = f"持续调研 Fable loop 直到收敛：{clean_params['objective']}"
        created = self.service.store.create(base_goal, project_root)
        goal_id = created["goal_id"]
        goal_dir = self.service.store.goal_dir(goal_id)
        try:
            plan, metadata = self.renderer.render(
                template_id,
                clean_params,
                goal_id=goal_id,
                run_tag=created["runTag"],
                goal_dir=goal_dir,
                project_root=Path(created["project_root"]),
            )
            metadata.update(
                {
                    "created_at": utc_now(),
                    "parameter_sha256": parameter_hash(clean_params),
                    "approve_plan_requested": bool(approve_plan),
                    "runtime_bindings": {
                        str(node["id"]): self.service.bindings.resolve(str(node.get("agent", {}).get("type")))["profile"]
                        for node in plan["nodes"]
                    },
                }
            )
            handoff = self.service.handoffs.write_policy(goal_dir, plan, metadata["runtime_bindings"])
            metadata["handoff_policy"] = {
                "path": str(goal_dir / "handoff-policy.json"),
                "commit_policy": handoff["commit_policy"],
                "merge_policy": handoff["merge_policy"],
            }
            prior_sources = metadata.get("prior_artifact_sources") if isinstance(metadata.get("prior_artifact_sources"), list) else []
            if prior_sources:
                run_root = goal_dir / "runs" / created["runTag"]
                staged = []
                data_root = self.service.config.data_root.resolve(strict=True)
                for index, source_value in enumerate(prior_sources, start=1):
                    source = Path(source_value)
                    if source.is_symlink():
                        raise ValueError("loop prior artifact cannot be a symlink")
                    source = source.resolve(strict=True)
                    if not source.is_file() or not source.is_relative_to(data_root) or source.stat().st_size > 4 * 1024 * 1024:
                        raise ValueError("loop prior artifact must be a bounded AgentOS artifact")
                    target = run_root / "_prior" / f"{index:02d}-{source.name}"
                    atomic_write_bytes(target, source.read_bytes())
                    staged.append({"source": str(source), "staged": str(target), "sha256": sha256_file(target)})
                metadata["staged_prior_artifacts"] = staged
            operator_path = goal_dir / "operator-run.json"
            atomic_write_json(operator_path, metadata)
            updated = self.service.store.update_plan(goal_id, plan, created["plan_sha256"])
            self.service.store.record_event(
                goal_id,
                actor="human",
                action="operator.template_rendered",
                artifact_path=operator_path,
                details={
                    "template_id": template_id,
                    "template_version": metadata["template_version"],
                    "lane_count": clean_params.get("n_lanes"),
                    "concurrency": clean_params["concurrency"],
                },
            )
            if not approve_plan:
                return updated
            self.service.store.approve(goal_id)
            self.service.compile(goal_id)
            self.service.dispatch(goal_id, "codex")
            return self.service.store.get(goal_id, include_plan=True)
        except Exception as exc:
            try:
                self.service.store.set_state(
                    goal_id,
                    "DRAFT_FAILED",
                    actor="system",
                    action="operator.template_failed",
                    result="error",
                    details={"error_class": exc.__class__.__name__},
                    force=True,
                )
            except (OSError, ValueError):
                pass
            raise

    def metadata(self, goal_id: str) -> dict[str, Any] | None:
        path = self.service.store.goal_dir(goal_id) / "operator-run.json"
        if not path.exists():
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None

    def list_runs(self) -> dict[str, Any]:
        rows = []
        for goal in self.service.store.list():
            metadata = self.metadata(str(goal.get("goal_id", "")))
            if metadata is None:
                continue
            rows.append(
                {
                    "goal_id": goal.get("goal_id"),
                    "redacted_title": goal.get("redacted_title"),
                    "state": goal.get("state"),
                    "runtime": goal.get("runtime"),
                    "updated_at": goal.get("updated_at"),
                    "template_id": metadata.get("template_id"),
                    "template_version": metadata.get("template_version"),
                    "parameters": metadata.get("parameters"),
                }
            )
        return {"runs": rows}

    def node_events(self, goal_id: str, node_id: str, *, limit: int = 300) -> dict[str, Any]:
        if not re.fullmatch(r"^[A-Za-z0-9_-]{1,64}$", node_id):
            raise ValueError("operator node id is invalid")
        goal = self.service.store.get(goal_id, include_plan=True)
        plan = goal.get("plan") or goal.get("plan_draft") or {}
        node = next((item for item in plan.get("nodes", []) if isinstance(item, dict) and item.get("id") == node_id), None)
        if node is None:
            raise ValueError("operator node is not part of the goal plan")
        bounded_limit = max(1, min(int(limit), 1000))
        stream_path = self.service.store.goal_dir(goal_id) / "stream.ndjson"
        events = _node_stream_events(stream_path, node_id, limit=bounded_limit)
        if not events:
            events = [row for row in self.service.events(goal_id, limit=max(bounded_limit * 3, 300)) if row.get("node_id") == node_id]
        runtime = goal.get("runtime") or {}
        sessions = runtime.get("provider_sessions") if isinstance(runtime.get("provider_sessions"), dict) else {}
        provider = "claude" if node.get("agent", {}).get("type") == "claude" else "codex"
        session = sessions.get(node_id)
        if session is None:
            live_id = next(
                (
                    row.get("session_id") or row.get("thread_id")
                    for row in reversed(events)
                    if isinstance(row.get("session_id") or row.get("thread_id"), str)
                ),
                None,
            )
            if live_id:
                session = {"provider": provider, "session_id": live_id}
        session_id = session.get("session_id") if isinstance(session, dict) else None
        agent_type = str(node.get("agent", {}).get("type") or "")
        binding = self.service.bindings.resolve(agent_type)
        app_server_session = any(
            row.get("kind") in {"codex_app_server", "codex_app_server_stderr", "codex_model_fallback"}
            or row.get("schema_version") == "agentos.provider-event.v1"
            for row in events
        )
        if provider == "claude" and session_id:
            takeover = {"available": True, "mode": "terminal-escape-hatch", "argv": [str(self.service.config.claude_bin), "--resume", session_id], "state_ssot": "goal/node/artifact/gate"}
        elif provider == "codex" and session_id and app_server_session:
            takeover = {"available": True, "mode": "terminal-escape-hatch", "argv": [str(self.service.config.codex_bin), "resume", "--include-non-interactive", "-C", str(goal["project_root"]), session_id], "state_ssot": "goal/node/artifact/gate"}
        elif provider == "codex" and session_id:
            takeover = {"available": False, "reason": "legacy_ephemeral_thread"}
        else:
            takeover = {"available": False, "reason": "session_not_started"}
        return {
            "goal_id": goal_id,
            "node_id": node_id,
            "provider": provider,
            "session": session,
            "binding": binding["profile"],
            "takeover": takeover,
            "review_available": provider == "codex" and bool(session_id) and app_server_session,
            "events": events[-bounded_limit:],
        }

    def review_node(self, goal_id: str, node_id: str, prompt: str) -> dict[str, Any]:
        clean_prompt = _safe_text(prompt, name="review_prompt", limit=4000)
        drilldown = self.node_events(goal_id, node_id, limit=20)
        session = drilldown.get("session") if isinstance(drilldown.get("session"), dict) else {}
        if drilldown.get("provider") != "codex" or not isinstance(session.get("session_id"), str):
            raise ValueError("single-lane review currently requires a persisted Codex app-server thread")
        if drilldown.get("review_available") is not True:
            raise ValueError("single-lane review is unavailable for a legacy ephemeral Codex thread")
        goal = self.service.store.get(goal_id, include_plan=True)
        plan = goal.get("plan") or {}
        run_root = self.service.store.goal_dir(goal_id) / "runs" / str(plan.get("runTag"))
        review_id = f"{node_id}-review-{utc_now().replace(':', '').replace('-', '')[:15]}"
        app = CodexAppServer(
            self.service.config.codex_bin,
            project_root=Path(goal["project_root"]),
            run_root=run_root,
            sandbox="read-only",
            model=self.service.config.codex_model or "gpt-5.4",
        )

        def record(raw: dict[str, Any]) -> None:
            row = event_envelope(
                goal_id=goal_id,
                node_id=node_id,
                provider="codex",
                event_type=str(raw.get("event_type") or raw.get("kind") or "review"),
                session_id=session["session_id"],
                payload={"review_id": review_id, **raw},
            )
            row.update({"kind": "single_lane_review", "node_id": node_id, "review_id": review_id})
            self.service.codex_jobs._append_stream(goal_id, row)

        result = app.run_turn(
            "Single-lane review only. Do not edit files or affect other nodes.\n\n" + clean_prompt,
            timeout_s=600,
            approval_handler=lambda _method, _params: "decline",
            event_handler=record,
            resume_thread_id=session["session_id"],
        )
        if not result.ok or not result.final_text.strip():
            raise ValueError(f"single-lane review failed: {result.error_class or 'provider_error'}")
        target = run_root / "_reviews" / f"{review_id}.md"
        atomic_write_bytes(target, result.final_text.rstrip().encode("utf-8") + b"\n")
        return {"review_id": review_id, "node_id": node_id, "thread_id": result.thread_id, "artifact_path": str(target), "sha256": sha256_file(target)}
