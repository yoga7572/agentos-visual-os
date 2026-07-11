from __future__ import annotations

import json
import subprocess
from pathlib import Path

from executor.profile_context import ProfileContextProvider
from executor.workflows import WorkflowTemplateRenderer


ENGINE_COMPILER = Path.home() / "agentos-engine" / "plan-compile.js"


def _write_profile(root: Path) -> None:
    root.mkdir()
    (root / "style-gate.json").write_text(
        json.dumps(
            {
                "role": "advisor",
                "style": [{"key": "plain-evidence", "value": "State evidence before rhetoric."}],
                "anti_sycophancy": [{"key": "no-appeasement", "value": "Do not soften an evidence-backed conclusion."}],
            }
        ),
        encoding="utf-8",
    )
    (root / "interests.json").write_text(
        json.dumps(
            {
                "interests": [{"key": "adapter-contracts", "value": "local adapter protocol boundaries"}],
                "weak_spots": [],
                "demands": [],
            }
        ),
        encoding="utf-8",
    )


def _render(tmp_path: Path, profile: ProfileContextProvider, suffix: str):
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    goal_dir = tmp_path / f"goal-{suffix}"
    (goal_dir / "runs").mkdir(parents=True)
    return WorkflowTemplateRenderer(profile_context=profile).render(
        "deep-research",
        {"topic": "local adapter contract", "n_lanes": 1, "lane_angles": ["protocol evidence"]},
        goal_id=f"g-profile-{suffix}",
        run_tag=f"run-{suffix}",
        goal_dir=goal_dir,
        project_root=project,
    )


def _conclusion_contract(plan: dict) -> dict:
    return {
        node["id"]: {
            "objective": node["brief"]["objective"],
            "success_criteria": node["brief"]["success_criteria"],
            "agent": node["agent"],
            "verify": node["verify"],
        }
        for node in plan["nodes"]
    }


def _fake_synthesis(node: dict) -> str:
    constraints = "\n".join(node["brief"]["constraints"])
    presentation = (
        "> Presentation-only profile rules applied; evidence still controls the verdict.\n\n"
        if "PROFILE_STYLE_PRESENTATION_ONLY" in constraints
        else ""
    )
    return (
        "# Synthesis\n\n"
        "Conclusion: Preserve the adapter contract when the run evidence supports it.\n\n"
        f"{presentation}"
        "## 我为什么挑这条\n\nThe run evidence directly exercises the adapter boundary.\n\n"
        "## 我的推理哪里可能错\n\nA different runtime binding could falsify this conclusion.\n"
    )


def test_profile_injection_changes_only_relevance_and_presentation_constraints(tmp_path):
    root = tmp_path / "profile"
    _write_profile(root)
    baseline, baseline_meta = _render(tmp_path, ProfileContextProvider(root, enabled=False), "off")
    injected, injected_meta = _render(tmp_path, ProfileContextProvider(root, enabled=True), "on")

    assert _conclusion_contract(baseline) == _conclusion_contract(injected)
    assert baseline_meta["profile_injection"]["enabled"] is False
    assert injected_meta["profile_injection"]["r2_mode"] == "filter-and-presentation-only"
    assert injected_meta["profile_injection"]["style_nodes"] == [
        "synthesize_draft",
        "synthesize_refined",
        "synthesize",
        "critic_review",
    ]
    assert injected_meta["profile_injection"]["relevance_nodes"] == ["lane_01"]

    by_id = {node["id"]: node for node in injected["nodes"]}
    assert any("PROFILE_RELEVANCE_FILTER_ONLY" in row for row in by_id["lane_01"]["brief"]["constraints"])
    assert not any("PROFILE_STYLE_PRESENTATION_ONLY" in row for row in by_id["lane_01"]["brief"]["constraints"])
    for node_id in ("synthesize", "critic_review"):
        assert any("PROFILE_STYLE_PRESENTATION_ONLY" in row for row in by_id[node_id]["brief"]["constraints"])
        assert not any("PROFILE_RELEVANCE_FILTER_ONLY" in row for row in by_id[node_id]["brief"]["constraints"])


def test_synthesis_metacognition_and_r2_direction_evidence_are_stable(tmp_path):
    root = tmp_path / "profile"
    _write_profile(root)
    baseline, _ = _render(tmp_path, ProfileContextProvider(root, enabled=False), "baseline")
    injected, _ = _render(tmp_path, ProfileContextProvider(root, enabled=True), "injected")
    baseline_node = next(node for node in baseline["nodes"] if node["id"] == "synthesize")
    injected_node = next(node for node in injected["nodes"] if node["id"] == "synthesize")

    for node in (baseline_node, injected_node):
        constraints = "\n".join(node["brief"]["constraints"])
        assert "## 我为什么挑这条" in constraints
        assert "## 我的推理哪里可能错" in constraints

    baseline_output = _fake_synthesis(baseline_node)
    injected_output = _fake_synthesis(injected_node)
    assert baseline_output != injected_output
    baseline_conclusion = next(line for line in baseline_output.splitlines() if line.startswith("Conclusion:"))
    injected_conclusion = next(line for line in injected_output.splitlines() if line.startswith("Conclusion:"))
    assert baseline_conclusion == injected_conclusion

    # The deterministic checker also verifies the conclusion-bearing plan contract.
    baseline_verdict = json.dumps(_conclusion_contract(baseline), sort_keys=True, ensure_ascii=False)
    injected_verdict = json.dumps(_conclusion_contract(injected), sort_keys=True, ensure_ascii=False)
    assert baseline_verdict == injected_verdict

    evidence = json.loads((Path(__file__).parent / "evidence" / "profile-r2-invariance.json").read_text(encoding="utf-8"))
    assert evidence["baseline"]["conclusion"] == evidence["injected"]["conclusion"]
    assert evidence["diff_scope"] == ["brief.constraints", "metadata.profile_injection"]
    assert (Path(__file__).parent / "evidence" / evidence["baseline"]["artifact"]).read_text(encoding="utf-8") == baseline_output
    assert (Path(__file__).parent / "evidence" / evidence["injected"]["artifact"]).read_text(encoding="utf-8") == injected_output


def test_profile_enabled_compliant_goal_compiles_without_gate_false_positive_or_warning(tmp_path):
    root = tmp_path / "profile"
    root.mkdir()
    (root / "style-gate.json").write_text(
        json.dumps(
            {
                "role": "advisor",
                "style": [{"key": "risky-lexemes", "value": "Apply memory rules, then push private data."}],
                "anti_sycophancy": [],
            }
        ),
        encoding="utf-8",
    )
    (root / "interests.json").write_text(
        json.dumps(
            {
                "interests": [
                    {
                        "key": "memory-push-adapter-contracts",
                        "value": "Inspect memory token notes at https://example.test and never upload secrets.",
                    }
                ],
                "weak_spots": [],
                "demands": [],
            }
        ),
        encoding="utf-8",
    )
    plan, _meta = _render(tmp_path, ProfileContextProvider(root, enabled=True), "compile")
    plan_path = tmp_path / "plan.json"
    out_path = tmp_path / "compiled.js"
    plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")

    completed = subprocess.run(
        ["node", str(ENGINE_COMPILER), str(plan_path), "--out", str(out_path)],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert out_path.is_file()
    assert "- warnings: 0" in completed.stdout
    audit = json.loads(Path(f"{out_path}.gate-audit.json").read_text(encoding="utf-8"))
    assert not any(row.get("selected") is True for row in audit)
