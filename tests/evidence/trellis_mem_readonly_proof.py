#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from server.adapters.trellis_mem import TrellisMemService  # noqa: E402
from tests.writeaudit import diff_manifests, snapshot  # noqa: E402

EVIDENCE_PATH = ROOT / "tests" / "evidence" / "trellis-mem-readonly-0708.txt"


def _manifest_hash(manifest: dict) -> str:
    import hashlib

    rows = [
        {
            "path": item.path,
            "inode": item.inode,
            "size": item.size,
            "mtime_ns": item.mtime_ns,
            "sha256": item.sha256,
        }
        for item in manifest.values()
    ]
    blob = json.dumps(sorted(rows, key=lambda row: row["path"]), sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _file_count(path: Path) -> int:
    count = 0
    for _dirpath, _dirnames, filenames in os.walk(path):
        count += len(filenames)
    return count


def _select_smallest_trellis(buckets: list[dict]) -> Path | None:
    candidates: list[tuple[int, Path]] = []
    home_trellis = (Path.home() / ".trellis").resolve(strict=False)
    for bucket in buckets:
        label = bucket.get("label")
        if not isinstance(label, str):
            continue
        cwd = Path.home() / label[2:] if label.startswith("~/") else Path(label).expanduser()
        trellis_dir = cwd / ".trellis"
        if trellis_dir.is_dir() and trellis_dir.resolve(strict=False) != home_trellis:
            candidates.append((_file_count(trellis_dir), trellis_dir))
    if not candidates:
        return None
    return sorted(candidates, key=lambda item: item[0])[0][1]


def main() -> int:
    service = TrellisMemService()
    buckets_result = service.refresh_buckets(force=True)
    if buckets_result.status == "error":
        EVIDENCE_PATH.write_text(f"RESULT: ERROR\nreason={buckets_result.reason}\n", encoding="utf-8")
        return 2
    buckets = buckets_result.data.get("items", [])
    if not buckets:
        EVIDENCE_PATH.write_text("RESULT: ERROR\nreason=no buckets\n", encoding="utf-8")
        return 2

    roots = [Path.home() / ".trellis"]
    smallest = _select_smallest_trellis(buckets)
    if smallest is not None:
        roots.append(smallest)
    roots = [root for root in roots if root.exists()]

    before = {str(root): snapshot(root) for root in roots}
    bucket_id = buckets[0]["id"]
    search_result = service.search(bucket_id, "agentos")
    after = {str(root): snapshot(root) for root in roots}

    diffs = {root: diff_manifests(before[root], after[root]) for root in before}
    flat_diffs = [diff for root_diffs in diffs.values() for diff in root_diffs]
    conclusion = "ZERO_WRITE" if not flat_diffs else "WRITE_DIFF_DETECTED"
    lines = [
        "trellis_mem readonly proof 2026-07-08",
        f"RESULT: {conclusion}",
        f"buckets_count={len(buckets)}",
        f"search_status={search_result.status}",
        f"search_count={search_result.data.get('count') if isinstance(search_result.data, dict) else 'n/a'}",
    ]
    for root in before:
        lines.append(f"root={root}")
        lines.append(f"before_manifest_hash={_manifest_hash(before[root])}")
        lines.append(f"after_manifest_hash={_manifest_hash(after[root])}")
        root_diffs = diffs[root]
        lines.append(f"diff_count={len(root_diffs)}")
        for diff in root_diffs[:20]:
            lines.append(f"diff={diff['change']} {diff['path']}")
    EVIDENCE_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0 if not flat_diffs else 1


if __name__ == "__main__":
    raise SystemExit(main())
