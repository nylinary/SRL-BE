"""AI layer: the LLM calls and the embeddings behind the rework's pipeline.

``llm.py`` is the only module that talks to Claude; ``embedder.py`` is the only one that
produces vectors. Both are reached through roles and settings rather than hard-coded
model names, so a step can be re-pointed or a provider swapped in one place.
"""

from .embedder import DIMENSIONS, Embedder, HashEmbedder, LocalEmbedder, cosine, get_embedder
from .llm import MODELS, Llm, LlmError

__all__ = [
    "DIMENSIONS", "Embedder", "HashEmbedder", "LocalEmbedder", "cosine", "get_embedder",
    "MODELS", "Llm", "LlmError",
]
