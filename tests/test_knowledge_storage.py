"""cua.knowledge.storage against a moto-mocked S3 -- no real AWS, no
LocalStack needed for these. Verifies the properties the plan called out as
load-bearing: content-hash dedup, and delete consistency across S3 + the
SQLite metadata row (OpenSearch's side of delete is covered separately in
test_knowledge_ingest.py's fake-index tests, since moto has no OpenSearch
equivalent)."""

from __future__ import annotations

import pytest
from moto import mock_aws

from cua.knowledge import storage, store


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    # store.py's functions take db_path as a keyword with a default bound at
    # function-definition time (same as cua.artifact.store), so monkeypatching
    # the module-level DEFAULT_DB_PATH constant wouldn't affect already-bound
    # defaults. Rebinding each function to a partial with db_path fixed
    # sidesteps that -- storage.py's `store.create_document(...)` etc. calls
    # resolve the module attribute at call time, so this isolates every test
    # here from the real data/cua.db.
    import functools

    db_path = tmp_path / "cua.db"
    for name in ("create_document", "find_by_content_hash", "get_document", "delete_document", "list_documents"):
        fn = getattr(store, name)
        monkeypatch.setattr(store, name, functools.partial(fn, db_path=db_path))


@pytest.fixture(autouse=True)
def _aws_env(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    # Empty, not unset: drops storage._client()'s LocalStack default so moto
    # can intercept calls against the real (mocked) AWS endpoint it expects.
    monkeypatch.setenv("CUA_AWS_ENDPOINT_URL", "")


@mock_aws
def test_put_file_uploads_and_creates_metadata():
    doc_id, is_new = storage.put_file(b"hello world", "notes.txt")
    assert is_new is True
    assert doc_id == storage.content_hash(b"hello world")
    doc = store.get_document(doc_id)
    assert doc["filename"] == "notes.txt"
    assert doc["status"] == "uploaded"


@mock_aws
def test_put_file_dedups_identical_content():
    doc_id1, is_new1 = storage.put_file(b"same bytes", "a.txt")
    doc_id2, is_new2 = storage.put_file(b"same bytes", "b.txt")  # different filename, same content
    assert doc_id1 == doc_id2
    assert is_new1 is True
    assert is_new2 is False


@mock_aws
def test_put_file_different_content_gets_different_doc_ids():
    doc_id1, _ = storage.put_file(b"content one", "a.txt")
    doc_id2, _ = storage.put_file(b"content two", "b.txt")
    assert doc_id1 != doc_id2


@mock_aws
def test_get_file_roundtrips_bytes():
    doc_id, _ = storage.put_file(b"round trip me", "roundtrip.txt")
    assert storage.get_file(doc_id) == b"round trip me"


@mock_aws
def test_delete_file_removes_s3_object_and_metadata_row(monkeypatch):
    # delete_file also calls index.delete_doc_chunks -- stub it out so this
    # test doesn't need a real/fake OpenSearch to verify the S3+SQLite half.
    from cua.knowledge import index

    monkeypatch.setattr(index, "delete_doc_chunks", lambda doc_id, index="cua_documents": None)

    doc_id, _ = storage.put_file(b"to be deleted", "gone.txt")
    storage.delete_file(doc_id)

    assert store.get_document(doc_id) is None
    with pytest.raises(FileNotFoundError):
        storage.get_file(doc_id)
