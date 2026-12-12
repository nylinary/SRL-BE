"""The one place that talks to Claude.

Every pipeline step wants a *typed* answer, not prose: it hands over a Pydantic model and
gets a validated instance back (structured outputs), so no step parses free text and a
malformed answer fails loudly at the boundary instead of halfway down the pipeline.

Two things are deliberately centralised here:

- **Which model does which job** (:data:`MODELS`). Pipeline code names a *role*
  ("plan", "critic"), never a model, so re-pointing a step at a cheaper model is a
  one-line change — and the pipeline is where most of the money goes.
- **Prompt caching.** Steps 4–8 all read the same source text. Passing it as ``source``
  marks it as the cached prefix, so only the instruction is charged in full after the
  first call.

Costs, for when a step gets re-pointed (per 1M tokens, input/output):
``claude-opus-5-5`` $4/$20 · ``claude-sonnet-5-5`` $2/$10 · ``claude-haiku-5-5`` $0.10/$0.50.
"""

from __future__ import annotations

import os
from typing import Sequence, TypeVar

from pydantic import BaseModel

# Role → model. Roles are the pipeline's vocabulary; see docs/REWORK.md § 7.
MODELS: dict[str, str] = {
    "plan": "claude-opus-5-5",       # document → tree of topics: the shape of everything after
    "split": "claude-opus-5-5",      # topic text → passages, one thought each
    "facts": "claude-opus-5-5",      # passage → atomic statements, core/detail
    "cards": "claude-opus-5-5",      # fact → 1–2 atomic cards
    "synthesis": "claude-opus-5-5",  # topic → synthesis card + its checklist points
    "critic": "claude-sonnet-5-5",   # is this card faithful, unambiguous, hint-free?
    "judge": "claude-haiku-5-5",     # same topic / same fact? only the grey zone reaches it
    "moderation": "claude-haiku-5-5",  # classify an upload before anything is generated
}

DEFAULT_SYSTEM = (
    "You structure material that is given to you into spaced-repetition study content. "
    "You never invent facts: everything you output must be supported by the supplied text. "
    "When the text does not say something, say so instead of filling the gap."
)

T = TypeVar("T", bound=BaseModel)


class LlmError(RuntimeError):
    """A call failed, or came back in a shape the caller's schema rejects."""


class Llm:
    """A thin, typed wrapper over the Anthropic Messages API.

    The client is built lazily so importing this module (and the whole app) works with no
    API key configured — the key is only needed once a pipeline step actually runs.
    """

    def __init__(self, api_key: str | None = None) -> None:
        self._api_key = (api_key or os.environ.get("ANTHROPIC_API_KEY", "")).strip()
        self._client = None
        # Every call appends its token usage, so a pipeline run can report what it cost.
        self.usage: list[dict[str, object]] = []

    @property
    def configured(self) -> bool:
        return bool(self._api_key)

    def _ensure_client(self):
        if self._client is None:
            if not self._api_key:
                raise LlmError(
                    "ANTHROPIC_API_KEY is not set — the AI pipeline cannot run without it."
                )
            try:
                import anthropic
            except ImportError as error:  # pragma: no cover - dependency is declared
                raise LlmError("The 'anthropic' package is not installed.") from error
            self._client = anthropic.Anthropic(api_key=self._api_key)
        return self._client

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
        """Ask the model for one ``schema`` instance.

        ``source`` is the material the step works on; it goes first and is marked as the
        cache prefix, because consecutive steps re-send the same text.

        ``effort`` ("low"…"max") trades thoroughness for tokens; left unset, the API
        default applies (``medium`` on Claude Opus 5.5). Per-step levels are a stage-2
        decision: they only mean something once a real run has been measured.
        """
        if role not in MODELS:
            raise LlmError(f"Unknown role {role!r}; known roles: {', '.join(sorted(MODELS))}")
        client = self._ensure_client()

        content: list[dict[str, object]] = []
        if source:
            content.append({
                "type": "text",
                "text": source,
                "cache_control": {"type": "ephemeral"},
            })
        content.append({"type": "text", "text": instruction})

        extra = {"output_config": {"effort": effort}} if effort else {}
        try:
            response = client.messages.parse(
                model=MODELS[role],
                max_tokens=max_tokens,
                system=system or DEFAULT_SYSTEM,
                output_format=schema,
                messages=[{"role": "user", "content": content}],
                **extra,
            )
        except Exception as error:  # network, auth, refusal, schema violation
            raise LlmError(f"{role}: {type(error).__name__}: {error}") from error

        self.usage.append({
            "role": role,
            "model": MODELS[role],
            "input_tokens": getattr(response.usage, "input_tokens", None),
            "output_tokens": getattr(response.usage, "output_tokens", None),
            "cache_read_input_tokens": getattr(response.usage, "cache_read_input_tokens", None),
            "cache_creation_input_tokens": getattr(
                response.usage, "cache_creation_input_tokens", None),
        })
        parsed = response.parsed_output
        if parsed is None:
            raise LlmError(f"{role}: the model returned no parsable {schema.__name__}")
        return parsed

    def cost_report(self) -> list[dict[str, object]]:
        """What this instance has spent so far, one row per call."""
        return list(self.usage)


def roles_for(model: str) -> Sequence[str]:
    """Which pipeline roles currently run on ``model`` — used by the cost report."""
    return [role for role, name in MODELS.items() if name == model]
