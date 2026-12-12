"""AI layer checks (no network, no model download): `python tests/test_ai.py`.

Covers what can be checked without spending money: the role→model registry, that a
missing API key fails with a clear error rather than at some later line, and the test
embedder's shape and determinism. The real calls are exercised by the stage-2 pipeline
run against one real topic, where the point is output quality and cost.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ai import DIMENSIONS, HashEmbedder, Llm, LlmError, cosine, get_embedder  # noqa: E402
from ai.llm import DEFAULT_SYSTEM, MODELS  # noqa: E402

failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  ok   {label}")
    else:
        failures.append(f"{label} {detail}".strip())
        print(f"  FAIL {label} {detail}")


print("model registry")
# Every pipeline step named in docs/REWORK.md § 7 must have a model behind it.
for role in ("plan", "split", "facts", "cards", "synthesis", "critic", "judge", "moderation"):
    check(f"role '{role}' is mapped", role in MODELS)
check("no date suffixes in model ids",
      all(not name[-1].isdigit() or "-20" not in name for name in MODELS.values()),
      str(sorted(set(MODELS.values()))))
check("the cheap roles are on a cheap model",
      MODELS["judge"] == MODELS["moderation"] == "claude-haiku-5-5", MODELS["judge"])
check("the system prompt forbids inventing facts", "never invent facts" in DEFAULT_SYSTEM)

print("llm without a key")
llm = Llm(api_key="")
check("reports itself unconfigured", llm.configured is False)
try:
    llm.ask("plan", HashEmbedder, "anything")  # type: ignore[arg-type]
    check("missing key raises", False, "no exception")
except LlmError as error:
    check("missing key raises LlmError naming the variable", "ANTHROPIC_API_KEY" in str(error))
try:
    Llm(api_key="dummy").ask("nonsense-role", HashEmbedder, "x")  # type: ignore[arg-type]
    check("unknown role raises", False, "no exception")
except LlmError as error:
    check("unknown role is rejected before any call", "Unknown role" in str(error))
check("usage log starts empty", llm.cost_report() == [])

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
