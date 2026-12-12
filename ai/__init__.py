"""AI layer: the LLM calls and the embeddings behind the rework's pipeline.

``llm.py`` holds the contract — roles, tiers, the provider protocol and the factory —
and one adapter per transport sits beside it (``anthropic_provider``, ``openai_provider``,
``handoff_provider``). ``embedder.py`` is the only module that produces vectors. Pipeline
code names a role and a schema; nothing in it knows which vendor is answering.
"""

from .embedder import DIMENSIONS, Embedder, HashEmbedder, LocalEmbedder, cosine, get_embedder
from .llm import (
    CHEAP,
    MEDIUM,
    ROLE_TIERS,
    STRONG,
    AnswerPending,
    LlmError,
    LlmProvider,
    check_role,
    estimate_tokens,
    get_llm,
    roles_in_tier,
)

__all__ = [
    "DIMENSIONS", "Embedder", "HashEmbedder", "LocalEmbedder", "cosine", "get_embedder",
    "ROLE_TIERS", "STRONG", "MEDIUM", "CHEAP",
    "AnswerPending", "LlmError", "LlmProvider",
    "check_role", "estimate_tokens", "get_llm", "roles_in_tier",
]
