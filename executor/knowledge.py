from __future__ import annotations

import hashlib
import json
import math
import os
import re
import signal
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any

import yaml

from executor.io import atomic_write_bytes, locked, utc_now
from executor.process_env import isolated_process_env
from server.redact import redact_string


QUERY_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
COLLECTION_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
GOAL_ID_RE = re.compile(r"^g-[a-z0-9-]{5,60}$")
PROJECT_COLLECTION = "project-documents"
PROJECT_EXCLUDED_PARTS = {
    ".git",
    ".pytest_cache",
    ".venv",
    "__pycache__",
    "build",
    "dist",
    "node_modules",
    "target",
    "var",
    "vendor",
    "venv",
}
PROJECT_DOCUMENT_MAX_BYTES = 2 * 1024 * 1024


def _clean(value: Any, limit: int) -> str:
    return re.sub(r"\s+", " ", redact_string(str(value or ""))).strip()[:limit]


class KnowledgeService:
    def __init__(self, config: Any) -> None:
        self.config = config

    def status(self) -> dict[str, Any]:
        binary = shutil.which(self.config.qmd_bin)
        return {
            "qmd_available": binary is not None,
            "collection": self.config.wiki_collection,
            "vault_available": self.config.wiki_vault_root.expanduser().is_dir(),
            "goal_context_enabled": bool(self.config.wiki_goal_context_enabled),
            "search_mode": "qmd-vector-with-bm25-fallback",
            "semantic_note": "vsearch is preferred; BM25 is returned explicitly if the local vector runtime fails",
        }

    def search_wiki(self, query: str, *, limit: int = 8, timeout_s: float = 25.0) -> dict[str, Any]:
        query = str(query or "").strip()
        if not 2 <= len(query) <= 500 or QUERY_CONTROL_RE.search(query):
            raise ValueError("knowledge query is invalid")
        limit = max(1, min(int(limit), 20))
        timeout_s = max(1.0, min(float(timeout_s), 25.0))
        collection = str(self.config.wiki_collection)
        if not COLLECTION_RE.fullmatch(collection):
            raise ValueError("wiki collection name is invalid")
        binary = shutil.which(self.config.qmd_bin)
        if binary is None:
            raise ValueError("qmd is unavailable")

        def run_bm25() -> subprocess.CompletedProcess[str]:
            try:
                result = subprocess.run(
                    [binary, "search", query, "-c", collection, "--format", "json", "--full-path", "-n", str(limit)],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=min(12.0, timeout_s),
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise ValueError("qmd search failed") from exc
            if result.returncode != 0:
                raise ValueError("qmd search failed")
            if len(result.stdout.encode("utf-8")) > 1024 * 1024:
                raise ValueError("qmd search response is too large")
            return result

        mode = "qmd-vector"
        try:
            completed = subprocess.run(
                [binary, "vsearch", query, "-c", collection, "--format", "json", "--full-path", "--no-gpu", "-n", str(limit)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            completed = None
        if completed is None or completed.returncode != 0:
            mode = "qmd-bm25-fallback"
            completed = run_bm25()
        if len(completed.stdout.encode("utf-8")) > 1024 * 1024:
            raise ValueError("qmd search response is too large")
        try:
            rows = json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            if mode != "qmd-vector":
                raise ValueError("qmd returned invalid JSON") from exc
            mode = "qmd-bm25-fallback"
            completed = run_bm25()
            try:
                rows = json.loads(completed.stdout)
            except json.JSONDecodeError as fallback_exc:
                raise ValueError("qmd returned invalid JSON") from fallback_exc
        vault = self.config.wiki_vault_root.expanduser().resolve(strict=True)
        results = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or not isinstance(row.get("file"), str):
                continue
            try:
                path = Path(row["file"]).expanduser().resolve(strict=True)
            except OSError:
                continue
            if not path.is_file() or not path.is_relative_to(vault):
                continue
            try:
                line = max(1, int(row.get("line") or 1))
                score = float(row.get("score") or 0)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(score):
                score = 0.0
            results.append(
                {
                    "path": str(path.relative_to(vault)),
                    "title": _clean(row.get("title") or path.stem, 240),
                    "snippet": _clean(row.get("snippet"), 1200),
                    "line": line,
                    "score": round(score, 4),
                }
            )
        return {"query": _clean(query, 500), "mode": mode, "collection": collection, "results": results}


class ProjectDocumentIndex:
    """Build one operator-requested QMD index at a time outside project trees."""

    def __init__(self, config: Any) -> None:
        self.config = config
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._process: subprocess.Popen[bytes] | None = None
        self._active_root: Path | None = None
        self._stop = threading.Event()

    def _workspace(self, root: Path, *, create: bool) -> Path:
        data_root = self.config.data_root.expanduser()
        if data_root.is_symlink():
            raise ValueError("platform data root cannot be a symlink")
        if create:
            data_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not data_root.is_dir():
            return data_root / "qmd-projects" / "missing"
        resolved_data = data_root.resolve(strict=True)
        base = resolved_data / "qmd-projects"
        if base.is_symlink():
            raise ValueError("project index root cannot be a symlink")
        if create:
            base.mkdir(parents=True, exist_ok=True, mode=0o700)
        key = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:20]
        workspace = base / key
        if workspace.is_symlink():
            raise ValueError("project index workspace cannot be a symlink")
        if create:
            workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
            if workspace.resolve(strict=True).parent != base.resolve(strict=True):
                raise ValueError("project index workspace escaped the platform data root")
        return workspace

    def _status_path(self, root: Path, *, create: bool = False) -> Path:
        return self._workspace(root, create=create) / "status.json"

    @staticmethod
    def _validate_workspace_children(workspace: Path, *, create_config: bool) -> None:
        if workspace.is_symlink() or not workspace.is_dir():
            raise ValueError("project index workspace is unavailable")
        resolved_workspace = workspace.resolve(strict=True)
        config_dir = workspace / "config"
        if config_dir.is_symlink():
            raise ValueError("project index config directory cannot be a symlink")
        if create_config:
            config_dir.mkdir(parents=False, exist_ok=True, mode=0o700)
        if config_dir.exists() and not config_dir.is_dir():
            raise ValueError("project index config path must be a directory")
        if config_dir.exists() and config_dir.resolve(strict=True).parent != resolved_workspace:
            raise ValueError("project index config escaped the workspace")
        for name in ("index.sqlite", "index.sqlite-wal", "index.sqlite-shm", "index.sqlite-journal"):
            if (workspace / name).is_symlink():
                raise ValueError("project index database files cannot be symlinks")
        for name in ("index.yml", "index.yaml"):
            if (config_dir / name).is_symlink():
                raise ValueError("project index config files cannot be symlinks")

    def _read_status(self, root: Path) -> dict[str, Any]:
        path = self._status_path(root)
        if not path.is_file() or path.is_symlink():
            return {
                "state": "NOT_INDEXED",
                "project_root": str(root),
                "mode": "explicit-build-required",
                "collection": PROJECT_COLLECTION,
            }
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {
                "state": "FAILED",
                "project_root": str(root),
                "mode": "isolated-qmd-project-index",
                "collection": PROJECT_COLLECTION,
                "error": "project index status is unreadable",
            }
        if not isinstance(value, dict) or value.get("project_root") != str(root):
            raise ValueError("project index metadata does not match the requested project")
        return value

    def status(self, project_root: str | Path) -> dict[str, Any]:
        root = self.config.validate_project_root(project_root)
        value = self._read_status(root)
        with self._lock:
            running = self._thread is not None and self._thread.is_alive() and self._active_root == root
        if value.get("state") == "BUILDING" and not running:
            value = {**value, "state": "INTERRUPTED", "error": "the previous sidecar stopped before indexing completed"}
        value["qmd_available"] = shutil.which(self.config.qmd_bin) is not None
        return value

    def start(self, project_root: str | Path) -> dict[str, Any]:
        root = self.config.validate_project_root(project_root)
        binary = shutil.which(self.config.qmd_bin)
        if binary is None:
            raise ValueError("qmd is unavailable")
        workspace = self._workspace(root, create=True)
        self._validate_workspace_children(workspace, create_config=True)
        previous = self._read_status(root)
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                if self._active_root == root:
                    return self.status(root)
                raise ValueError("another project document index is already building")
            self._stop.clear()
            status = {
                "schema_version": "agentos.project-qmd-index.v1",
                "state": "BUILDING",
                "project_root": str(root),
                "collection": PROJECT_COLLECTION,
                "mode": "isolated-qmd-project-index",
                "started_at": utc_now(),
                "previous_state": previous.get("state", "NOT_INDEXED"),
                "writes": str(workspace),
                "project_files_mutated": False,
            }
            atomic_write_bytes(self._status_path(root, create=True), (json.dumps(status, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            self._active_root = root
            self._thread = threading.Thread(
                target=self._build,
                args=(binary, root, workspace),
                name="agentos-project-qmd-index",
                daemon=True,
            )
            self._thread.start()
        return status

    def _environment(self, workspace: Path) -> dict[str, str]:
        return isolated_process_env(
            extra={
                "INDEX_PATH": str(workspace / "index.sqlite"),
                "QMD_CONFIG_DIR": str(workspace / "config"),
            }
        )

    @staticmethod
    def _remove_generated_tree(path: Path, workspace: Path) -> None:
        if not path.exists():
            return
        if path.is_symlink() or path.resolve(strict=True).parent != workspace.resolve(strict=True):
            raise ValueError("project index projection escaped the workspace")
        shutil.rmtree(path)

    def _refresh_projection(self, root: Path, workspace: Path) -> dict[str, Any]:
        projection = workspace / "projection"
        building = workspace / "projection-building"
        previous = workspace / "projection-previous"
        for path in (projection, building, previous):
            if path.is_symlink():
                raise ValueError("project index projection cannot be a symlink")
        self._remove_generated_tree(building, workspace)
        self._remove_generated_tree(previous, workspace)
        building.mkdir(mode=0o700)
        limit = max(100, min(int(self.config.document_scan_limit), 20000))
        byte_limit = max(PROJECT_DOCUMENT_MAX_BYTES, int(self.config.document_index_max_bytes))
        entries: dict[str, str] = {}
        total_bytes = 0
        projected_bytes = 0
        redacted_documents = 0
        redaction_markers = 0
        truncated = False
        for source in root.rglob("*.md"):
            if self._stop.is_set():
                raise RuntimeError("project index build was stopped")
            if len(entries) >= limit:
                truncated = True
                break
            try:
                if source.is_symlink() or not source.is_file():
                    continue
                relative = source.relative_to(root)
                if PROJECT_EXCLUDED_PARTS.intersection(relative.parts):
                    continue
                resolved = source.resolve(strict=True)
                if not resolved.is_relative_to(root):
                    continue
                stat = resolved.stat()
                if stat.st_size > PROJECT_DOCUMENT_MAX_BYTES:
                    continue
                if total_bytes + stat.st_size > byte_limit:
                    truncated = True
                    break
                content = resolved.read_bytes()
                if len(content) > PROJECT_DOCUMENT_MAX_BYTES or total_bytes + len(content) > byte_limit:
                    truncated = True
                    break
                try:
                    source_text = content.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                projected_text = redact_string(source_text)
                projected = projected_text.encode("utf-8")
                marker_count = projected_text.count("[REDACTED:")
                if marker_count:
                    redacted_documents += 1
                    redaction_markers += marker_count
                key = hashlib.sha256(str(relative).encode("utf-8")).hexdigest()[:24]
                generated = Path("documents") / key / "document.md"
                target = building / generated
                target.parent.mkdir(parents=True, exist_ok=False, mode=0o700)
                atomic_write_bytes(target, projected)
                entries[generated.as_posix()] = relative.as_posix()
                total_bytes += len(content)
                projected_bytes += len(projected)
            except (OSError, ValueError):
                continue
        manifest = {
            "schema_version": "agentos.project-qmd-projection.v1",
            "project_root": str(root),
            "documents": len(entries),
            "source_bytes": total_bytes,
            "projected_bytes": projected_bytes,
            "redacted_documents": redacted_documents,
            "redaction_markers": redaction_markers,
            "truncated": truncated,
            "entries": entries,
        }
        atomic_write_bytes(building / "manifest.json", (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        if projection.exists():
            os.replace(projection, previous)
        try:
            os.replace(building, projection)
        except OSError:
            if previous.exists() and not projection.exists():
                os.replace(previous, projection)
            raise
        self._remove_generated_tree(previous, workspace)
        return manifest

    def _configure_existing_collection(self, config_path: Path, projection: Path) -> None:
        if config_path.is_symlink() or config_path.stat().st_size > 1024 * 1024:
            raise ValueError("project index config is unsafe")
        try:
            config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as exc:
            raise ValueError("project index config is unreadable") from exc
        if not isinstance(config, dict):
            raise ValueError("project index config is invalid")
        collections = config.setdefault("collections", {})
        if not isinstance(collections, dict):
            raise ValueError("project index collections config is invalid")
        existing = collections.get(PROJECT_COLLECTION)
        collection = dict(existing) if isinstance(existing, dict) else {}
        collection["path"] = str(projection)
        collection["pattern"] = "**/*.md"
        collection.pop("update", None)
        collections[PROJECT_COLLECTION] = collection
        atomic_write_bytes(config_path, yaml.safe_dump(config, allow_unicode=True, sort_keys=False).encode("utf-8"))

    def _run(self, argv: list[str], *, root: Path, workspace: Path, timeout: float) -> None:
        if self._stop.is_set():
            raise RuntimeError("project index build was stopped")
        self._validate_workspace_children(workspace, create_config=True)
        try:
            process = subprocess.Popen(
                argv,
                cwd=root,
                env=self._environment(workspace),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            raise RuntimeError("qmd process could not start") from exc
        with self._lock:
            self._process = process
        try:
            returncode = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            self._terminate(process)
            raise RuntimeError("qmd project index step timed out") from exc
        finally:
            with self._lock:
                if self._process is process:
                    self._process = None
        if self._stop.is_set():
            raise RuntimeError("project index build was stopped")
        if returncode != 0:
            raise RuntimeError(f"qmd project index step failed with exit {returncode}")

    def _build(self, binary: str, root: Path, workspace: Path) -> None:
        config_path = workspace / "config" / "index.yml"
        try:
            projection_manifest = self._refresh_projection(root, workspace)
            projection = workspace / "projection"
            if config_path.is_file():
                self._configure_existing_collection(config_path, projection)
                self._run([binary, "update"], root=root, workspace=workspace, timeout=180)
            else:
                self._run(
                    [binary, "collection", "add", str(projection), "--name", PROJECT_COLLECTION, "--mask", "**/*.md"],
                    root=root,
                    workspace=workspace,
                    timeout=180,
                )
            self._run(
                [
                    binary,
                    "embed",
                    "-c",
                    PROJECT_COLLECTION,
                    "--no-gpu",
                    "--max-docs-per-batch",
                    "100",
                    "--max-batch-mb",
                    "32",
                ],
                root=root,
                workspace=workspace,
                timeout=float(self.config.document_index_timeout_s),
            )
            status = {
                "schema_version": "agentos.project-qmd-index.v1",
                "state": "READY",
                "project_root": str(root),
                "collection": PROJECT_COLLECTION,
                "mode": "qmd-project-vector",
                "updated_at": utc_now(),
                "writes": str(workspace),
                "project_files_mutated": False,
                "documents": projection_manifest["documents"],
                "source_bytes": projection_manifest["source_bytes"],
                "truncated": projection_manifest["truncated"],
            }
        except (OSError, RuntimeError, ValueError) as exc:
            status = {
                "schema_version": "agentos.project-qmd-index.v1",
                "state": "INTERRUPTED" if self._stop.is_set() else "FAILED",
                "project_root": str(root),
                "collection": PROJECT_COLLECTION,
                "mode": "isolated-qmd-project-index",
                "updated_at": utc_now(),
                "error": _clean(exc, 300),
                "writes": str(workspace),
                "project_files_mutated": False,
            }
        try:
            atomic_write_bytes(self._status_path(root, create=True), (json.dumps(status, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        finally:
            with self._lock:
                self._active_root = None
                self._thread = None

    def search(self, project_root: str | Path, query: str, *, limit: int = 12) -> dict[str, Any]:
        root = self.config.validate_project_root(project_root)
        query = str(query or "").strip()
        if not 2 <= len(query) <= 500 or QUERY_CONTROL_RE.search(query):
            raise ValueError("document query is invalid")
        limit = max(1, min(int(limit), 30))
        status = self.status(root)
        if status.get("state") != "READY":
            raise ValueError("project semantic index is not ready")
        binary = shutil.which(self.config.qmd_bin)
        if binary is None:
            raise ValueError("qmd is unavailable")
        workspace = self._workspace(root, create=False)
        self._validate_workspace_children(workspace, create_config=False)
        projection = workspace / "projection"
        manifest_path = projection / "manifest.json"
        if projection.is_symlink() or manifest_path.is_symlink():
            raise ValueError("project index projection is unsafe")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("project index projection manifest is unreadable") from exc
        if not isinstance(manifest, dict) or manifest.get("project_root") != str(root) or not isinstance(manifest.get("entries"), dict):
            raise ValueError("project index projection manifest is invalid")
        try:
            completed = subprocess.run(
                [
                    binary,
                    "vsearch",
                    query,
                    "-c",
                    PROJECT_COLLECTION,
                    "--format",
                    "json",
                    "--full-path",
                    "--no-gpu",
                    "-n",
                    str(limit),
                ],
                cwd=root,
                env=self._environment(workspace),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError("project vector search failed") from exc
        if completed.returncode != 0 or len(completed.stdout.encode("utf-8")) > 1024 * 1024:
            raise ValueError("project vector search failed")
        try:
            rows = json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            raise ValueError("project vector search returned invalid JSON") from exc
        results = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or not isinstance(row.get("file"), str):
                continue
            candidate = Path(row["file"]).expanduser()
            if not candidate.is_absolute():
                candidate = root / candidate
            try:
                path = candidate.resolve(strict=True)
            except OSError:
                continue
            if not path.is_file() or not path.is_relative_to(projection.resolve(strict=True)):
                continue
            generated = path.relative_to(projection.resolve(strict=True)).as_posix()
            original = manifest["entries"].get(generated)
            if not isinstance(original, str):
                continue
            try:
                source = (root / original).resolve(strict=True)
            except OSError:
                continue
            if not source.is_file() or not source.is_relative_to(root):
                continue
            try:
                line = max(1, int(row.get("line") or 1))
                score = float(row.get("score") or 0)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(score):
                score = 0.0
            results.append(
                {
                    "path": str(source.relative_to(root)),
                    "title": _clean(row.get("title") or source.stem, 240),
                    "snippet": _clean(row.get("snippet"), 1200),
                    "line": line,
                    "score": round(score, 4),
                }
            )
        return {
            "query": _clean(query, 500),
            "project_root": str(root),
            "mode": "qmd-project-vector",
            "collection": PROJECT_COLLECTION,
            "results": results,
            "index": status,
        }

    @staticmethod
    def _terminate(process: subprocess.Popen[bytes]) -> None:
        if process.poll() is not None:
            return
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            process = self._process
            thread = self._thread
        if process is not None:
            self._terminate(process)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)


class WikiStagingWriter:
    def __init__(self, config: Any) -> None:
        self.config = config

    def _boundary(self) -> dict[str, Any]:
        vault = self.config.wiki_vault_root.expanduser()
        if vault.is_symlink() or not vault.is_dir():
            return {"safe": False, "error": "wiki vault root is unavailable or a symlink", "formal_wiki_write": None}
        resolved_vault = vault.resolve(strict=True)
        raw_staging = vault / "raw-staging"
        if raw_staging.is_symlink():
            return {"safe": False, "error": "wiki raw-staging root cannot be a symlink", "formal_wiki_write": None}
        resolved_raw_staging = raw_staging.resolve(strict=False)
        if not resolved_raw_staging.is_relative_to(resolved_vault):
            return {"safe": False, "error": "wiki raw-staging root escaped the configured vault", "formal_wiki_write": None}
        root = (self.config.wiki_staging_root or (vault / "raw-staging" / "agentos")).expanduser()
        if root.is_symlink():
            return {"safe": False, "error": "wiki staging root cannot be a symlink", "formal_wiki_write": None}
        candidate = root.resolve(strict=False)
        inside_vault = candidate.is_relative_to(resolved_vault)
        inside_raw_staging = candidate.is_relative_to(resolved_raw_staging)
        safe = inside_vault and inside_raw_staging
        return {
            "safe": safe,
            "error": None if safe else "wiki staging root must stay inside the configured vault raw-staging subtree",
            "formal_wiki_write": inside_vault and not inside_raw_staging,
            "root": root,
            "candidate": candidate,
            "raw_staging_root": resolved_raw_staging,
        }

    def resolve_root(self) -> Path:
        boundary = self._boundary()
        if not boundary["safe"]:
            raise ValueError(str(boundary["error"]))
        root = boundary["root"]
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        resolved = root.resolve(strict=True)
        if not resolved.is_relative_to(boundary["raw_staging_root"]):
            raise ValueError("wiki staging root escaped raw-staging during creation")
        return resolved

    def status(self) -> dict[str, Any]:
        boundary = self._boundary()
        return {
            "enabled": bool(boundary["safe"]),
            "mode": "raw-staging-proposal-only",
            "formal_wiki_write": boundary["formal_wiki_write"],
            "boundary": "safe" if boundary["safe"] else "unsafe",
            "error": boundary["error"],
        }

    def write(self, goal: dict[str, Any], retro_summary: str) -> dict[str, Any]:
        goal_id = str(goal.get("goal_id", ""))
        if not GOAL_ID_RE.fullmatch(goal_id):
            raise ValueError("wiki proposal goal_id is invalid")
        summary = _clean(retro_summary, 2000)
        if len(summary) < 8:
            raise ValueError("wiki proposal requires a concrete retro_summary")
        root = self.resolve_root()
        path = root / f"agentos-{goal_id}.md"
        if path.is_symlink():
            raise ValueError("wiki proposal target cannot be a symlink")
        title = _clean(goal.get("redacted_title") or goal_id, 180)
        body = (
            "---\n"
            "status: proposed\n"
            "origin: agentos-cockpit\n"
            f"goal_id: {goal_id}\n"
            f"proposed_at: {utc_now()}\n"
            "review_required: true\n"
            "---\n\n"
            f"# {title}\n\n"
            "> 此文件只在 raw-staging 中等待人工 review；尚未进入正式 wiki。\n\n"
            "## 提议沉淀\n\n"
            f"{summary}\n"
        ).encode("utf-8")
        with locked(root / ".agentos-wiki-staging.lock"):
            if path.exists():
                existing = path.read_text(encoding="utf-8", errors="replace")
                if f"goal_id: {goal_id}" not in existing:
                    raise ValueError("wiki proposal filename collision")
            else:
                atomic_write_bytes(path, body)
        return {"path": str(path), "mode": "raw-staging-proposal", "review_required": True}
