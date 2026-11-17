"""cua.knowledge.query -- RAG context-building and citation formatting,
against a fake retrieval result and a fake Anthropic client, mirroring
tests/test_llm.py's _FakeMessages convention."""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from cua.knowledge import query


@pytest.fixture(autouse=True)
def _isolated_usage_ledger(tmp_path, monkeypatch):
    import cua.agent.usage as usage_module

    monkeypatch.setattr(usage_module, "DEFAULT_USAGE_LOG", tmp_path / "usage.jsonl")


@dataclass
class _FakeBlock:
    type: str
    text: str | None = None


class _FakeMessages:
    def __init__(self, content_blocks):
        self._content_blocks = content_blocks
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        fake_usage = SimpleNamespace(
            input_tokens=20, output_tokens=10, cache_creation_input_tokens=0,
            cache_read_input_tokens=0, server_tool_use=None,
        )
        return SimpleNamespace(content=self._content_blocks, model="fake-model", usage=fake_usage)


def _patch_client(monkeypatch, content_blocks):
    fake_messages = _FakeMessages(content_blocks)
    monkeypatch.setattr(query, "make_anthropic_client", lambda: SimpleNamespace(messages=fake_messages))
    return fake_messages


def _patch_retrieval(monkeypatch, chunks):
    monkeypatch.setattr(query.embeddings, "embed", lambda texts: [[0.1, 0.2]])
    monkeypatch.setattr(query.index, "knn_search", lambda *a, **k: chunks)


def test_no_documents_indexed_returns_graceful_answer_without_calling_claude(monkeypatch):
    fake_messages = _patch_client(monkeypatch, [])
    _patch_retrieval(monkeypatch, [])

    result = query.answer_question("what does the report say?")

    assert "No documents" in result.answer
    assert result.citations == []
    assert fake_messages.calls == []  # never called Claude with no retrieval results


def test_answer_includes_citations_from_retrieved_chunks(monkeypatch):
    chunks = [
        {"doc_id": "d1", "chunk_index": 0, "source_filename": "soc2.pdf", "text": "Access control is reviewed quarterly.", "score": 0.9},
    ]
    _patch_retrieval(monkeypatch, chunks)
    _patch_client(monkeypatch, [_FakeBlock(type="text", text="Access control is reviewed quarterly [soc2.pdf].")])

    result = query.answer_question("how often is access control reviewed?")

    assert "quarterly" in result.answer
    assert len(result.citations) == 1
    assert result.citations[0].source_filename == "soc2.pdf"
    assert result.citations[0].chunk_index == 0


def test_context_sent_to_claude_includes_source_labels(monkeypatch):
    chunks = [
        {"doc_id": "d1", "chunk_index": 2, "source_filename": "pentest.pdf", "text": "No critical findings.", "score": 0.8},
    ]
    _patch_retrieval(monkeypatch, chunks)
    fake_messages = _patch_client(monkeypatch, [_FakeBlock(type="text", text="No critical findings were reported.")])

    query.answer_question("were there critical findings?")

    sent_content = fake_messages.calls[0]["messages"][0]["content"]
    assert "pentest.pdf" in sent_content
    assert "chunk 2" in sent_content
    assert "No critical findings." in sent_content


def test_answer_question_logs_usage(monkeypatch, tmp_path):
    import cua.agent.usage as usage_module

    chunks = [{"doc_id": "d1", "chunk_index": 0, "source_filename": "a.pdf", "text": "text", "score": 0.5}]
    _patch_retrieval(monkeypatch, chunks)
    _patch_client(monkeypatch, [_FakeBlock(type="text", text="an answer")])

    query.answer_question("a question")

    summary = usage_module.summarize()
    assert summary["by_call_site"]["rag_query"]["calls"] == 1
