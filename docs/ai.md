# The AI layer

Two modules, one job each. `ai/llm.py` is the only place that talks to Claude;
`ai/embedder.py` is the only place that produces vectors. Everything else in the pipeline
goes through them, so a model can be re-pointed or a provider swapped in one file.

Nothing here runs unless a pipeline step is invoked: the app serves and schedules existing
cards with no API key configured (`Settings.ai_configured` is how you check).

## `ai/llm.py` — typed calls to Claude

Each step hands over a Pydantic model and gets a validated instance back (structured
outputs via `client.messages.parse`), so no step parses free text and a malformed answer
fails at the boundary instead of halfway down the pipeline.

```python
from ai import Llm
from pydantic import BaseModel

class TopicPlan(BaseModel):
    title: str
    scope: str
    expected_facts: int

plan = Llm().ask("plan", TopicPlan, "Split this document into topics…", source=document_text)
```

`source` is the material a step works on. It goes first in the request and is marked as
the cache prefix, because steps 4–8 all re-read the same text — see
[REWORK.md](REWORK.md#7-ии-пайплайн).

### Role → model

Pipeline code names a **role**, never a model. Costs per 1M tokens (input/output):
`claude-opus-5-5` $4/$20 · `claude-sonnet-5-5` $2/$10 · `claude-haiku-5-5` $0.10/$0.50.

| Role | What it does | Model |
|---|---|---|
| `plan` | document → tree of topics | `claude-opus-5-5` |
| `split` | topic text → passages, one thought each | `claude-opus-5-5` |
| `facts` | passage → atomic statements, core/detail | `claude-opus-5-5` |
| `cards` | fact → 1–2 atomic cards | `claude-opus-5-5` |
| `synthesis` | topic → synthesis card + checklist points | `claude-opus-5-5` |
| `critic` | is this card faithful, unambiguous, hint-free? | `claude-sonnet-5-5` |
| `judge` | same topic / same fact? (only the grey zone) | `claude-haiku-5-5` |
| `moderation` | classify an upload before anything is generated | `claude-haiku-5-5` |

`effort` ("low"…"max") is accepted per call and left unset by default. Per-step levels are
a stage-2 decision: they only mean something once a real run has been measured.

`Llm.cost_report()` returns one row per call (model, input/output tokens, cache hits) —
that is where the pipeline's cost measurement comes from.

## `ai/embedder.py` — the cheap half of deduplication

"Is this fact already in the graph?" and "is this topic already here?" get asked thousands
of times. Asking an LLM each time is the most expensive way to answer, so the main path is
a pgvector lookup and the LLM judges only the grey zone between the thresholds.

Anthropic has no embeddings endpoint, so the provider is separate and swappable via
`EMBEDDINGS_PROVIDER`:

| Provider | What it is | Cost |
|---|---|---|
| `local` (default) | `intfloat/multilingual-e5-small` on CPU, 384 dimensions. Multilingual on purpose: a Russian query must find an English topic. Needs `uv sync --extra embeddings`. | free, ~300 MB RAM |
| `hash` | deterministic nonsense vectors, **tests only** — no semantics | free |

Whether the local model's memory footprint is acceptable in the service is open question
В3 in [REWORK.md](REWORK.md#9-открытые-вопросы), to be settled by measurement in stage 2.

> **The dimension is part of the schema.** The `vector(384)` columns mean that changing
> the model requires a migration *and* re-embedding everything.

## Tests

`uv run python tests/test_ai.py` — no network, no model download: the role registry, the
clear failure when the key is missing, and the test embedder's shape and determinism. The
real calls are exercised by the stage-2 pipeline run on one real topic, where the point is
output quality and cost, not assertions.
