#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict
from pathlib import Path
from typing import Any

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests.engine import ENGINE_ROOT  # noqa: E402
from tests.writeaudit import FileManifest, diff_manifests, file_sha256, snapshot  # noqa: E402

SOURCE_IDS = [
    "tmux",
    "trellis-tasks",
    "trellis-mem",
    "claude-sessions",
    "qmd-freshness",
    "agentos-runs",
    "skills",
    "mcp-config",
    "hooks",
    "codex-events",
    "cc-live",
    "fanout-live",
    "proc-probe",
]
STATIC_AUDIT_PATHS = [
    Path.home() / ".cache" / "qmd" / "index.sqlite",
    Path.home() / ".cache" / "qmd" / "index.sqlite-wal",
    Path.home() / ".cache" / "qmd" / "index.sqlite-shm",
    Path.home() / "LLMwiki" / "wiki",
    Path.home() / ".trellis",
    Path.home() / ".claude" / "projects",
    Path.home() / ".claude" / "skills",
    Path.home() / ".claude" / "settings.json",
    Path.home() / ".claude" / "hooks",
    Path.home() / ".claude.json",
    ENGINE_ROOT,
]
DISCOVERY_BASES = [
    Path.home() / "projects",
    Path.home() / "workspace",
    Path.home() / "work",
]
REPO_EXCLUDES = {".git", ".venv", ".pytest_cache", "var"}


def _manifest_for_file(path: Path) -> dict[str, FileManifest]:
    stat = path.stat()
    return {
        path.name: FileManifest(
            path=path.name,
            inode=stat.st_ino,
            size=stat.st_size,
            mtime_ns=stat.st_mtime_ns,
            sha256=file_sha256(path),
        )
    }


def _snapshot_path(path: Path) -> dict[str, FileManifest]:
    if path.is_file():
        return _manifest_for_file(path)
    return snapshot(path)


def _snapshot_repo_read_surface() -> dict[str, FileManifest]:
    manifest: dict[str, FileManifest] = {}
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [name for name in sorted(dirnames) if name not in REPO_EXCLUDES]
        for filename in sorted(filenames):
            path = Path(dirpath) / filename
            stat = path.stat()
            rel = path.relative_to(ROOT).as_posix()
            manifest[rel] = FileManifest(rel, stat.st_ino, stat.st_size, stat.st_mtime_ns, file_sha256(path))
    return manifest


def _discover_source_dirs() -> list[Path]:
    found: list[Path] = []
    for base in DISCOVERY_BASES:
        if not base.is_dir():
            continue
        candidates = [base]
        try:
            candidates.extend(path for path in base.iterdir() if path.is_dir())
        except OSError:
            continue
        for candidate in candidates:
            trellis = candidate / ".trellis"
            codex = candidate / ".codex"
            if trellis.is_dir():
                found.append(trellis)
            if codex.is_dir():
                found.append(codex)
    return found


def _audit_paths() -> list[Path]:
    seen: set[str] = set()
    paths: list[Path] = []
    for path in [*STATIC_AUDIT_PATHS, *_discover_source_dirs()]:
        if not path.exists():
            continue
        key = str(path.resolve(strict=False))
        if key in seen:
            continue
        seen.add(key)
        paths.append(path)
    return paths


def _manifest_hash(manifest: dict[str, FileManifest]) -> str:
    rows = [asdict(item) for item in manifest.values()]
    blob = json.dumps(sorted(rows, key=lambda row: row["path"]), sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _jsonable(value: Any) -> Any:
    if isinstance(value, FileManifest):
        return asdict(value)
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    return value


def _jsonable_diff(diff: dict[str, Any]) -> dict[str, Any]:
    return _jsonable(diff)


def _get_json(base_url: str, path: str, params: dict[str, str] | None = None) -> Any:
    query = f"?{urllib.parse.urlencode(params)}" if params else ""
    with urllib.request.urlopen(f"{base_url}{path}{query}", timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))


def _hit_readonly_endpoints(base_url: str) -> list[str]:
    hit = ["/api/approvals", "/api/overview", "/api/fleet"]
    _get_json(base_url, "/api/approvals")
    _get_json(base_url, "/api/fleet")
    overview = _get_json(base_url, "/api/overview")
    sources = overview.get("sources", []) if isinstance(overview, dict) else []
    for source_id in SOURCE_IDS:
        _get_json(base_url, f"/api/sources/{source_id}", {"limit": "50"})
        hit.append(f"/api/sources/{source_id}")

    _get_json(base_url, "/api/sources/trellis-mem/buckets")
    hit.append("/api/sources/trellis-mem/buckets")

    codex = next((item for item in sources if item.get("data", {}).get("id") == "codex-events"), None)
    codex_items = codex.get("data", {}).get("items", []) if isinstance(codex, dict) else []
    if codex_items:
        first = codex_items[0]
        _get_json(base_url, "/api/sources/codex-events/tail", {"file": first["id"], "token": first["token"]})
        hit.append("/api/sources/codex-events/tail")
    return hit


def main() -> int:
    parser = argparse.ArgumentParser(description="audit read-only source roots around one service API sweep")
    parser.add_argument("--port", type=int, default=int(os.environ.get("AVOS_PORT", "6890")))
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    args = parser.parse_args()

    paths = _audit_paths()
    before = {str(path): _snapshot_path(path) for path in paths}
    before["repo_without_var"] = _snapshot_repo_read_surface()
    base_url = f"http://127.0.0.1:{args.port}"
    try:
        hit = _hit_readonly_endpoints(base_url)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        print(f"RESULT: ERROR\nreason={exc}", file=sys.stderr)
        return 2
    after = {str(path): _snapshot_path(path) for path in paths}
    after["repo_without_var"] = _snapshot_repo_read_surface()
    diffs = {root: diff_manifests(before[root], after[root]) for root in before}
    flat = [{"root": root, **_jsonable_diff(diff)} for root, root_diffs in diffs.items() for diff in root_diffs]
    payload = {
        "result": "ZERO_WRITE" if not flat else "WRITE_DIFF_DETECTED",
        "endpoint_count": len(hit),
        "roots": [
            {
                "root": root,
                "before_hash": _manifest_hash(before[root]),
                "after_hash": _manifest_hash(after[root]),
                "diff_count": len(diffs[root]),
            }
            for root in before
        ],
        "diffs": flat[:50],
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"RESULT: {payload['result']}")
        print(f"endpoint_count={payload['endpoint_count']}")
        for row in payload["roots"]:
            print(f"root={row['root']}")
            print(f"before_manifest_hash={row['before_hash']}")
            print(f"after_manifest_hash={row['after_hash']}")
            print(f"diff_count={row['diff_count']}")
        for diff in payload["diffs"]:
            print(f"diff={diff['root']} {diff['change']} {diff['path']}")
    return 0 if not flat else 1


if __name__ == "__main__":
    raise SystemExit(main())
