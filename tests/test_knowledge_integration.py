"""Real LocalStack + real self-hosted OpenSearch + the real local embedding
model + a real Claude call -- the live verification the unit tests (fakes
throughout) can't give. Skipped by default; matches
tests/fixtures/doc_list_app.py's "real service, explicitly opted into"
precedent rather than running against infrastructure that might not exist
in a given environment (CI, a fresh clone with no `docker compose up -d`
yet run).

Usage:
    docker compose up -d
    python scripts/knowledge_bootstrap.py
    RUN_LOCALSTACK_TESTS=1 .venv/bin/python -m pytest tests/test_knowledge_integration.py
"""

from __future__ import annotations

import os
import uuid

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_LOCALSTACK_TESTS") != "1",
    reason="set RUN_LOCALSTACK_TESTS=1 (and run `docker compose up -d` first) to run this",
)


@pytest.fixture(scope="module")
def tenant_id():
    # A unique tenant per test run keeps this independent of whatever else
    # has been ingested into the shared local OpenSearch/S3 during manual
    # testing, without needing to tear down real infrastructure.
    return f"test-{uuid.uuid4().hex[:8]}"


def test_full_pipeline_upload_to_rag_answer(tenant_id):
    from cua.knowledge import ingest, index, storage

    index.create_index_if_not_exists()
    storage._ensure_bucket()

    content = (
        b"ACME SOC 2 Type II Report\n\n"
        b"Access control is reviewed on a quarterly basis by the security team.\n"
        b"No critical findings were identified during this assessment period.\n"
    )
    doc_id = ingest.ingest_file(content, "soc2-report.txt", tenant_id=tenant_id)
    assert doc_id is not None

    from cua.knowledge import store

    doc = store.get_document(doc_id)
    assert doc["status"] == "indexed"
    assert doc["chunk_count"] >= 1

    from cua.knowledge.query import answer_question

    result = answer_question("How often is access control reviewed?", tenant_id=tenant_id)
    assert "quarterly" in result.answer.lower()
    assert any(c.source_filename == "soc2-report.txt" for c in result.citations)

    # An unrelated question must not get a confidently hallucinated answer.
    unrelated = answer_question("What is the capital of France?", tenant_id=tenant_id)
    assert "not" in unrelated.answer.lower() or "don't" in unrelated.answer.lower() or "no" in unrelated.answer.lower()

    storage.delete_file(doc_id)
    assert store.get_document(doc_id) is None
    post_delete = answer_question("How often is access control reviewed?", tenant_id=tenant_id)
    assert not any(c.source_filename == "soc2-report.txt" for c in post_delete.citations)
