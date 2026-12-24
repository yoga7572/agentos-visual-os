from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from executor.io import atomic_write_json, read_json, utc_now
from executor.service import ExecutorService


TERMINAL = {"COMPLETED", "FAILED", "CRASHED", "REJECTED", "STOPPED"}
WAITING = {"PAUSED_AT_GATE", "PAUSED_QUOTA", "NEEDS_CLARIFICATION", "PENDING_APPROVAL"}


def _parameters(args: argparse.Namespace) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if args.params_json:
        value = json.loads(args.params_json)
        if not isinstance(value, dict):
            raise ValueError("--params-json must be a JSON object")
        params.update(value)
    for name in (
        "topic",
        "target",
        "objective",
        "n_lanes",
        "concurrency",
        "on_lane_error",
        "token_budget",
        "node_timeout_s",
        "max_rounds",
        "dry_rounds_required",
    ):
        value = getattr(args, name, None)
        if value is not None:
            params[name] = value
    if args.lane:
        params["lane_angles"] = args.lane
        params.setdefault("n_lanes", len(args.lane))
    return params


def _wait(service: ExecutorService, goal_id: str) -> dict[str, Any]:
    last = None
    while True:
        goal = service.store.get(goal_id, include_plan=True)
        state = str((goal.get("runtime") or {}).get("effective_state") or goal["state"])
        if state != last:
            counts = (goal.get("runtime") or {}).get("node_counts") or {}
            print(json.dumps({"goal_id": goal_id, "state": state, "nodes": counts}, ensure_ascii=False), flush=True)
            last = state
        if state in TERMINAL | WAITING:
            return goal
        time.sleep(0.5)


def _print_created(goal: dict[str, Any]) -> None:
    print(
        json.dumps(
            {
                "goal_id": goal["goal_id"],
                "state": goal["state"],
                "route": goal["route"],
                "plan_sha256": goal.get("plan_sha256"),
            },
            ensure_ascii=False,
        )
    )


def _run_loop_series(service: ExecutorService, first: dict[str, Any], params: dict[str, Any], project: Path) -> int:
    series_id = f"series-{first['goal_id']}"
    series_path = service.config.data_root / "operator-series" / f"{series_id}.json"
    goals = []
    prior_artifacts: list[str] = []
    dry_streak = 0
    current = first
    max_rounds = int(params.get("max_rounds", 5))
    dry_required = int(params.get("dry_rounds_required", 2))
    for round_number in range(1, max_rounds + 1):
        goals.append(current["goal_id"])
        finished = _wait(service, current["goal_id"])
        state = str((finished.get("runtime") or {}).get("effective_state") or finished["state"])
        if state != "COMPLETED":
            atomic_write_json(
                series_path,
                {
                    "schema_version": "agentos.operator-series.v1",
                    "series_id": series_id,
                    "state": "waiting" if state in WAITING else "failed",
                    "goal_ids": goals,
                    "round_number": round_number,
                    "dry_streak": dry_streak,
                    "updated_at": utc_now(),
                },
            )
            return 3 if state in WAITING else 1
        run_root = Path(finished["runtime"]["run_root"])
        decision_path = run_root / "completeness_decision.json"
        decision = read_json(decision_path)
        count = int(decision.get("new_findings_count", -1)) if isinstance(decision, dict) else -1
        if count < 0:
            raise ValueError("loop completeness artifact has an invalid new_findings_count")
        dry_streak = dry_streak + 1 if count == 0 else 0
        prior_artifacts.extend([str(run_root / "explore_round.md"), str(decision_path)])
        stop_reason = "consecutive-dry" if dry_streak >= dry_required else "max-rounds" if round_number >= max_rounds else None
        atomic_write_json(
            series_path,
            {
                "schema_version": "agentos.operator-series.v1",
                "series_id": series_id,
                "state": "completed" if stop_reason else "running",
                "goal_ids": goals,
                "round_number": round_number,
                "dry_streak": dry_streak,
                "new_findings_count": count,
                "stop_reason": stop_reason,
                "updated_at": utc_now(),
            },
        )
        print(json.dumps({"series_id": series_id, "round": round_number, "new_findings": count, "dry_streak": dry_streak, "stop": stop_reason}), flush=True)
        if stop_reason:
            return 0
        next_params = {
            **params,
            "round_number": round_number + 1,
            "prior_artifacts": prior_artifacts,
        }
        current = service.operator.create_run(
            template_id="loop-until-dry",
            parameters=next_params,
            project_root=project,
            approve_plan=True,
        )
        _print_created(current)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agentos", description="Run versioned Fable workflow templates through AgentOS.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("templates", help="List available workflow templates.")
    run = sub.add_parser("run", help="Render a template and optionally approve/execute it in the foreground.")
    run.add_argument("template_id")
    run.add_argument("--project", required=True)
    run.add_argument("--params-json")
    run.add_argument("--topic")
    run.add_argument("--target")
    run.add_argument("--objective")
    run.add_argument("--lane", action="append", help="Repeat for each fan-out lane angle.")
    run.add_argument("--n-lanes", type=int)
    run.add_argument("--concurrency", type=int)
    run.add_argument("--on-lane-error", choices=["terminate", "continue", "drop"])
    run.add_argument("--token-budget", type=int)
    run.add_argument("--node-timeout-s", type=int)
    run.add_argument("--max-rounds", type=int)
    run.add_argument("--dry-rounds-required", type=int)
    run.add_argument(
        "--approve-plan",
        action="store_true",
        help="Explicitly approve the rendered immutable plan and keep this process attached until completion or a gate.",
    )
    status = sub.add_parser("status", help="Show a goal and its operator template metadata.")
    status.add_argument("goal_id")
    session = sub.add_parser("session", help="Show the bounded structured event stream for one real node session.")
    session.add_argument("goal_id")
    session.add_argument("node_id")
    session.add_argument("--limit", type=int, default=100)
    return parser


def _run(args: argparse.Namespace) -> int:
    service = ExecutorService()
    if args.command == "templates":
        print(json.dumps(service.operator.catalog(), ensure_ascii=False, indent=2))
        return 0
    if args.command == "status":
        print(
            json.dumps(
                {"goal": service.store.get(args.goal_id, include_plan=True), "operator": service.operator.metadata(args.goal_id)},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if args.command == "session":
        print(json.dumps(service.operator.node_events(args.goal_id, args.node_id, limit=args.limit), ensure_ascii=False, indent=2))
        return 0

    params = _parameters(args)
    created = service.operator.create_run(
        template_id=args.template_id,
        parameters=params,
        project_root=Path(args.project),
        approve_plan=args.approve_plan,
    )
    _print_created(created)
    if not args.approve_plan:
        print("Rendered only. Review the immutable plan in the Operator UI, then approve explicitly.")
        return 0
    if args.template_id == "loop-until-dry":
        return _run_loop_series(service, created, params, Path(args.project))
    finished = _wait(service, created["goal_id"])
    state = str((finished.get("runtime") or {}).get("effective_state") or finished["state"])
    if state == "COMPLETED":
        return 0
    if state in WAITING:
        print(f"Run is waiting for human input: {state}", file=sys.stderr)
        return 3
    return 1


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return _run(args)
    except (ValueError, OSError) as exc:
        print(f"agentos: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
