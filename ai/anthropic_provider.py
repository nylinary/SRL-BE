"""The Claude adapter: structured outputs and prompt caching over the Messages API.

This is the provider the pipeline runs on in production. Two features of the API are
worth the coupling:

- **Structured outputs** (``messages.parse`` + ``output_format``) — the schema is
  enforced by the API, so a step either gets its Pydantic instance or a loud failure.
- **Prompt caching** — ``source`` is marked as the cached prefix, so the source text
  that steps 4–8 all re-read is charged in full once rather than eight times.

Prices below are per 1M tokens, input/output, and are what the cost report multiplies by.
"""

from __future__ import annotations

import os

from .llm import CHEAP, MEDIUM, STRONG, DEFAULT_SYSTEM, LlmError, T, check_role

# Tier → model. Opus for the steps that decide the shape of everything after them,
# Haiku for yes/no about a sentence and for the cards that Sonnet then checks (Р100).
MODELS: dict[str, str] = {
    STRONG: "claude-opus-5-5",
    MEDIUM: "claude-sonnet-5-5",
    CHEAP: "claude-haiku-5-5",
}

# USD per 1M tokens: (input, output, cache read). Cache writes are 1.25× of input.
PRICES: dict[str, tuple[float, float, float]] = {
    "claude-opus-5-5": (4.0, 20.0, 0.20),
    "claude-sonnet-5-5": (2.0, 10.0, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
}


# Roles whose source no later step re-reads: writing it to the cache costs a quarter more
# and buys nothing.
UNCACHED = {"outline"}

# Above this the SDK refuses a request that is not streamed (it could outlast the timeout).
STREAM_ABOVE = 16000


class AnthropicProvider:
    """A thin, typed wrapper over the Anthropic Messages API.

    The client is built lazily, so importing this module (and the whole app) works with
    no API key configured: the key is only needed once a pipeline step actually runs.
    """

    name = "anthropic"

    def __init__(self, api_key: str | None = None,
                 models: dict[str, str] | None = None) -> None:
        self._api_key = (api_key or os.environ.get("ANTHROPIC_API_KEY", "")).strip()
        self._models = {**MODELS, **(models or {})}
        self._client = None
        self.usage: list[dict[str, object]] = []

    @property
    def configured(self) -> bool:
        return bool(self._api_key)

    def model_for(self, role: str) -> str:
        return self._models[check_role(role)]

    def _ensure_client(self):
        if self._client is None:
            if not self._api_key:
                raise LlmError(
                    "ANTHROPIC_API_KEY is not set. Either set it, or run with "
                    "LLM_PROVIDER=handoff (answered by the session driving the "
                    "pipeline) or LLM_PROVIDER=openai (any OpenAI-compatible endpoint)."
                )
            try:
                import anthropic
            except ImportError as error:  # pragma: no cover - dependency is declared
                raise LlmError("The 'anthropic' package is not installed.") from error
            self._client = anthropic.Anthropic(api_key=self._api_key)
        return self._client

    def ask(self, role: str, schema: type[T], instruction: str, *,
            source: str | None = None, system: str | None = None,
            effort: str | None = None, max_tokens: int = 16000) -> T:
        model = self.model_for(role)
        client = self._ensure_client()

        content: list[dict[str, object]] = []
        if source:
            block: dict[str, object] = {"type": "text", "text": source}
            if role not in UNCACHED:
                block["cache_control"] = {"type": "ephemeral"}
            content.append(block)
        content.append({"type": "text", "text": instruction})

        extra = {"output_config": {"effort": effort}} if effort else {}
        try:
            request = dict(
                model=model,
                max_tokens=max_tokens,
                system=system or DEFAULT_SYSTEM,
                output_format=schema,
                messages=[{"role": "user", "content": content}],
                **extra,
            )
            if max_tokens > STREAM_ABOVE:
                with client.messages.stream(**request) as stream:
                    response = stream.get_final_message()
            else:
                response = client.messages.parse(**request)
        except Exception as error:  # network, auth, refusal, schema violation
            raise LlmError(f"{role}: {type(error).__name__}: {error}") from error

        usage = getattr(response, "usage", None)
        self.usage.append({
            "role": role,
            "model": model,
            "input_tokens": getattr(usage, "input_tokens", None),
            "output_tokens": getattr(usage, "output_tokens", None),
            "cache_read_input_tokens": getattr(usage, "cache_read_input_tokens", None),
            "cache_creation_input_tokens": getattr(
                usage, "cache_creation_input_tokens", None),
            "usd": self._price(model, usage),
        })
        parsed = response.parsed_output
        if parsed is None:
            raise LlmError(f"{role}: the model returned no parsable {schema.__name__}")
        return parsed

    @staticmethod
    def _price(model: str, usage) -> float | None:
        """What this call cost, or ``None`` if the model's price is not on file."""
        rates = PRICES.get(model)
        if rates is None or usage is None:
            return None
        per_in, per_out, per_cached = rates
        plain = getattr(usage, "input_tokens", 0) or 0
        cached = getattr(usage, "cache_read_input_tokens", 0) or 0
        written = getattr(usage, "cache_creation_input_tokens", 0) or 0
        out = getattr(usage, "output_tokens", 0) or 0
        million = 1_000_000
        return round(
            (plain * per_in + cached * per_cached + written * per_in * 1.25
             + out * per_out) / million,
            6,
        )

    def cost_report(self) -> list[dict[str, object]]:
        return list(self.usage)
