"""One adapter for every OpenAI-compatible endpoint.

OpenRouter, Groq, Together, DeepInfra, a local Ollama or LM Studio — they all speak the
same ``POST /chat/completions``, so they are all this one class with a different
``LLM_BASE_URL`` and model names. That is the point: trying a free or local model must
not mean writing another adapter.

Configuration (settings or environment):

====================== ==========================================================
``LLM_BASE_URL``       e.g. ``https://openrouter.ai/api/v1``, ``http://localhost:11434/v1``
``LLM_API_KEY``        omit for a local server that wants no credential
``LLM_MODEL_STRONG``   the model for the steps that shape everything after them
``LLM_MODEL_MEDIUM``   the critic
``LLM_MODEL_CHEAP``    the yes/no steps
``LLM_STRICT_SCHEMA``  ``0`` to skip JSON-schema mode (see below)
====================== ==========================================================

There is no default model list on purpose: every endpoint names its models differently,
and a stale guess fails as a confusing 404 rather than a clear "configure this".

**Schema enforcement degrades, it does not disappear.** The adapter first asks for
``response_format: json_schema`` (strict). Endpoints that do not implement it answer 400
or 422 — so the call is retried once as ``json_object`` with the schema pasted into the
instruction, and the answer is validated locally either way. A weak model will fail that
validation more often, which is information, not a crash: the pipeline sees the same
:class:`ai.llm.LlmError` it would see from a refusal.

No prompt caching here: the vendors that support it do so differently, and ``source``
being sent in full is a cost question, not a correctness one.
"""

from __future__ import annotations

import json
import os

from pydantic import ValidationError

from .llm import CHEAP, MEDIUM, STRONG, DEFAULT_SYSTEM, LlmError, T, check_role

TIMEOUT_SECONDS = 180.0


class OpenAICompatProvider:
    """Chat-completions with a JSON schema, against whatever endpoint is configured."""

    name = "openai"

    def __init__(self, base_url: str | None = None, api_key: str | None = None,
                 models: dict[str, str] | None = None,
                 strict_schema: bool = True) -> None:
        self.base_url = (
            base_url or os.environ.get("LLM_BASE_URL", "")
        ).strip().rstrip("/")
        self._api_key = (api_key or os.environ.get("LLM_API_KEY", "")).strip()
        self._models = {
            tier: (models or {}).get(tier, "").strip()
            for tier in (STRONG, MEDIUM, CHEAP)
        }
        env = os.environ.get("LLM_STRICT_SCHEMA", "").strip().lower()
        self.strict_schema = strict_schema if env == "" else env not in ("0", "false", "no")
        self.usage: list[dict[str, object]] = []

    @property
    def configured(self) -> bool:
        return bool(self.base_url) and any(self._models.values())

    def model_for(self, role: str) -> str:
        tier = check_role(role)
        model = self._models.get(tier)
        if not model:
            raise LlmError(
                f"No model configured for the {tier!r} tier "
                f"(role {role!r}) — set LLM_MODEL_{tier.upper()}."
            )
        return model

    def ask(self, role: str, schema: type[T], instruction: str, *,
            source: str | None = None, system: str | None = None,
            effort: str | None = None, max_tokens: int = 16000) -> T:
        if not self.base_url:
            raise LlmError(
                "LLM_BASE_URL is not set — e.g. https://openrouter.ai/api/v1 "
                "or http://localhost:11434/v1 for a local Ollama."
            )
        model = self.model_for(role)
        system = system or DEFAULT_SYSTEM

        content = f"{source}\n\n{instruction}" if source else instruction
        schema_json = schema.model_json_schema()

        payload = {
            "model": model,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": content},
            ],
        }
        if self.strict_schema:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": schema.__name__,
                    "schema": schema_json,
                    "strict": True,
                },
            }
            data, degraded = self._post(role, payload,
                                        fallback=(schema_json, content))
        else:
            payload["response_format"] = {"type": "json_object"}
            payload["messages"][1]["content"] = self._with_schema(content, schema_json)
            data, _ = self._post(role, payload)
            degraded = True  # asked for json_object: nothing enforced it server-side

        text = self._message_text(role, data)
        try:
            parsed = schema.model_validate_json(text)
        except ValidationError as error:
            raise LlmError(
                f"{role}: {model} answered in a shape {schema.__name__} rejects"
                f"{' (endpoint has no json_schema mode)' if degraded else ''}:\n{error}"
            ) from error

        usage = data.get("usage") or {}
        self.usage.append({
            "role": role,
            "model": model,
            "endpoint": self.base_url,
            "input_tokens": usage.get("prompt_tokens"),
            "output_tokens": usage.get("completion_tokens"),
            "json_schema_mode": not degraded,
            # Prices vary per endpoint and change weekly; the caller prices its own run.
            "usd": None,
        })
        return parsed

    # ------------------------------------------------------------------ HTTP

    def _post(self, role: str, payload: dict, *,
              fallback: tuple[dict, str] | None = None) -> tuple[dict, bool]:
        """POST the payload and return ``(reply, degraded)``.

        ``degraded`` says the answer came back without the endpoint enforcing the schema.
        With ``fallback`` given, a 400/422 — how an endpoint without ``json_schema``
        mode refuses — is retried once as ``json_object`` with the schema in the prompt;
        without it, the status is raised as-is.
        """
        import httpx

        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        url = f"{self.base_url}/chat/completions"

        try:
            response = httpx.post(url, json=payload, headers=headers,
                                  timeout=TIMEOUT_SECONDS)
        except Exception as error:  # DNS, refused, timeout
            raise LlmError(f"{role}: {type(error).__name__}: {error}") from error

        if response.status_code in (400, 422) and fallback is not None:
            schema_json, content = fallback
            retry = dict(payload)
            retry["response_format"] = {"type": "json_object"}
            retry["messages"] = [
                payload["messages"][0],
                {"role": "user", "content": self._with_schema(content, schema_json)},
            ]
            data, _ = self._post(role, retry)
            return data, True

        if response.status_code >= 400:
            raise LlmError(
                f"{role}: {self.base_url} returned {response.status_code}: "
                f"{response.text[:400]}"
            )
        try:
            return response.json(), False
        except ValueError as error:
            raise LlmError(f"{role}: the endpoint's reply is not JSON: {error}") from error

    @staticmethod
    def _with_schema(content: str, schema_json: dict) -> str:
        """Paste the schema into the prompt, for endpoints without json_schema mode."""
        return (
            f"{content}\n\n"
            "Answer with JSON only — no prose, no code fences — matching this schema:\n"
            f"{json.dumps(schema_json, ensure_ascii=False)}"
        )

    @staticmethod
    def _message_text(role: str, data: dict) -> str:
        choices = data.get("choices") or []
        if not choices:
            raise LlmError(f"{role}: the endpoint returned no choices: {str(data)[:300]}")
        message = choices[0].get("message") or {}
        text = (message.get("content") or "").strip()
        if not text:
            reason = choices[0].get("finish_reason") or message.get("refusal") or "empty"
            raise LlmError(f"{role}: the model returned no content ({reason})")
        if text.startswith("```"):
            text = text.split("\n", 1)[-1]
            if text.rstrip().endswith("```"):
                text = text.rstrip()[:-3]
        return text

    def cost_report(self) -> list[dict[str, object]]:
        return list(self.usage)
