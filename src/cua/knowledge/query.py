"""RAG answer generation -- the only module in cua.knowledge that calls
Claude. Embeds the question, retrieves top-k chunks from OpenSearch (never
across tenants -- see index.knn_search), and asks Claude to answer **only**
from that context, citing sources, saying "not in the documents" rather
than guessing. That instruction is the concrete defense against a RAG
system's most common failure mode: a confident, unsupported answer.

Reuses cua.agent.llm.make_anthropic_client() (same client construction,
same ANTHROPIC_WORKSPACE_ID handling) and logs through the existing
cua.agent.usage ledger under call_site="rag_query", so this shows up
alongside discovery/routing cost in data/usage.jsonl.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from cua.agent import usage
from cua.agent.llm import DEFAULT_MODEL, make_anthropic_client
from cua.knowledge import embeddings, index

SYSTEM_PROMPT = """You answer questions using ONLY the provided document excerpts. \
Each excerpt is labeled with its source filename and chunk number. \
Cite the source filename for every claim you make. \
If the excerpts do not contain the answer, say so plainly -- do not guess or use outside knowledge."""


@dataclass
class Citation:
    source_filename: str
    chunk_index: int
    snippet: str


@dataclass
class AnswerResult:
    answer: str
    citations: list[Citation] = field(default_factory=list)


def _build_context(chunks: list[dict]) -> str:
    return "\n\n".join(
        f"[source: {c['source_filename']}, chunk {c['chunk_index']}]\n{c['text']}" for c in chunks
    )


def answer_question(
    question: str, tenant_id: str = "default", top_k: int = 5, model: str | None = None
) -> AnswerResult:
    [query_vector] = embeddings.embed([question])
    chunks = index.knn_search(query_vector, tenant_id=tenant_id, top_k=top_k)

    if not chunks:
        return AnswerResult(answer="No documents have been ingested yet, so I have nothing to answer from.")

    context = _build_context(chunks)
    client = make_anthropic_client()
    response = client.messages.create(
        model=model or DEFAULT_MODEL,
        max_tokens=1024,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": f"Document excerpts:\n\n{context}\n\nQuestion: {question}"}],
    )
    usage.record_usage(response, call_site="rag_query")
    answer_text = next((b.text for b in response.content if b.type == "text"), "")

    citations = [
        Citation(source_filename=c["source_filename"], chunk_index=c["chunk_index"], snippet=c["text"][:200])
        for c in chunks
    ]
    return AnswerResult(answer=answer_text, citations=citations)
