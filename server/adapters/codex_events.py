from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any

from server.contracts import SourceResult

DEFAULT_CODEX_EVENT_ROOTS = [
    Path.home() / "projects",
    Path.home() / "workspace",
    Path.home() / "work",
]
DEFAULT_INDEX_PATH = Path(__file__).resolve().parents[2] / "var" / "index" / "codex_events.json"
MAX_ROOT_DEPTH = 5
HASH_HEX_CHARS = 24
HEAD_PROBE_LIMIT = 1024


def _roots_from_env() -> list[Path]:
    raw = os.environ.get("CODEX_EVENTS_ROOTS")
    if not raw:
        return DEFAULT_CODEX_EVENT_ROOTS
    return [Path(part).expanduser() for part in raw.split(os.pathsep) if part.strip()]


def _short_hash(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()[:HASH_HEX_CHARS]


def _file_id(path: Path) -> str:
    return "ce_" + _short_hash(str(path).encode("utf-8"))[:16]


def _head_hash(path: Path, length: int = HEAD_PROBE_LIMIT) -> str:
    with path.open("rb") as handle:
        return _short_hash(handle.read(max(0, length)))


def _prefix_hashes(value: bytes) -> dict[str, str]:
    hashes = {"0": _short_hash(b"")}
    digest = hashlib.sha256()
    for index, byte in enumerate(value, start=1):
        digest.update(bytes((byte,)))
        hashes[str(index)] = digest.hexdigest()[:HASH_HEX_CHARS]
    return hashes


def _head_probe(path: Path) -> dict[str, Any]:
    with path.open("rb") as handle:
        head = handle.read(HEAD_PROBE_LIMIT)
    return {
        "head_1k_hash": _short_hash(head),
        "head_probe_len": len(head),
        "head_probe_hashes": _prefix_hashes(head),
    }


def _line_count_est(path: Path) -> int:
    count = 0
    with path.open("rb") as handle:
        for _ in handle:
            count += 1
    return count


def _timestamp(row: dict[str, Any]) -> str | None:
    for key in ("timestamp", "created_at", "createdAt", "time"):
        value = row.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _event_projection(row: dict[str, Any]) -> dict[str, Any]:
    event: dict[str, Any] = {"type": str(row.get("type") or "unknown")}
    item = row.get("item")
    if isinstance(item, dict) and isinstance(item.get("type"), str):
        event["item_type"] = item["type"]
    elif isinstance(row.get("item_type"), str):
        event["item_type"] = row["item_type"]
    ts = _timestamp(row)
    if ts:
        event["timestamp"] = ts[:120]
    return event


class CodexEventsAdapter:
    id = "codex-events"
    interval = 15

    def __init__(self, roots: list[str | Path] | None = None, index_path: str | Path = DEFAULT_INDEX_PATH, max_depth: int = MAX_ROOT_DEPTH) -> None:
        self.roots = [Path(path).expanduser() for path in (roots if roots is not None else _roots_from_env())]
        self.index_path = Path(index_path)
        self.max_depth = max_depth
        self._files: dict[str, dict[str, Any]] = {}
        self._tokens: dict[str, tuple[str, int]] = {}

    def collect(self) -> SourceResult:
        started = time.monotonic()
        errors: list[dict[str, str]] = []
        discovered: dict[str, Path] = {}
        for root in self.roots:
            if not root.exists() or not root.is_dir():
                continue
            for codex_dir in self._find_codex_dirs(root, errors):
                try:
                    candidates = sorted(codex_dir.glob("*.events.jsonl"), key=lambda path: path.name)
                except OSError as exc:
                    errors.append({"root": str(codex_dir), "reason": f"glob failed: {exc.__class__.__name__}"})
                    continue
                for path in candidates:
                    if path.is_file():
                        discovered[_file_id(path)] = path

        current_ids = set(discovered)
        for file_id in list(self._files):
            if file_id not in current_ids:
                self._files.pop(file_id, None)
        for file_id, path in discovered.items():
            try:
                stat = path.stat()
                head = _head_probe(path)
                line_est = _line_count_est(path)
            except FileNotFoundError:
                continue
            except PermissionError:
                errors.append({"file": file_id, "reason": "permission denied"})
                continue
            except OSError as exc:
                errors.append({"file": file_id, "reason": f"stat failed: {exc.__class__.__name__}"})
                continue
            state = self._files.get(file_id)
            if state is None:
                state = {"generation": 1, "offset": 0}
            else:
                self._maybe_reset(state, stat, head)
            state.update(
                {
                    "id": file_id,
                    "path": path,
                    "basename": path.name,
                    "dev": int(stat.st_dev),
                    "inode": int(stat.st_ino),
                    "size": int(stat.st_size),
                    "mtime": float(stat.st_mtime),
                    "head_1k_hash": head["head_1k_hash"],
                    "head_probe_len": head["head_probe_len"],
                    "head_probe_hashes": head["head_probe_hashes"],
                    "line_count_est": line_est,
                }
            )
            self._files[file_id] = state
        data = {
            "items": [self._public_file(item) for item in sorted(self._files.values(), key=lambda row: (row.get("mtime") or 0), reverse=True)],
            "count": len(self._files),
            "roots": [str(path) for path in self.roots],
            "scan_ms": int((time.monotonic() - started) * 1000),
            "errors": errors,
        }
        self._write_index(data)
        if errors:
            return SourceResult(status="degraded", error_code="parse_error", reason="codex events discovered with skipped paths", partial=True, data=data)
        if not self._files:
            return SourceResult.empty("no project-level .codex/*.events.jsonl files discovered", data=data)
        return SourceResult(status="ok", reason="codex event files registered", data=data)

    def _find_codex_dirs(self, root: Path, errors: list[dict[str, str]]) -> list[Path]:
        found: list[Path] = []
        stack: list[tuple[Path, int]] = [(root, 0)]
        seen: set[str] = set()
        while stack:
            current, depth = stack.pop()
            try:
                real = str(current.resolve(strict=False))
            except OSError:
                real = str(current)
            if real in seen:
                continue
            seen.add(real)
            if current.name in {".git", "node_modules", ".venv", "venv", "__pycache__"}:
                continue
            if current.name == ".codex":
                if current.parts[-2:] != (".codex", "sessions"):
                    found.append(current)
                continue
            if depth >= self.max_depth:
                continue
            try:
                children = list(current.iterdir())
            except PermissionError:
                errors.append({"root": str(current), "reason": "permission denied"})
                continue
            except OSError:
                continue
            for child in children:
                if child.is_dir() and not child.is_symlink():
                    stack.append((child, depth + 1))
        return found

    def _public_file(self, item: dict[str, Any]) -> dict[str, Any]:
        token = self._issue_token(str(item["id"]), int(item.get("generation", 1)))
        return {
            "id": item["id"],
            "basename": item.get("basename"),
            "line_count_est": item.get("line_count_est", 0),
            "mtime": item.get("mtime"),
            "size": item.get("size", 0),
            "generation": item.get("generation", 1),
            "token": token,
        }

    def _issue_token(self, file_id: str, generation: int) -> str:
        token = "tok_" + secrets.token_urlsafe(18)
        self._tokens[token] = (file_id, generation)
        if len(self._tokens) > 5000:
            for key in list(self._tokens)[:1000]:
                self._tokens.pop(key, None)
        return token

    def _validate_token(self, file_id: str, token: str | None) -> SourceResult | None:
        if not token:
            return None
        known = self._tokens.get(token)
        if known is None or known[0] != file_id:
            return SourceResult(status="error", error_code="permission_denied", reason="invalid codex events tail token", data={"items": [], "count": 0})
        return None

    def _maybe_reset(self, state: dict[str, Any], stat: os.stat_result, head: dict[str, Any]) -> bool:
        changed = int(stat.st_dev) != state.get("dev") or int(stat.st_ino) != state.get("inode")
        truncated = int(stat.st_size) < int(state.get("offset", 0))
        raw_old_probe_len = state.get("head_probe_len")
        old_probe_len = int(raw_old_probe_len) if raw_old_probe_len is not None else min(int(state.get("size") or 0), HEAD_PROBE_LIMIT)
        probe_len = min(int(stat.st_size), old_probe_len, HEAD_PROBE_LIMIT)
        old_prefix_hashes = state.get("head_probe_hashes")
        old_hash = old_prefix_hashes.get(str(probe_len)) if isinstance(old_prefix_hashes, dict) else None
        if old_hash is None and probe_len == old_probe_len:
            old_hash = state.get("head_1k_hash")
        new_prefix_hashes = head.get("head_probe_hashes")
        new_hash = new_prefix_hashes.get(str(probe_len)) if isinstance(new_prefix_hashes, dict) else None
        head_changed = old_hash is not None and new_hash is not None and old_hash != new_hash
        if changed or truncated or head_changed:
            state["generation"] = int(state.get("generation", 1)) + 1
            state["offset"] = 0
            state["reset_reason"] = "inode_or_dev" if changed else "size_truncated" if truncated else "head_1k_hash"
            return True
        state.pop("reset_reason", None)
        return False

    def tail_result(self, file_id: str, token: str | None) -> SourceResult:
        state = self._files.get(file_id)
        if state is None:
            return SourceResult(status="error", error_code="permission_denied", reason="unknown codex events file id", data={"items": [], "count": 0})
        invalid = self._validate_token(file_id, token)
        if invalid is not None:
            return invalid
        path = state.get("path")
        if not isinstance(path, Path):
            return SourceResult(status="error", error_code="parse_error", reason="codex events path not registered in memory", data={"items": [], "count": 0})
        try:
            stat = path.stat()
            head = _head_probe(path)
        except FileNotFoundError:
            return SourceResult(status="error", error_code="permission_denied", reason="codex events file disappeared", data={"items": [], "count": 0, "file": file_id})
        except PermissionError as exc:
            return SourceResult(status="error", error_code="permission_denied", reason=str(exc), data={"items": [], "count": 0, "file": file_id})
        except OSError as exc:
            return SourceResult(status="error", error_code="parse_error", reason=f"codex events stat failed: {exc.__class__.__name__}", data={"items": [], "count": 0, "file": file_id})
        reset = self._maybe_reset(state, stat, head)
        events: list[dict[str, Any]] = []
        bad_lines = 0
        start_offset = int(state.get("offset", 0))
        offset = start_offset
        try:
            with path.open("rb") as handle:
                handle.seek(start_offset)
                while True:
                    raw = handle.readline()
                    if not raw:
                        break
                    offset = handle.tell()
                    if not raw.strip():
                        continue
                    try:
                        loaded = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        bad_lines += 1
                        continue
                    if not isinstance(loaded, dict):
                        bad_lines += 1
                        continue
                    events.append(_event_projection(loaded))
        except PermissionError as exc:
            return SourceResult(status="error", error_code="permission_denied", reason=str(exc), data={"items": [], "count": 0, "file": file_id})
        except OSError as exc:
            return SourceResult(status="error", error_code="parse_error", reason=f"codex events read failed: {exc.__class__.__name__}", data={"items": [], "count": 0, "file": file_id})

        state.update(
            {
                "dev": int(stat.st_dev),
                "inode": int(stat.st_ino),
                "size": int(stat.st_size),
                "mtime": float(stat.st_mtime),
                "head_1k_hash": head["head_1k_hash"],
                "head_probe_len": head["head_probe_len"],
                "head_probe_hashes": head["head_probe_hashes"],
                "offset": int(offset),
                "line_count_est": int(state.get("line_count_est", 0)) + len(events) + bad_lines if start_offset >= int(state.get("size", 0)) else _line_count_est(path),
            }
        )
        next_token = self._issue_token(file_id, int(state.get("generation", 1)))
        data = {
            "items": events,
            "count": len(events),
            "bad_line_count": bad_lines,
            "partial": bad_lines > 0,
            "file": file_id,
            "reset": reset,
            "reset_reason": state.get("reset_reason"),
            "generation": state.get("generation", 1),
            "next_token": next_token,
            "offset": state.get("offset", 0),
        }
        self._write_index({"items": [self._public_file(item) for item in self._files.values()], "count": len(self._files), "roots": [str(path) for path in self.roots], "scan_ms": 0, "errors": []})
        if bad_lines:
            return SourceResult(status="degraded", error_code="parse_error", reason="codex events tail skipped bad NDJSON lines", partial=True, data=data)
        return SourceResult(status="ok", reason="codex events tailed", data=data)

    def _write_index(self, data: dict[str, Any]) -> None:
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        safe_files: dict[str, Any] = {}
        for file_id, item in self._files.items():
            safe_files[file_id] = {
                "basename": item.get("basename"),
                "dev": item.get("dev"),
                "inode": item.get("inode"),
                "size": item.get("size"),
                "mtime": item.get("mtime"),
                "offset": item.get("offset"),
                "head_1k_hash": item.get("head_1k_hash"),
                "head_probe_len": item.get("head_probe_len"),
                "line_count_est": item.get("line_count_est"),
                "generation": item.get("generation"),
            }
        payload = {
            "schema": "codex_events_registry_v1",
            "written_at": int(time.time()),
            "summary": {"count": data.get("count", 0), "scan_ms": data.get("scan_ms", 0), "error_count": len(data.get("errors", []))},
            "files": safe_files,
        }
        tmp = self.index_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, self.index_path)
