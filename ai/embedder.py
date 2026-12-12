"""Embeddings — the cheap half of deduplication.

Two questions get asked thousands of times: "is this fact already in the graph?" and "is
this topic already here?". Asking an LLM each time is the most expensive way to answer
them, so the main path is a vector lookup (pgvector, HNSW) and the LLM judges only the
grey zone between the "clearly the same" and "clearly different" thresholds.

Anthropic has no embeddings endpoint, so the provider is separate and swappable:

- ``local`` — a small multilingual sentence-transformer on CPU. Free, offline, and the
  default; costs roughly 300 MB of RAM in the service, which is the open question (В3 in
  docs/REWORK.md) to settle by measurement in stage 2.
- ``hash`` — deterministic nonsense vectors for tests. No semantics whatsoever; it exists
  so code paths that need *an* embedder can be tested without loading a model.

Pick with ``EMBEDDINGS_PROVIDER``. The dimension is part of the database schema (the
``vector(N)`` columns), so changing the model means a migration and a re-embed.
"""

from __future__ import annotations

import hashlib
import math
import struct
from typing import Protocol, Sequence

# Multilingual, because the cards are Russian and English and a Russian statement must
# match an English one (docs/REWORK.md § 7, step 3) — and **paraphrase-trained**, which
# is the part that was measured rather than assumed.
#
# The first choice here was ``intfloat/multilingual-e5-small``, a retrieval model. On the
# owner's own 35 facts it turned out to give no usable signal at all: duplicates averaged
# 0.947 and *deliberately distinct* facts averaged 0.948, so 28 of 35 facts would have
# been silently merged into a neighbour. Retrieval models are trained to pull every
# passage about a subject towards a query; telling two statements about the same subject
# apart is a different job, and e5 does not do it. This model, trained on paraphrase
# pairs, separates the same material: duplicates ~0.86, distinct ~0.74.
#
# Same 384 dimensions, so switching costs no migration — but every stored vector must be
# recomputed (``python -m pipeline reembed``), since vectors from two models are not
# comparable. Full numbers in docs/REWORK.md § 11a.
LOCAL_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
DIMENSIONS = 384


class Embedder(Protocol):
    """Anything that turns texts into vectors of :data:`DIMENSIONS` floats."""

    dimensions: int

    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    """Cosine similarity, for comparisons outside the database."""
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    return dot / (na * nb) if na and nb else 0.0


class LocalEmbedder:
    """A sentence-transformer running in this process, on CPU.

    The model is loaded on first use (a few seconds, then cached on disk), so importing
    this module stays cheap. Needs the ``embeddings`` extra: ``uv sync --extra embeddings``.
    """

    dimensions = DIMENSIONS

    def __init__(self, model_name: str = LOCAL_MODEL) -> None:
        self.model_name = model_name
        self._model = None
        # e5 models are trained with "query:"/"passage:" prefixes and score noticeably
        # worse without them; every other family here is trained on bare text and does
        # worse *with* them. Everything we embed is a stored statement, so "passage:".
        self._prefix = "passage: " if "e5" in model_name.lower() else ""

    def _ensure_model(self):
        if self._model is None:
            try:
                from sentence_transformers import SentenceTransformer
            except ImportError as error:
                raise RuntimeError(
                    "sentence-transformers is not installed — run "
                    "`uv sync --extra embeddings`, or set EMBEDDINGS_PROVIDER=hash."
                ) from error
            self._model = SentenceTransformer(self.model_name)
            # Renamed in sentence-transformers 5; keep working on both.
            dimension_of = getattr(self._model, "get_embedding_dimension", None) or \
                self._model.get_sentence_embedding_dimension
            got = dimension_of()
            if got != self.dimensions:
                raise RuntimeError(
                    f"{self.model_name} returns {got}-dimensional vectors, but the schema "
                    f"stores vector({self.dimensions}). Changing the model needs a migration."
                )
        return self._model

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        prepared = [f"{self._prefix}{t}" for t in texts]
        vectors = self._ensure_model().encode(prepared, normalize_embeddings=True)
        return [list(map(float, v)) for v in vectors]


class HashEmbedder:
    """Deterministic pseudo-vectors from a digest. **For tests only** — no semantics."""

    dimensions = DIMENSIONS

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for text in texts:
            digest = hashlib.blake2b(text.encode("utf-8"), digest_size=8).digest()
            seed = struct.unpack("<Q", digest)[0] or 1
            values = []
            for _ in range(self.dimensions):
                seed = (seed * 6364136223846793005 + 1442695040888963407) % (1 << 64)
                values.append(((seed >> 11) / float(1 << 53)) * 2 - 1)
            norm = math.sqrt(sum(v * v for v in values)) or 1.0
            out.append([v / norm for v in values])
        return out


def get_embedder(provider: str, model_name: str = LOCAL_MODEL) -> Embedder:
    if provider == "local":
        return LocalEmbedder(model_name)
    if provider == "hash":
        return HashEmbedder()
    raise ValueError(f"Unknown EMBEDDINGS_PROVIDER {provider!r}; use 'local' or 'hash'.")
