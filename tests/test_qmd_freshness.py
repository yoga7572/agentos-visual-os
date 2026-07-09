from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from server.adapters import qmd_freshness
from server.adapters.qmd_freshness import QmdFreshnessAdapter


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def _create_qmd_db(path: Path, wiki: Path, modified_at: str | None = None) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            """
            CREATE TABLE store_collections (
              name TEXT PRIMARY KEY,
              path TEXT NOT NULL,
              pattern TEXT NOT NULL DEFAULT '**/*.md'
            )
            """
        )
        conn.execute("CREATE TABLE store_config (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute(
            """
            CREATE TABLE documents (
              id INTEGER PRIMARY KEY,
              collection TEXT NOT NULL,
              path TEXT NOT NULL,
              title TEXT NOT NULL,
              hash TEXT NOT NULL,
              created_at TEXT NOT NULL,
              modified_at TEXT NOT NULL,
              active INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        conn.execute("INSERT INTO store_collections (name, path) VALUES ('llmwiki', ?)", (str(wiki),))
        if modified_at is not None:
            conn.execute(
                """
                INSERT INTO documents (collection, path, title, hash, created_at, modified_at, active)
                VALUES ('llmwiki', 'a.md', 'A', 'h', ?, ?, 1)
                """,
                (modified_at, modified_at),
            )
        conn.commit()
    finally:
        conn.close()


def test_qmd_freshness_uses_ro_uri_and_calculates_delta(tmp_path, monkeypatch):
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    latest = wiki / "latest.md"
    latest.write_text("new", encoding="utf-8")
    wiki_epoch = 1_800_000_000
    os.utime(latest, (wiki_epoch, wiki_epoch))
    db = tmp_path / "index.sqlite"
    index_epoch = wiki_epoch + 15
    _create_qmd_db(db, wiki, _iso(index_epoch))

    calls = []
    real_connect = sqlite3.connect

    def spy_connect(*args, **kwargs):
        calls.append((args, kwargs))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(qmd_freshness.sqlite3, "connect", spy_connect)
    result = QmdFreshnessAdapter(db_path=db, wiki_dir=wiki).collect()

    assert result.status == "ok"
    assert result.data["delta_seconds"] == 15
    assert result.data["stale"] is False
    assert result.data["doc_count"] == 1
    assert result.data["wiki_latest_file"] == "latest.md"
    assert result.data["source"] == "documents.modified_at"
    assert calls and calls[0][0][0].startswith("file:")
    assert calls[0][0][0].endswith("?mode=ro")
    assert calls[0][1]["uri"] is True


def test_qmd_freshness_missing_db_fails_closed(tmp_path):
    wiki = tmp_path / "wiki"
    wiki.mkdir()

    result = QmdFreshnessAdapter(db_path=tmp_path / "missing.sqlite", wiki_dir=wiki).collect()

    assert (result.status, result.error_code) == ("error", "sqlite_unreadable")
    assert "missing database" in result.data["error"]


def test_qmd_freshness_bad_db_fails_closed(tmp_path):
    db = tmp_path / "index.sqlite"
    db.write_text("not sqlite", encoding="utf-8")
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "a.md").write_text("x", encoding="utf-8")

    result = QmdFreshnessAdapter(db_path=db, wiki_dir=wiki).collect()

    assert (result.status, result.error_code) == ("error", "sqlite_unreadable")


def test_qmd_freshness_ro_connection_error_does_not_fallback(tmp_path, monkeypatch):
    db = tmp_path / "index.sqlite"
    db.write_text("", encoding="utf-8")
    wiki = tmp_path / "wiki"
    wiki.mkdir()

    def fail_connect(*_args, **_kwargs):
        raise sqlite3.OperationalError("readonly open failed")

    monkeypatch.setattr(qmd_freshness.sqlite3, "connect", fail_connect)
    result = QmdFreshnessAdapter(db_path=db, wiki_dir=wiki).collect()

    assert (result.status, result.error_code) == ("error", "sqlite_unreadable")
    assert "readonly open failed" in result.data["error"]


def test_qmd_freshness_falls_back_to_db_mtime_with_reason(tmp_path):
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    doc = wiki / "a.md"
    doc.write_text("x", encoding="utf-8")
    wiki_epoch = 1_800_000_020
    os.utime(doc, (wiki_epoch, wiki_epoch))
    db = tmp_path / "index.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE store_collections (name TEXT PRIMARY KEY, path TEXT NOT NULL)")
    conn.execute("CREATE TABLE store_config (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO store_collections (name, path) VALUES ('llmwiki', ?)", (str(wiki),))
    conn.commit()
    conn.close()
    db_epoch = 1_800_000_000
    os.utime(db, (db_epoch, db_epoch))

    result = QmdFreshnessAdapter(db_path=db, wiki_dir=wiki).collect()

    assert result.status == "ok"
    assert result.data["source"] == "db_file_mtime"
    assert result.data["delta_seconds"] == -20
    assert result.data["stale"] is True
    assert "用文件 mtime 近似" in result.reason
