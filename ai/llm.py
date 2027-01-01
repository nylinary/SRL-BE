"""The contract every LLM provider implements, and the factory that picks one.

Pipeline code never names a model or a vendor. It names a **role** ("facts", "critic")
and hands over a **Pydantic schema**, and gets back a validated instance. Everything
vendor-specific lives in an adapter beside this file:

- ``anthropic_provider.py`` — the Claude Messages API (structured outputs, prompt caching)
- ``openai_provider.py`` — any OpenAI-compatible endpoint: OpenRouter, Groq, Together,
  a local Ollama or LM Studio. One adapter covers all of them
- ``handoff_provider.py`` — no API at all: the request is written to a file and answered
  by whoever is driving the pipeline (a Claude Code session, or the owner by hand)

Two indirections make that possible:

- **Roles map to a tier, not to a model** (:data:`ROLE_TIERS`). A role says how hard its
  job is — ``strong`` for the steps that decide the shape of everything after them,
  ``cheap`` for yes/no on a short string and for the cards, which the ``medium`` critic
  checks one by one. Each provider then maps
  the three tiers onto its own catalogue, so swapping vendors is a setting and not a
  rewrite of eight call sites.
- **Schemas, not prose.** A malformed answer fails at the boundary with the schema's own
  error, instead of halfway down the pipeline as a missing dictionary key.

Why a provider that is answered by hand: the pipeline's quality has to be judged before
any money is spent on it, and the owner's API quota is finite. A run under the handoff
provider exercises the same steps, the same prompts and the same schemas as a run against
Claude — only the transport differs.
"""

from __future__ import annotations

from typing import Protocol, Sequence, TypeVar, runtime_checkable

from pydantic import BaseModel

# How hard each pipeline role's job is. Roles are the pipeline's vocabulary
# (docs/REWORK.md § 7); providers map these three tiers onto their own models.
STRONG, MEDIUM, CHEAP = "strong", "medium", "cheap"

ROLE_TIERS: dict[str, str] = {
    "plan": STRONG,       # document → tree of topics: the shape of everything after
    "outline": STRONG,    # document → its contents, for learning on request (Р90)
    "split": STRONG,      # topic text → passages, one thought each
    "facts": CHEAP,       # passage → atomic statements, core/detail (Р100)
    "cards": CHEAP,       # fact → 1–2 atomic cards; the critic mends them (Р100)
    "synthesis": STRONG,  # topic → synthesis card + its checklist points
    "lists": STRONG,      # uncarded detail facts → one enumeration card per list (Р27)
    "critic": MEDIUM,     # is this card faithful, unambiguous, hint-free?
    "dedupe": MEDIUM,     # do two cards of one material test the same thing? (Р23)
    "bridge": STRONG,     # two strongly related topics → 1–2 cards connecting them
    "link": CHEAP,        # how related are these topic pairs? one signal of three
    "judge": CHEAP,       # same topic / same fact? only the grey zone reaches it
    "moderation": CHEAP,  # classify an upload before anything is generated
}

DEFAULT_SYSTEM = (
    "You structure material that is given to you into spaced-repetition study content. "
    "You never invent facts: everything you output must be supported by the supplied text. "
    "When the text does not say something, say so instead of filling the gap."
)

T = TypeVar("T", bound=BaseModel)


class LlmError(RuntimeError):
    """A call failed, or came back in a shape the caller's schema rejects."""


class AnswerPending(LlmError):  # noqa: N818 - it is an error for the caller, not a bug
    """The handoff provider wrote the request out; nobody has answered it yet.

    Carries the path of the request file so a pipeline step can collect every unanswered
    request in one pass and report them together, instead of stopping at the first.
    """

    def __init__(self, request_path, role: str) -> None:
        super().__init__(f"{role}: waiting for an answer to {request_path}")
        self.request_path = request_path
        self.role = role


@runtime_checkable
class LlmProvider(Protocol):
    """What the pipeline may rely on, whatever is behind it."""

    name: str

    @property
    def configured(self) -> bool:
        """Whether this provider can actually run (key present, directory writable…)."""

    def model_for(self, role: str) -> str:
        """The model (or label) this provider uses for a role — for logs and reports."""

    def ask(
        self,
        role: str,
        schema: type[T],
        instruction: str,
        *,
        source: str | None = None,
        system: str | None = None,
        effort: str | None = None,
        max_tokens: int = 16000,
    ) -> T:
        """Ask for one ``schema`` instance.

        ``source`` is the material the step works on. It goes first, because providers
        that cache a prompt prefix charge the repeated part once — steps 4–8 all re-read
        the same text.

        ``effort`` ("low"…"max") trades thoroughness for tokens where the provider
        supports it, and is ignored where it does not.
        """

    def cost_report(self) -> list[dict[str, object]]:
        """One row per call made through this instance."""


def check_role(role: str) -> str:
    """Validate a role and return its tier — the same error text for every provider."""
    tier = ROLE_TIERS.get(role)
    if tier is None:
        raise LlmError(
            f"Unknown role {role!r}; known roles: {', '.join(sorted(ROLE_TIERS))}"
        )
    return tier


def roles_in_tier(tier: str) -> Sequence[str]:
    """Which pipeline roles run at this tier — used by the cost report."""
    return [role for role, value in ROLE_TIERS.items() if value == tier]


def estimate_tokens(text: str) -> int:
    """A rough token count for text we never sent to a tokeniser.

    Only the handoff provider needs this: it has no usage numbers to report, but the
    whole point of a dry run is to learn what the real run would cost. ~3.2 characters
    per token is about right for the mixed Russian/English the cards are written in;
    treat the result as an order of magnitude, never as a bill.
    """
    return max(1, round(len(text) / 3.2))


def get_llm(settings=None) -> LlmProvider:
    """Build the provider named by ``LLM_PROVIDER`` (default: anthropic).

    Imports the adapter lazily, so a missing optional dependency (or a missing key) only
    matters once that provider is actually asked for.
    """
    import os

    provider = (
        getattr(settings, "llm_provider", "") or os.environ.get("LLM_PROVIDER", "")
    ).strip().lower() or "anthropic"

    if provider in ("anthropic", "claude"):
        from .anthropic_provider import AnthropicProvider

        return AnthropicProvider(
            api_key=getattr(settings, "anthropic_api_key", None),
            models=_model_overrides(settings),
        )
    if provider in ("handoff", "manual", "session"):
        from .handoff_provider import HandoffProvider

        return HandoffProvider(root=getattr(settings, "llm_handoff_dir", None))
    if provider in ("openai", "openai_compat", "openrouter", "ollama"):
        from .openai_provider import OpenAICompatProvider

        return OpenAICompatProvider(
            base_url=getattr(settings, "llm_base_url", None),
            api_key=getattr(settings, "llm_api_key", None),
            models=_model_overrides(settings),
            strict_schema=getattr(settings, "llm_strict_schema", True),
        )
    raise LlmError(
        f"Unknown LLM_PROVIDER {provider!r}; "
        "known: anthropic, handoff, openai (any OpenAI-compatible endpoint)"
    )


def _model_overrides(settings) -> dict[str, str]:
    """Per-tier model names from settings or ``LLM_MODEL_STRONG``/``_MEDIUM``/``_CHEAP``."""
    import os

    from_settings = getattr(settings, "llm_models", None) or {}
    out = {}
    for tier in (STRONG, MEDIUM, CHEAP):
        value = (from_settings.get(tier)
                 or os.environ.get(f"LLM_MODEL_{tier.upper()}", "")).strip()
        if value:
            out[tier] = value
    return out
