"""File upload -> S3 -> chunk/embed -> OpenSearch -> RAG answers.

Beyond-the-take-home addition (CLAUDE.md): a person uploads a file (or the
agent downloads one, e.g. via ``repeat_for_each``) and it becomes queryable
through retrieval-augmented generation instead of re-running discovery.
Runs against local AWS-compatible services (LocalStack for S3, a self-hosted
OpenSearch container) by default -- no AWS account needed; see
docker-compose.yml and .env.example.

Module map:
  store.py       -- SQLite document metadata (same data/cua.db as the rest
                     of the project), plain functions, same db_path
                     convention as cua.artifact.store / cua.escalation.credentials.
  storage.py     -- S3 put/get/delete/list, content-hash dedup.
  extract.py     -- per-file-type text extraction + chunking (pure functions).
  embeddings.py  -- local sentence-transformers embeddings (no external API).
  index.py       -- OpenSearch k-NN index: create/upsert/delete/search.
  ingest.py      -- orchestrates extract -> chunk -> embed -> index;
                     never imports query.py or anything from cua.agent/anthropic,
                     so it's safe for cua.replay.executor to import (see
                     tests/test_replay.py's import-graph check).
  query.py       -- the only module here that calls Claude: RAG answer
                     generation with required citations.
"""
