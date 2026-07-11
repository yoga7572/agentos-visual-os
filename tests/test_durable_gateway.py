from __future__ import annotations

import concurrent.futures
import json
import subprocess
from pathlib import Path

import pytest

from executor.durable import mutate_durable, validate_durable_ledger
from executor.io import atomic_write_json, read_json, utc_now


ENGINE_COMPILER = Path.home() / "agentos-engine" / "plan-compile.js"


def _ledger(run_root: Path) -> dict:
    return {
        "schema_version": "agentos.durable.v1",
        "plan_id": "plan-stress",
        "runTag": "run-stress",
        "runRoot": str(run_root),
        "artifacts_dir": str(run_root.parent),
        "plan_path": str(run_root / "plan.json"),
        "plan_sha256": "a" * 64,
        "compiler_path": str(ENGINE_COMPILER),
        "compiler_sha256": "b" * 64,
        "compiled_path": str(run_root / "_compiled.js"),
        "compiled_sha256": "c" * 64,
        "generation": 1,
        "workflow_run_id": None,
        "state": "running",
        "health": "ok",
        "pause_kind": None,
        "pid": None,
        "host": "test-host",
        "started_at": utc_now(),
        "updated_at": utc_now(),
        "heartbeat_at": utc_now(),
        "heartbeat_ttl_s": 180,
        "current_layer": 0,
        "current_nodes": [],
        "last_completed_layer": -1,
        "node_status": {f"node-{index}": "pending" for index in range(100)},
        "artifacts": {},
        "pending_gates": [],
        "paused_envelope_path": None,
        "last_error": None,
        "last_return_envelope": {},
        "next_action": {"kind": "resume_workflow", "reason": "stress test active", "command_hint": ""},
    }


def test_concurrent_durable_mutations_are_serialized_and_every_snapshot_passes_engine_validator(tmp_path):
    run_root = tmp_path / "run"
    run_root.mkdir()
    atomic_write_json(run_root / "_durable.json", _ledger(run_root))

    def record(index: int) -> None:
        mutate_durable(
            run_root,
            {
                "node_status": {f"node-{index}": "done"},
                "token_usage": {f"node-{index}": {"input_tokens": index + 1, "output_tokens": 1}},
            },
            writer=f"stress-{index}",
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(record, range(100)))

    final = read_json(run_root / "_durable.json")
    assert final["sidecar_revision"] == 100
    assert len(final["token_usage"]) == 100
    assert set(final["node_status"].values()) == {"done"}
    assert validate_durable_ledger(final) == []

    history = run_root / "_durable.history.jsonl"
    rows = [json.loads(line) for line in history.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 100
    assert sorted(row["revision"] for row in rows) == list(range(1, 101))
    check = subprocess.run(
        [
            "node",
            "-e",
            "const fs=require('fs');const M=require(process.argv[1]);const rows=fs.readFileSync(process.argv[2],'utf8').trim().split(/\\n/).map(JSON.parse);const bad=rows.flatMap((r,i)=>M.validateDurableLedger(r.ledger).map(e=>`${i}:${e}`));if(bad.length){console.error(bad.join('\\n'));process.exit(1)}",
            str(ENGINE_COMPILER),
            str(history),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert check.returncode == 0, check.stderr


def test_durable_gateway_rejects_unknown_schema_and_illegal_enum(tmp_path):
    run_root = tmp_path / "run"
    run_root.mkdir()
    ledger = _ledger(run_root)
    atomic_write_json(run_root / "_durable.json", ledger)

    with pytest.raises(ValueError, match="durable mutation refused"):
        mutate_durable(run_root, {"health": "waiting_human"}, writer="test")

    ledger["schema_version"] = "agentos.durable.v2"
    atomic_write_json(run_root / "_durable.json", ledger)
    with pytest.raises(ValueError, match="unknown durable schema"):
        mutate_durable(run_root, {"health": "ok"}, writer="test")
