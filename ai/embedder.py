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

# multilingual: the cards are Russian and English, and a Russian query must find an
# English topic (docs/REWORK.md § 7, step 3).
LOCAL_MODEL = "intfloat/multilingual-e5-small"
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
            got = self._model.get_sentence_embedding_dimension()
            if got != self.dimensions:
                raise RuntimeError(
                    f"{self.model_name} returns {got}-dimensional vectors, but the schema "
                    f"stores vector({self.dimensions}). Changing the model needs a migration."
                )
        return self._model

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        # e5 models are trained with these prefixes; without them similarity is noticeably
        # worse. Everything here is a stored passage/fact, hence "passage:".
        prepared = [f"passage: {t}" for t in texts]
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
