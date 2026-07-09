from __future__ import annotations

import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from server.contracts import SourceResult

DEFAULT_QMD_DB = Path.home() / ".cache" / "qmd" / "index.sqlite"
DEFAULT_WIKI_DIR = Path.home() / "LLMwiki" / "wiki"
DEFAULT_COLLECTION = "llmwiki"
LAST_UPDATED_KEYS = {
    "lastupdated",
    "last_updated",
    "lastupdatedat",
    "last_updated_at",
    "updated_at",
    "last_indexed_at",
    "lastindexedat",
}
LAST_UPDATED_COLUMNS = (
    "lastUpdated",
    "last_updated",
    "last_updated_at",
    "updated_at",
    "modified_at",
)


def _iso_from_epoch(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def _epoch_from_any(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.isdigit():
        return float(text)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')").fetchall()
    return {str(row[0]) for row in rows}


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _config_last_updated(conn: sqlite3.Connection, tables: set[str]) -> tuple[float, str] | None:
    if "store_config" not in tables:
        return None
    rows = conn.execute("SELECT key, value FROM store_config").fetchall()
    for key, value in rows:
        normalized = str(key).replace("-", "_").lower()
        if normalized in LAST_UPDATED_KEYS or ("last" in normalized and "updated" in normalized):
            epoch = _epoch_from_any(value)
            if epoch is not None:
                return epoch, f"store_config.{key}"
    return None


def _collection_last_updated(conn: sqlite3.Connection, tables: set[str], collection: str) -> tuple[float, str] | None:
    if "store_collections" not in tables:
        return None
    cols = _columns(conn, "store_collections")
    for column in LAST_UPDATED_COLUMNS:
        if column not in cols:
            continue
        row = conn.execute(f"SELECT {column} FROM store_collections WHERE name = ?", (collection,)).fetchone()
        if row:
            epoch = _epoch_from_any(row[0])
            if epoch is not None:
                return epoch, f"store_collections.{column}"
    return None


def _documents_last_updated(conn: sqlite3.Connection, tables: set[str], collection: str) -> tuple[float | None, int]:
    if "documents" not in tables:
        return None, 0
    cols = _columns(conn, "documents")
    if not {"collection", "modified_at"}.issubset(cols):
        return None, 0
    active_clause = " AND active = 1" if "active" in cols else ""
    row = conn.execute(
        f"SELECT COUNT(*), MAX(modified_at) FROM documents WHERE collection = ?{active_clause}",
        (collection,),
    ).fetchone()
    if not row:
        return None, 0
    epoch = _epoch_from_any(row[1])
    return epoch, int(row[0] or 0)


def _collection_path(conn: sqlite3.Connection, tables: set[str], collection: str) -> Path | None:
    if "store_collections" not in tables:
        return None
    cols = _columns(conn, "store_collections")
    if not {"name", "path"}.issubset(cols):
        return None
    row = conn.execute("SELECT path FROM store_collections WHERE name = ?", (collection,)).fetchone()
    if not row or not isinstance(row[0], str) or not row[0]:
        return None
    return Path(row[0]).expanduser()


def _latest_markdown(root: Path) -> tuple[float | None, str | None, int]:
    latest_epoch: float | None = None
    latest_file: str | None = None
    count = 0
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [name for name in dirnames if name not in {".git", ".obsidian"}]
            for filename in filenames:
                if not filename.endswith(".md"):
                    continue
                count += 1
                path = Path(dirpath) / filename
                stat = path.stat()
                if latest_epoch is None or stat.st_mtime > latest_epoch:
                    latest_epoch = stat.st_mtime
                    latest_file = path.name
    except PermissionError:
        raise
    except OSError as exc:
        raise PermissionError(exc) from exc
    return latest_epoch, latest_file, count


class QmdFreshnessAdapter:
    id = "qmd-freshness"
    interval = 600

    def __init__(
        self,
        db_path: str | Path = DEFAULT_QMD_DB,
        wiki_dir: str | Path = DEFAULT_WIKI_DIR,
        collection: str = DEFAULT_COLLECTION,
    ) -> None:
        self.db_path = Path(db_path).expanduser()
        self.wiki_dir = Path(wiki_dir).expanduser()
        self.collection = collection

    def collect(self) -> SourceResult:
        if not self.db_path.is_file():
            return self._sqlite_error(f"qmd sqlite unreadable: {self.db_path}", "missing database")

        try:
            index_epoch, doc_count, source, db_wiki_dir = self._read_index()
        except (sqlite3.DatabaseError, OSError) as exc:
            return self._sqlite_error(f"qmd sqlite unreadable: {exc.__class__.__name__}", str(exc))

        wiki_dir = db_wiki_dir or self.wiki_dir
        try:
            wiki_epoch, wiki_file, wiki_count = _latest_markdown(wiki_dir)
        except PermissionError as exc:
            return SourceResult(
                status="error",
                error_code="permission_denied",
                reason=f"qmd wiki directory unreadable: {exc}",
                data=self._empty_data(str(exc)),
            )

        if wiki_epoch is None:
            return SourceResult.empty(
                "qmd wiki directory has no markdown files",
                data={
                    "index_last_updated": _iso_from_epoch(index_epoch),
                    "wiki_latest_mtime": None,
                    "wiki_latest_file": None,
                    "delta_seconds": None,
                    "stale": False,
                    "doc_count": doc_count,
                    "wiki_doc_count": wiki_count,
                    "source": source,
                },
            )

        delta_seconds = int(index_epoch - wiki_epoch)
        reason = "qmd index is fresh" if delta_seconds >= 0 else "qmd index is stale"
        if source == "db_file_mtime":
            reason += "; 用文件 mtime 近似"
        return SourceResult(
            status="ok",
            reason=reason,
            data={
                "index_last_updated": _iso_from_epoch(index_epoch),
                "wiki_latest_mtime": _iso_from_epoch(wiki_epoch),
                "wiki_latest_file": wiki_file,
                "delta_seconds": delta_seconds,
                "stale": delta_seconds < 0,
                "doc_count": doc_count,
                "wiki_doc_count": wiki_count,
                "source": source,
            },
        )

    def _read_index(self) -> tuple[float, int, str, Path | None]:
        uri = f"file:{self.db_path}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        try:
            tables = _table_names(conn)
            db_wiki_dir = _collection_path(conn, tables, self.collection)
            doc_epoch, doc_count = _documents_last_updated(conn, tables, self.collection)
            configured_epoch = _config_last_updated(conn, tables) or _collection_last_updated(conn, tables, self.collection)
            if configured_epoch is not None:
                return configured_epoch[0], doc_count, configured_epoch[1], db_wiki_dir
            if doc_epoch is not None:
                return doc_epoch, doc_count, "documents.modified_at", db_wiki_dir
            return self.db_path.stat().st_mtime, doc_count, "db_file_mtime", db_wiki_dir
        finally:
            conn.close()

    def _empty_data(self, error: str | None = None) -> dict[str, Any]:
        data: dict[str, Any] = {
            "index_last_updated": None,
            "wiki_latest_mtime": None,
            "wiki_latest_file": None,
            "delta_seconds": None,
            "stale": True,
            "doc_count": 0,
        }
        if error:
            data["error"] = error[:500]
        return data

    def _sqlite_error(self, reason: str, error: str) -> SourceResult:
        return SourceResult(
            status="error",
            error_code="sqlite_unreadable",
            reason=reason,
            data=self._empty_data(error),
        )
