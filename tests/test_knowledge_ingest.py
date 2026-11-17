"""cua.knowledge.ingest orchestration, against fakes for storage/embeddings/
index -- never loads the real sentence-transformers model in a unit test.
The property under test that matters most: ingestion failure is recorded as
status="failed" and never raised, since both cua.replay.executor and
cua.agent.browser depend on that to keep a flaky embedding/index backend
from failing an otherwise-successful run."""

from __future__ import annotations

import pytest

from cua.knowledge import ingest, store


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    import functools

    db_path = tmp_path / "cua.db"
    for name in ("create_document", "find_by_content_hash", "get_document", "delete_document", "list_documents", "set_status"):
        fn = getattr(store, name)
        monkeypatch.setattr(store, name, functools.partial(fn, db_path=db_path))


@pytest.fixture(autouse=True)
def _fake_storage(monkeypatch):
    """A minimal in-memory S3 stand-in -- put_file/get_file backed by a dict,
    dedup logic preserved exactly as the real storage.put_file implements
    it, so these tests exercise ingest.py's orchestration, not S3 itself
    (that's test_knowledge_storage.py's job, against moto)."""
    from cua.knowledge import storage

    blobs: dict[str, bytes] = {}

    def fake_put_file(data, filename, tenant_id="default", source=None, bucket=None):
        digest = storage.content_hash(data)
        existing = store.find_by_content_hash(digest, tenant_id=tenant_id)
        if existing:
            return existing["doc_id"], False
        blobs[digest] = data
        store.create_document(doc_id=digest, filename=filename, content_hash=digest, s3_key=digest, tenant_id=tenant_id, source=source)
        return digest, True

    monkeypatch.setattr(storage, "put_file", fake_put_file)
    return blobs


@pytest.fixture(autouse=True)
def _fake_embeddings(monkeypatch):
    """Deterministic fake embedding -- one float per chunk, no model load."""
    from cua.knowledge import embeddings

    monkeypatch.setattr(embeddings, "embed", lambda texts: [[float(len(t))] for t in texts])


class _FakeIndex:
    """In-memory stand-in for OpenSearch, mirroring the project's existing
    _FakePage-style convention (tests/test_escalation.py)."""

    def __init__(self):
        self.chunks: dict[str, list[dict]] = {}
        self.fail = False

    def upsert_chunks(self, doc_id, chunks, embeddings, tenant_id="default", source_filename="", index="x"):
        if self.fail:
            raise RuntimeError("simulated OpenSearch outage")
        self.chunks[doc_id] = [{"text": c, "embedding": e} for c, e in zip(chunks, embeddings)]

    def delete_doc_chunks(self, doc_id, index="x"):
        self.chunks.pop(doc_id, None)


@pytest.fixture
def fake_index(monkeypatch):
    from cua.knowledge import index

    fake = _FakeIndex()
    monkeypatch.setattr(index, "upsert_chunks", fake.upsert_chunks)
    monkeypatch.setattr(index, "delete_doc_chunks", fake.delete_doc_chunks)
    return fake


def test_ingest_file_from_bytes_reaches_indexed(fake_index):
    doc_id = ingest.ingest_file(b"some real document content, long enough to chunk", "doc.txt")
    doc = store.get_document(doc_id)
    assert doc["status"] == "indexed"
    assert doc["chunk_count"] == 1
    assert doc_id in fake_index.chunks


def test_ingest_file_dedups_and_skips_reingestion(fake_index):
    doc_id1 = ingest.ingest_file(b"identical content here", "a.txt")
    call_count_before = len(fake_index.chunks)
    doc_id2 = ingest.ingest_file(b"identical content here", "b.txt")
    assert doc_id1 == doc_id2
    assert len(fake_index.chunks) == call_count_before  # no re-embedding/re-indexing


def test_ingest_file_empty_content_marks_status_empty(fake_index):
    doc_id = ingest.ingest_file(b"   \n\t  ", "blank.txt")
    assert store.get_document(doc_id)["status"] == "empty"
    assert doc_id not in fake_index.chunks


def test_ingest_file_unsupported_type_marks_status_failed_not_raised(fake_index):
    doc_id = ingest.ingest_file(b"whatever bytes", "archive.zip")
    doc = store.get_document(doc_id)
    assert doc["status"] == "failed"
    assert "archive.zip" in doc["error"] or "zip" in doc["error"]


def test_ingest_file_index_failure_marks_status_failed_not_raised(fake_index):
    fake_index.fail = True
    doc_id = ingest.ingest_file(b"content that will fail to index", "doc.txt")
    doc = store.get_document(doc_id)
    assert doc["status"] == "failed"
    assert "simulated OpenSearch outage" in doc["error"]


def test_ingest_file_unreadable_path_returns_none_without_raising():
    assert ingest.ingest_file("/nonexistent/path/does-not-exist.txt") is None
