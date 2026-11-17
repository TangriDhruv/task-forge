"""Local embeddings via sentence-transformers -- no external API key, no
network call, at the cost of a heavy dependency (torch) and a one-time
model download on first use. Chosen over Voyage AI/another hosted
embeddings API specifically so this subsystem needs nothing beyond what's
already local (CLAUDE.md).

EMBED_DIM is exported so index.py's k-NN mapping is built from the same
constant this module actually produces -- a model swap that changes
dimension is caught here explicitly rather than surfacing as an opaque
OpenSearch mapping error later.
"""

from __future__ import annotations

import os

MODEL_NAME = os.environ.get("KNOWLEDGE_EMBEDDING_MODEL", "sentence-transformers/all-MiniLM-L6-v2")
EMBED_DIM = 384  # dimension of all-MiniLM-L6-v2; update alongside MODEL_NAME if it ever changes

_model = None


def _get_model():
    global _model
    if _model is None:
        from sentence_transformers import SentenceTransformer

        _model = SentenceTransformer(MODEL_NAME)
    return _model


def embed(texts: list[str]) -> list[list[float]]:
    if not texts:
        return []
    vectors = _get_model().encode(texts, normalize_embeddings=True)
    return [v.tolist() for v in vectors]
