"""SQLite metadata for uploaded/ingested documents -- same ``data/cua.db``
file as ``cua.artifact.store`` (imported from there, exactly as
``cua.escalation.credentials`` already does), its own ``documents`` table.

The actual file bytes live in S3 (``storage.py``) and the actual chunk
vectors live in OpenSearch (``index.py``); this table is the one place that
ties a ``doc_id`` to both, plus a ``status`` state machine so a partial
ingest failure is visible and retryable rather than silent:

    uploaded -> extracting -> chunking -> embedding -> indexed
                                                      -> failed (+ error)
                                                      -> empty (no text to index)

``doc_id`` is the content's sha256 hash (see ``storage.put_file``), which is
what makes re-uploading identical bytes a no-op rather than a duplicate.
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from cua.artifact.store import DEFAULT_DB_PATH

_SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    doc_id TEXT PRIMARY KEY,
    filename TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    s3_key TEXT NOT NULL,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    status TEXT NOT NULL DEFAULT 'uploaded',
    error TEXT,
    chunk_count INTEGER NOT NULL DEFAULT 0,
    source_json TEXT,
    created_at TEXT NOT NULL
);
"""


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


@contextmanager
def _connect(db_path: Path | str = DEFAULT_DB_PATH):
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(_SCHEMA)
        yield conn
        conn.commit()
    finally:
        conn.close()


def create_document(
    doc_id: str,
    filename: str,
    content_hash: str,
    s3_key: str,
    tenant_id: str = "default",
    source: dict[str, Any] | None = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> None:
    with _connect(db_path) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO documents "
            "(doc_id, filename, content_hash, s3_key, tenant_id, status, error, chunk_count, source_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'uploaded', NULL, 0, ?, ?)",
            (doc_id, filename, content_hash, s3_key, tenant_id, json.dumps(source) if source else None, _now()),
        )


def set_status(
    doc_id: str, status: str, error: str | None = None, chunk_count: int | None = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> None:
    with _connect(db_path) as conn:
        if chunk_count is None:
            conn.execute("UPDATE documents SET status = ?, error = ? WHERE doc_id = ?", (status, error, doc_id))
        else:
            conn.execute(
                "UPDATE documents SET status = ?, error = ?, chunk_count = ? WHERE doc_id = ?",
                (status, error, chunk_count, doc_id),
            )


def get_document(doc_id: str, db_path: Path | str = DEFAULT_DB_PATH) -> dict | None:
    with _connect(db_path) as conn:
        row = conn.execute("SELECT * FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
    return _row_to_dict(row) if row else None


def find_by_content_hash(
    content_hash: str, tenant_id: str = "default", db_path: Path | str = DEFAULT_DB_PATH
) -> dict | None:
    """The dedup check: an identical upload (same bytes, same tenant)
    reuses this row's doc_id instead of re-uploading/re-embedding."""
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM documents WHERE content_hash = ? AND tenant_id = ?", (content_hash, tenant_id)
        ).fetchone()
    return _row_to_dict(row) if row else None


def list_documents(tenant_id: str = "default", db_path: Path | str = DEFAULT_DB_PATH) -> list[dict]:
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM documents WHERE tenant_id = ? ORDER BY created_at DESC", (tenant_id,)
        ).fetchall()
    return [_row_to_dict(r) for r in rows]


def delete_document(doc_id: str, db_path: Path | str = DEFAULT_DB_PATH) -> None:
    with _connect(db_path) as conn:
        conn.execute("DELETE FROM documents WHERE doc_id = ?", (doc_id,))


def _row_to_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["source"] = json.loads(d.pop("source_json")) if d.get("source_json") else None
    return d
