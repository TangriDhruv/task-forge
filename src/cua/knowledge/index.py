"""OpenSearch k-NN index: self-hosted locally (docker-compose.yml), no auth.
Swapping to real Amazon OpenSearch Service needs SigV4-signed requests
(opensearch-py's ``AWSV4SignerAuth``) in addition to a URL change -- not
implemented, see CLAUDE.md.

``tenant_id`` is a mandatory filter on every query, even though every
caller today passes "default" -- designed in now so a future multi-tenant
case can't leak another tenant's documents into an answer, matching the
project's existing ``tenant_overrides``-style precedent of designing a seam
without building the infrastructure behind it.
"""

from __future__ import annotations

import os

from opensearchpy import OpenSearch

from cua.knowledge.embeddings import EMBED_DIM

DEFAULT_INDEX = os.environ.get("CUA_OPENSEARCH_INDEX", "cua_documents")


def _client() -> OpenSearch:
    url = os.environ.get("CUA_OPENSEARCH_URL", "http://localhost:9200")
    return OpenSearch(hosts=[url], use_ssl=url.startswith("https"), verify_certs=False)


def create_index_if_not_exists(index: str = DEFAULT_INDEX) -> None:
    client = _client()
    if client.indices.exists(index=index):
        return
    client.indices.create(
        index=index,
        body={
            "settings": {"index.knn": True},
            "mappings": {
                "properties": {
                    "doc_id": {"type": "keyword"},
                    "chunk_index": {"type": "integer"},
                    "tenant_id": {"type": "keyword"},
                    "source_filename": {"type": "keyword"},
                    "text": {"type": "text"},
                    "embedding": {
                        "type": "knn_vector",
                        "dimension": EMBED_DIM,
                        "method": {"name": "hnsw", "engine": "lucene", "space_type": "cosinesimil"},
                    },
                }
            },
        },
    )


def upsert_chunks(
    doc_id: str,
    chunks: list[str],
    embeddings: list[list[float]],
    tenant_id: str = "default",
    source_filename: str = "",
    index: str = DEFAULT_INDEX,
) -> None:
    create_index_if_not_exists(index)
    client = _client()
    for i, (chunk, vector) in enumerate(zip(chunks, embeddings)):
        client.index(
            index=index,
            id=f"{doc_id}:{i}",
            body={
                "doc_id": doc_id,
                "chunk_index": i,
                "tenant_id": tenant_id,
                "source_filename": source_filename,
                "text": chunk,
                "embedding": vector,
            },
            refresh=True,
        )


def delete_doc_chunks(doc_id: str, index: str = DEFAULT_INDEX) -> None:
    client = _client()
    if not client.indices.exists(index=index):
        return
    client.delete_by_query(
        index=index, body={"query": {"term": {"doc_id": doc_id}}}, refresh=True, conflicts="proceed"
    )


def knn_search(query_embedding: list[float], tenant_id: str = "default", top_k: int = 5, index: str = DEFAULT_INDEX) -> list[dict]:
    client = _client()
    if not client.indices.exists(index=index):
        return []
    result = client.search(
        index=index,
        body={
            "size": top_k,
            "query": {
                "bool": {
                    "must": [{"knn": {"embedding": {"vector": query_embedding, "k": top_k}}}],
                    "filter": [{"term": {"tenant_id": tenant_id}}],
                }
            },
        },
    )
    return [
        {
            "doc_id": h["_source"]["doc_id"],
            "chunk_index": h["_source"]["chunk_index"],
            "source_filename": h["_source"]["source_filename"],
            "text": h["_source"]["text"],
            "score": h["_score"],
        }
        for h in result["hits"]["hits"]
    ]
