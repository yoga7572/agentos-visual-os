from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from executor.io import read_json, sha256_file, utc_now


ACTION_KIND = "document-archive-move-v1"
DESTINATION_ROOT = Path("_archive/agentos-proposed")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _validate_relative_markdown(value: Any) -> Path:
    if not isinstance(value, str) or not value or len(value) > 1000:
        raise ValueError("proposal document path is invalid")
    relative = Path(value)
    if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
        raise ValueError("proposal document path must be a normalized relative path")
    if relative.suffix.lower() != ".md" or ".git" in relative.parts:
        raise ValueError("proposal document path must be project markdown outside .git")
    return relative


def _reject_symlink_components(root: Path, path: Path) -> None:
    relative = path.relative_to(root)
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"symlink component is forbidden: {relative}")


def _preflight(action: dict[str, Any], project_root: Path, goal_dir: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if action.get("kind") != ACTION_KIND:
        raise ValueError("unsupported deterministic document action")
    proposal_path_value = action.get("proposal_path")
    proposal_sha256 = action.get("proposal_sha256")
    if not isinstance(proposal_path_value, str) or not SHA256_RE.fullmatch(str(proposal_sha256 or "")):
        raise ValueError("deterministic action proposal metadata is invalid")
    proposal_path = Path(proposal_path_value)
    if proposal_path.is_symlink():
        raise ValueError("archive proposal cannot be a symlink")
    proposal_path = proposal_path.resolve(strict=True)
    if not proposal_path.is_relative_to(goal_dir.resolve(strict=True)):
        raise ValueError("archive proposal escaped the goal directory")
    if sha256_file(proposal_path) != proposal_sha256:
        raise ValueError("archive proposal changed after plan approval")

    proposal = read_json(proposal_path)
    if proposal.get("schema_version") != "agentos.document-archive-proposal.v1":
        raise ValueError("archive proposal schema is unsupported")
    if proposal.get("mode") != "move-only-after-human-gate" or proposal.get("destination") != f"{DESTINATION_ROOT}/":
        raise ValueError("archive proposal mode or destination is not controlled")
    declared_root = Path(str(proposal.get("project_root", ""))).resolve(strict=True)
    if declared_root != project_root:
        raise ValueError("archive proposal project root does not match the approved goal")
    documents = proposal.get("documents")
    if not isinstance(documents, list) or not 1 <= len(documents) <= 200:
        raise ValueError("archive proposal must contain 1-200 documents")

    archive_root = project_root / DESTINATION_ROOT
    _reject_symlink_components(project_root, archive_root)
    if archive_root.exists() and not archive_root.is_dir():
        raise ValueError("archive destination root is not a directory")

    rows: list[dict[str, Any]] = []
    seen_sources: set[Path] = set()
    seen_destinations: set[Path] = set()
    for item in documents:
        if not isinstance(item, dict):
            raise ValueError("archive proposal document entry must be an object")
        relative = _validate_relative_markdown(item.get("path"))
        expected_sha = str(item.get("sha256", ""))
        if not SHA256_RE.fullmatch(expected_sha):
            raise ValueError("archive proposal document hash is invalid")
        source = project_root / relative
        _reject_symlink_components(project_root, source)
        source = source.resolve(strict=True)
        if not source.is_relative_to(project_root) or not source.is_file():
            raise ValueError(f"archive source is not a project file: {relative}")
        if source in seen_sources:
            raise ValueError(f"archive proposal repeats source: {relative}")
        if sha256_file(source) != expected_sha or source.stat().st_size != int(item.get("bytes", -1)):
            raise ValueError(f"archive source changed after proposal: {relative}")

        destination = project_root / DESTINATION_ROOT / relative
        _reject_symlink_components(project_root, destination)
        if destination.exists() or destination.is_symlink():
            raise ValueError(f"archive destination already exists: {destination.relative_to(project_root)}")
        parent = destination.parent
        while parent != project_root:
            if parent.exists() and not parent.is_dir():
                raise ValueError(f"archive destination parent is not a directory: {parent.relative_to(project_root)}")
            parent = parent.parent
        if destination in seen_destinations:
            raise ValueError(f"archive proposal repeats destination: {destination.relative_to(project_root)}")
        seen_sources.add(source)
        seen_destinations.add(destination)
        rows.append(
            {
                "source": source,
                "destination": destination,
                "source_relative": relative.as_posix(),
                "destination_relative": destination.relative_to(project_root).as_posix(),
                "sha256": expected_sha,
                "bytes": source.stat().st_size,
                "result": "preflight-ready",
            }
        )
    return proposal, rows


def run_document_archive_move(action: dict[str, Any], *, project_root: Path, goal_dir: Path) -> dict[str, Any]:
    project_root = project_root.resolve(strict=True)
    report: dict[str, Any] = {
        "kind": ACTION_KIND,
        "started_at": utc_now(),
        "project_root": str(project_root),
        "success": False,
        "rollback_complete": True,
        "rows": [],
        "error_class": None,
        "error": None,
    }
    try:
        _proposal, rows = _preflight(action, project_root, goal_dir)
        report["rows"] = rows
    except (OSError, ValueError, TypeError) as exc:
        report["error_class"] = exc.__class__.__name__
        report["error"] = str(exc)
        report["finished_at"] = utc_now()
        return report

    moved: list[dict[str, Any]] = []
    created_directories: set[Path] = set()
    try:
        for row in report["rows"]:
            source = row["source"]
            destination = row["destination"]
            if sha256_file(source) != row["sha256"]:
                raise ValueError(f"archive source changed during execution: {row['source_relative']}")
            if destination.exists() or destination.is_symlink():
                raise ValueError(f"archive destination appeared during execution: {row['destination_relative']}")
            missing_parents = []
            parent = destination.parent
            while parent != project_root and not parent.exists():
                missing_parents.append(parent)
                parent = parent.parent
            destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            created_directories.update(missing_parents)
            os.replace(source, destination)
            if not destination.is_file() or sha256_file(destination) != row["sha256"]:
                raise OSError(f"archive destination verification failed: {row['destination_relative']}")
            row["result"] = "moved"
            moved.append(row)
        report["success"] = True
    except (OSError, ValueError) as exc:
        report["error_class"] = exc.__class__.__name__
        report["error"] = str(exc)
        rollback_complete = True
        for row in reversed(moved):
            source = row["source"]
            destination = row["destination"]
            try:
                if source.exists() or not destination.is_file() or sha256_file(destination) != row["sha256"]:
                    raise OSError("rollback precondition failed")
                os.replace(destination, source)
                row["result"] = "rolled-back"
            except OSError:
                row["result"] = "rollback-failed"
                rollback_complete = False
        report["rollback_complete"] = rollback_complete
        for directory in sorted(created_directories, key=lambda path: len(path.parts), reverse=True):
            try:
                directory.rmdir()
            except OSError:
                pass
    report["finished_at"] = utc_now()
    return report


def render_document_archive_report(report: dict[str, Any]) -> str:
    verdict = "PASS" if report.get("success") else "FAIL"
    lines = [
        f"# Deterministic Document Archive · {verdict}",
        "",
        f"- Project root: `{report.get('project_root', '')}`",
        f"- Action: `{report.get('kind', '')}`",
        f"- Rollback complete: `{str(bool(report.get('rollback_complete'))).lower()}`",
    ]
    if report.get("error"):
        lines.append(f"- Error: `{report.get('error_class')}` — {report.get('error')}")
    lines.extend(["", "| Source | Destination | SHA-256 | Bytes | Result |", "|---|---|---|---:|---|"])
    for row in report.get("rows", []):
        lines.append(
            f"| `{row['source_relative']}` | `{row['destination_relative']}` | `{row['sha256']}` | {row['bytes']} | `{row['result']}` |"
        )
    lines.extend(["", f"Started: `{report.get('started_at', '')}`  ", f"Finished: `{report.get('finished_at', '')}`"])
    return "\n".join(lines).rstrip() + "\n"
