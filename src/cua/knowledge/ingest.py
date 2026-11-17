"""Orchestrates extract -> chunk -> embed -> index, updating ``store.py``'s
``status`` at each stage.

**Never raises.** A document that fails to extract/embed/index is recorded
as ``status="failed"`` with the error message, and ``ingest_file`` still
returns a ``doc_id`` -- ingestion is a best-effort side pipeline, never a
dependency of a discovery run's or a replay's own success criteria. Both
``cua.replay.executor`` (the ``repeat_for_each`` download hook) and
``cua.agent.browser`` (the live-discovery download listener) call this
exact function, so "a flaky OpenSearch connection must never fail a replay"
is true by construction, not by each caller remembering to catch something.

Imports only ``storage``, ``extract``, ``embeddings``, ``index`` -- never
``query`` (the only module here that imports ``anthropic``) and nothing
from ``cua.agent``. That is what keeps this module safe for
``cua.replay.executor`` to import without weakening
``tests/test_replay.py``'s "replay never imports the LLM" guarantee.
"""

from __future__ import annotations

import os
from typing import Any

from cua.knowledge import embeddings, extract, index, storage, store


def ingest_file(
    path_or_bytes: str | bytes,
    filename: str | None = None,
    tenant_id: str = "default",
    source: dict[str, Any] | None = None,
) -> str | None:
    """Accepts either a filesystem path or raw bytes. Returns the doc_id, or
    None if the file couldn't even be read/stored (the one failure mode
    that happens before a doc_id exists to attach a status to)."""
    if isinstance(path_or_bytes, (bytes, bytearray)):
        data = bytes(path_or_bytes)
        filename = filename or "upload"
    else:
        filename = filename or os.path.basename(path_or_bytes)
        try:
            with open(path_or_bytes, "rb") as f:
                data = f.read()
        except OSError:
            return None

    try:
        doc_id, is_new = storage.put_file(data, filename, tenant_id=tenant_id, source=source)
    except Exception:  # noqa: BLE001 -- storage itself unreachable; nothing to attach a status to yet
        return None

    if not is_new:
        return doc_id  # identical content already indexed -- dedup, no re-embedding

    run_pipeline(doc_id, data, filename, tenant_id)
    return doc_id


def run_pipeline(doc_id: str, data: bytes, filename: str, tenant_id: str = "default") -> None:
    """The extract -> chunk -> embed -> index stages, given a doc_id that
    already has a ``documents`` row (i.e. storage.put_file already ran).
    Public because the dashboard's upload route calls storage.put_file
    itself first (to return doc_id/is_new synchronously) and then runs just
    this part on a background thread -- see cua.app.knowledge.upload."""
    try:
        store.set_status(doc_id, "extracting")
        text = extract.extract_text(data, filename)

        store.set_status(doc_id, "chunking")
        chunks = extract.chunk_text(text)
        if not chunks:
            store.set_status(doc_id, "empty")
            return

        store.set_status(doc_id, "embedding")
        vectors = embeddings.embed(chunks)

        index.upsert_chunks(doc_id, chunks, vectors, tenant_id=tenant_id, source_filename=filename)
        store.set_status(doc_id, "indexed", chunk_count=len(chunks))
    except Exception as exc:  # noqa: BLE001 -- ingestion must never propagate into a discovery/replay run
        store.set_status(doc_id, "failed", error=str(exc))
