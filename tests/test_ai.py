"""AI layer checks (no network except a local stub): `python tests/test_ai.py`.

Covers what can be checked without spending money:

- the role→tier registry — every pipeline step named in `docs/REWORK.md` § 7 must have a
  tier, and the yes/no steps must not be sitting on an expensive model;
- the **handoff** provider end to end: a request is written out, an answer on disk is
  validated against the schema, an identical request is not asked twice, and a wrong
  answer fails with the schema's own error. This is the provider stage 2 runs on, so it
  is the one that most needs covering;
- the **OpenAI-compatible** adapter against a stub HTTP server on localhost: the request
  shape, the schema-mode fallback for endpoints that reject `json_schema`, and the error
  paths. The stub is the point — it proves the adapter without any vendor;
- the **Claude** adapter's refusal to run without a key, with an error naming it;
- the test embedder's shape and determinism.

Real model calls are exercised by the stage-2 pipeline run, where the point is output
quality and cost.
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pydantic import BaseModel  # noqa: E402

from ai import (  # noqa: E402
    DIMENSIONS,
    AnswerPending,
    HashEmbedder,
    LlmError,
    cosine,
    get_embedder,
    get_llm,
)
from ai.anthropic_provider import MODELS, PRICES, AnthropicProvider  # noqa: E402
from ai.handoff_provider import HandoffProvider  # noqa: E402
from ai.llm import CHEAP, MEDIUM, DEFAULT_SYSTEM, ROLE_TIERS, STRONG, estimate_tokens  # noqa: E402
from ai.openai_provider import OpenAICompatProvider  # noqa: E402

failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  ok   {label}")
    else:
        failures.append(f"{label} {detail}".strip())
        print(f"  FAIL {label} {detail}")


class Facts(BaseModel):
    """A stand-in for a real pipeline schema."""

    statements: list[str]


print("role registry")
for role in ("plan", "split", "facts", "cards", "synthesis", "critic", "judge",
             "moderation"):
    check(f"role '{role}' has a tier", role in ROLE_TIERS)
check("the yes/no roles are on the cheap tier",
      ROLE_TIERS["judge"] == ROLE_TIERS["moderation"] == CHEAP)
check("the steps that shape the rest are on the strong tier",
      all(ROLE_TIERS[r] == STRONG for r in ("plan", "outline", "split", "synthesis")))
check("cards are written cheaply and checked by a stronger model (Р100)",
      ROLE_TIERS["facts"] == ROLE_TIERS["cards"] == CHEAP
      and ROLE_TIERS["critic"] == MEDIUM)
check("every tier has a Claude model", set(MODELS) == {"strong", "medium", "cheap"})
check("every Claude model has a price", all(m in PRICES for m in MODELS.values()))
check("no date suffixes in model ids",
      all("-20" not in name for name in MODELS.values()), str(sorted(MODELS.values())))
check("the system prompt forbids inventing facts", "never invent facts" in DEFAULT_SYSTEM)
check("token estimate is roughly text length / 3",
      40 <= estimate_tokens("x" * 128) <= 48, str(estimate_tokens("x" * 128)))

print("provider factory")
check("default is the Claude adapter", get_llm(None).name == "anthropic")


class _Settings:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


check("LLM_PROVIDER=handoff selects the file-based provider",
      get_llm(_Settings(llm_provider="handoff", llm_handoff_dir=None)).name == "handoff")
check("LLM_PROVIDER=openai selects the compatible adapter",
      get_llm(_Settings(llm_provider="openai")).name == "openai")
try:
    get_llm(_Settings(llm_provider="telepathy"))
    check("an unknown provider raises", False, "no exception")
except LlmError as error:
    check("an unknown provider is named in the error", "telepathy" in str(error))

print("claude adapter without a key")
claude = AnthropicProvider(api_key="")
check("reports itself unconfigured", claude.configured is False)
check("still knows which model a role would use",
      claude.model_for("judge") == "claude-haiku-5-5")
try:
    claude.ask("plan", Facts, "anything")
    check("a missing key raises", False, "no exception")
except LlmError as error:
    check("the error names the variable and the alternatives",
          "ANTHROPIC_API_KEY" in str(error) and "handoff" in str(error))
try:
    AnthropicProvider(api_key="dummy").ask("nonsense-role", Facts, "x")
    check("an unknown role raises", False, "no exception")
except LlmError as error:
    check("an unknown role is rejected before any call", "Unknown role" in str(error))
check("usage log starts empty", claude.cost_report() == [])


class FakeMessages:
    """Records how the adapter asked; answers through either way."""

    def __init__(self):
        self.asked = []

    def answer(self, way, request):
        self.asked.append((way, request))
        return type("R", (), {"parsed_output": request["output_format"](statements=[]), "usage": None})()

    def parse(self, **request):
        return self.answer("parse", request)

    def stream(self, **request):
        from contextlib import nullcontext
        done = self.answer("stream", request)
        return nullcontext(type("S", (), {"get_final_message": lambda self: done})())


big = AnthropicProvider(api_key="dummy")
big._client = type("C", (), {"messages": FakeMessages()})()
big.ask("outline", Facts, "x", source="book", max_tokens=64_000)
big.ask("split", Facts, "x", source="part")
(way1, req1), (way2, req2) = big._client.messages.asked
check("a long answer is streamed, a usual one is not", (way1, way2) == ("stream", "parse"))
check("the outline's source is not cached, the split's is",
      "cache_control" not in req1["messages"][0]["content"][0]
      and "cache_control" in req2["messages"][0]["content"][0])

print("handoff provider")
with tempfile.TemporaryDirectory() as tmp:
    handoff = HandoffProvider(root=tmp)
    check("needs no credential", handoff.configured is True)
    check("labels its model by tier", handoff.model_for("split") == "handoff:strong")

    try:
        handoff.ask("split", Facts, "Split this.", source="Декораторы оборачивают функции.")
        check("an unanswered request raises", False, "no exception")
    except AnswerPending as pending:
        request = pending.request_path
        check("the request file is written", request.exists())
        check("and is listed as pending", handoff.pending() == [request])
        body = request.read_text(encoding="utf-8")
        check("the request carries the instruction", "Split this." in body)
        check("the request carries the source", "Декораторы оборачивают функции." in body)
        check("the request carries the schema", '"statements"' in body)
        check("the request says where the answer goes", "answers" in body)

    answer = Path(tmp) / "answers" / f"{request.stem}.json"
    answer.write_text(json.dumps({"statements": ["Декоратор оборачивает функцию"]}),
                      encoding="utf-8")
    parsed = handoff.ask("split", Facts, "Split this.",
                         source="Декораторы оборачивают функции.")
    check("an answer on disk comes back parsed",
          parsed.statements == ["Декоратор оборачивает функцию"])
    check("nothing is pending any more", handoff.pending() == [])
    check("the same request is not asked twice",
          handoff.ask("split", Facts, "Split this.",
                      source="Декораторы оборачивают функции.").statements
          == parsed.statements)

    report = handoff.cost_report()
    check("the run is costed even without real usage numbers",
          len(report) == 2 and report[0]["estimated"] is True)
    check("and priced against the model it would have used",
          report[0]["projected_model"] == MODELS[STRONG]
          and report[0]["projected_usd"] > 0, str(report[0]))

    # A fenced answer is what a model writes when it forgets the instruction.
    answer.write_text('```json\n{"statements": ["ok"]}\n```', encoding="utf-8")
    check("a fenced answer is still accepted",
          handoff.ask("split", Facts, "Split this.",
                      source="Декораторы оборачивают функции.").statements == ["ok"])

    answer.write_text('{"statements": "not a list"}', encoding="utf-8")
    try:
        handoff.ask("split", Facts, "Split this.",
                    source="Декораторы оборачивают функции.")
        check("a wrong-shaped answer raises", False, "no exception")
    except LlmError as error:
        check("a wrong-shaped answer names the file and the schema",
              str(answer) in str(error) and "Facts" in str(error))

    # Changing the prompt by one word must be a new question, not a cache hit.
    try:
        handoff.ask("split", Facts, "Split this carefully.",
                    source="Декораторы оборачивают функции.")
        check("a changed prompt asks again", False, "answered from cache")
    except AnswerPending:
        check("a changed prompt asks again", True)

print("openai-compatible adapter (stub server)")
calls: list[dict] = []


class Stub(BaseHTTPRequestHandler):
    """Answers like a compatible endpoint; the last path segment picks the behaviour."""

    mode = "ok"

    def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler's interface
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or "{}")
        calls.append({"path": self.path, "body": body,
                      "auth": self.headers.get("Authorization")})
        mode = Stub.mode
        if mode == "no_schema_mode" and body.get("response_format", {}).get(
                "type") == "json_schema":
            self._send(400, {"error": {"message": "response_format json_schema unsupported"}})
            return
        if mode == "server_error":
            self._send(500, {"error": {"message": "boom"}})
            return
        if mode == "empty":
            self._send(200, {"choices": [{"message": {"content": ""},
                                          "finish_reason": "length"}]})
            return
        if mode == "garbage":
            self._send(200, {"choices": [{"message": {"content": '{"statements": 5}'}}],
                             "usage": {"prompt_tokens": 1, "completion_tokens": 1}})
            return
        self._send(200, {
            "choices": [{"message": {"content": '```json\n{"statements": ["одно"]}\n```'}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 9},
        })

    def _send(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):  # keep the test output clean
        return


server = HTTPServer(("127.0.0.1", 0), Stub)
threading.Thread(target=server.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{server.server_port}/v1"

openai = OpenAICompatProvider(base_url=base, api_key="secret-token",
                              models={"strong": "free/model-x", "medium": "m",
                                      "cheap": "c"})
check("reports itself configured", openai.configured is True)
result = openai.ask("split", Facts, "Split this.", source="Текст.")
check("the answer is parsed", result.statements == ["одно"])
check("a fenced reply from the endpoint is tolerated", result.statements == ["одно"])
sent = calls[-1]
check("it posts to /chat/completions", sent["path"].endswith("/chat/completions"))
check("the configured model is used", sent["body"]["model"] == "free/model-x")
check("the key is sent as a bearer token", sent["auth"] == "Bearer secret-token")
check("the system prompt is the first message",
      sent["body"]["messages"][0]["role"] == "system"
      and "never invent facts" in sent["body"]["messages"][0]["content"])
check("source comes before the instruction in the user message",
      sent["body"]["messages"][1]["content"].index("Текст.")
      < sent["body"]["messages"][1]["content"].index("Split this."))
check("the schema is sent for the endpoint to enforce",
      sent["body"]["response_format"]["type"] == "json_schema")
usage = openai.cost_report()[-1]
check("usage is recorded from the endpoint's numbers",
      usage["input_tokens"] == 120 and usage["output_tokens"] == 9)
check("and notes the schema was enforced server-side", usage["json_schema_mode"] is True)

Stub.mode = "no_schema_mode"
retried = openai.ask("split", Facts, "Split this again.", source="Текст.")
check("an endpoint without json_schema mode is retried, not failed",
      retried.statements == ["одно"])
check("the retry asks for a json object", calls[-1]["body"]["response_format"]["type"]
      == "json_object")
check("and pastes the schema into the prompt",
      '"statements"' in calls[-1]["body"]["messages"][1]["content"])
check("the degraded mode is visible in the report",
      openai.cost_report()[-1]["json_schema_mode"] is False)

Stub.mode = "garbage"
try:
    openai.ask("split", Facts, "Nonsense.", source="Текст.")
    check("an answer the schema rejects raises", False, "no exception")
except LlmError as error:
    check("an answer the schema rejects names the model", "free/model-x" in str(error))

Stub.mode = "empty"
try:
    openai.ask("split", Facts, "Empty.", source="Текст.")
    check("an empty reply raises", False, "no exception")
except LlmError as error:
    check("an empty reply reports the finish reason", "length" in str(error))

Stub.mode = "server_error"
try:
    openai.ask("split", Facts, "Boom.", source="Текст.")
    check("a 500 raises", False, "no exception")
except LlmError as error:
    check("a 500 is reported with its status", "500" in str(error))
server.shutdown()

print("openai-compatible adapter (misconfiguration)")
bare = OpenAICompatProvider(base_url="", api_key="", models={})
check("reports itself unconfigured", bare.configured is False)
try:
    bare.ask("split", Facts, "x")
    check("a missing base url raises", False, "no exception")
except LlmError as error:
    check("the error names LLM_BASE_URL", "LLM_BASE_URL" in str(error))
try:
    OpenAICompatProvider(base_url=base, models={}).ask("split", Facts, "x")
    check("a missing model raises", False, "no exception")
except LlmError as error:
    check("the error names the tier's variable", "LLM_MODEL_STRONG" in str(error))

print("embedder")
embedder = get_embedder("hash")
vectors = embedder.embed(["декораторы", "декораторы", "мьютексы"])
check("one vector per text", len(vectors) == 3)
check("dimension matches the schema", all(len(v) == DIMENSIONS for v in vectors))
check("vectors are normalised", all(abs(sum(x * x for x in v) - 1.0) < 1e-9 for v in vectors))
check("same text → same vector (deterministic)", vectors[0] == vectors[1])
check("different text → different vector", vectors[0] != vectors[2])
check("cosine of a vector with itself is 1", abs(cosine(vectors[0], vectors[1]) - 1.0) < 1e-9)
check("empty input → empty output", embedder.embed([]) == [])
check("the hash embedder is a usable Embedder", isinstance(embedder, HashEmbedder))
try:
    get_embedder("elsewhere")
    check("unknown provider raises", False, "no exception")
except ValueError as error:
    check("unknown provider is rejected", "EMBEDDINGS_PROVIDER" in str(error))

print()
if failures:
    print(f"{len(failures)} check(s) FAILED:")
    for failure in failures:
        print(f"  - {failure}")
    sys.exit(1)
print("all AI layer checks passed")
