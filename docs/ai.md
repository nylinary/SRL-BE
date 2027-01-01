# The AI layer

Two concerns, kept apart. `ai/llm.py` holds the **contract** — what a pipeline step may
ask for — and one adapter per transport sits beside it. `ai/embedder.py` is the only place
that produces vectors.

Nothing here runs unless a pipeline step is invoked: the app serves and schedules existing
cards with no AI configured at all (`Settings.ai_configured` is how you check).

## The contract

A step names a **role** and hands over a **Pydantic schema**. It never names a model, a
vendor, or an endpoint.

```python
from ai import get_llm
from pydantic import BaseModel

class TopicPlan(BaseModel):
    title: str
    scope: str
    description: str
    expected_facts: int

plan = get_llm(settings).ask("plan", TopicPlan, "Split this document into topics…",
                             source=document_text)
```

`source` is the material the step works on. It goes first in the request, because
providers that cache a prompt prefix charge the repeated part once — steps 4–8 all re-read
the same text (see [REWORK.md](REWORK.md#7-ии-пайплайн)).

A malformed answer raises `LlmError` at the boundary with the schema's own message,
instead of surfacing halfway down the pipeline as a missing dictionary key.

### Roles map to a tier, not to a model

A role says how hard its job is; each provider maps the three tiers onto its own
catalogue. That is what makes a vendor swap a setting rather than a rewrite of eight call
sites.

| Role | What it does | Tier |
|---|---|---|
| `plan` | document → tree of topics | strong |
| `split` | topic text → passages, one thought each | strong |
| `facts` | passage → atomic statements, core/detail | cheap (Р100) |
| `cards` | fact → 1–2 atomic cards, each then judged by `critic` | cheap (Р100) |
| `synthesis` | topic → synthesis card + checklist points | strong |
| `critic` | is this card faithful, unambiguous, hint-free? | medium |
| `lists` | uncarded detail facts → one enumeration card per list (step 7b, Р27) | strong |
| `dedupe` | do two cards of one material test the same thing? (step 8b, Р23) | medium |
| `link` | how related is each candidate pair of topics? (step 9) | cheap |
| `bridge` | two strongly related topics → 1–2 cards that need both (step 9) | strong |
| `judge` | same topic / same fact? (only the grey zone) | cheap |
| `moderation` | classify an upload before anything is generated | cheap |

`effort` ("low"…"max") is accepted per call and ignored by providers that have no such
knob. Per-step levels are a stage-2 decision: they only mean something once a real run has
been measured.

`cost_report()` returns one row per call — that is where the pipeline's cost measurement
comes from. A background run keeps the sums per role in `last_pass.roles` (model, calls, tokens,
price) and the critic's verdicts in `last_pass.critic`.

## The providers

Pick one with `LLM_PROVIDER`.

| `LLM_PROVIDER` | Module | What it is |
|---|---|---|
| `anthropic` (default) | `ai/anthropic_provider.py` | the Claude Messages API: structured outputs enforced server-side, prompt caching, real token usage and a priced cost report |
| `handoff` | `ai/handoff_provider.py` | no API at all — requests are written to files and answered by whoever is driving the run |
| `openai` | `ai/openai_provider.py` | any OpenAI-compatible endpoint: OpenRouter, Groq, Together, a local Ollama or LM Studio |

### `anthropic`

Tier → model, with USD per 1M tokens (input/output):

| Tier | Model | Price |
|---|---|---|
| strong | `claude-opus-5-5` | $4 / $20 |
| medium | `claude-sonnet-5-5` | $2 / $10 |
| cheap | `claude-haiku-5-5` | $0.10 / $0.50 |

Cache reads are charged $0.20 / $0.10 / $0.01 per 1M (strong / medium / cheap) and cache writes
1.25× of input, which is what
`cost_report()`'s `usd` already accounts for. Override a tier with `LLM_MODEL_STRONG` and
friends.

### `handoff` — the pipeline without an API

The pipeline's quality has to be judged before any money is spent on it, and an API quota
is finite. Under this provider a step builds exactly the prompt it would have sent, writes
it to a file, and stops. Whoever is driving the run — a Claude Code session, or the owner
in an editor — writes the answer back as JSON, and it is validated against the very same
schema the API path uses. **Same steps, same prompts, same contract; only the transport
differs.**

```
var/llm/                       # LLM_HANDOFF_DIR, gitignored
├── pending/facts-6b1f….md     # the request: role, system, instruction, source, schema
└── answers/facts-6b1f….json   # the answer: JSON for that schema, nothing else
```

How a run goes:

1. the step calls `ask()`; the request lands in `pending/` and `AnswerPending` is raised,
   carrying the file's path;
2. the caller catches it and carries on with the other items, so **one pass produces every
   unanswered request** rather than stopping at the first;
3. the driver answers each one in `answers/`;
4. the same command is run again — answers already on disk come back immediately.

Request ids are content-addressed (a hash of role, schema, system, instruction and
source), which is what makes step 4 work: an identical request is a question already
answered, and changing a prompt by one word asks a genuinely new one. The `answers/`
directory therefore doubles as a replayable transcript of every decision a run made —
which is the thing stage 2 has to judge.

Since there are no usage numbers to report, `cost_report()` estimates tokens from text
length and prices them against the Claude model that tier would have used
(`projected_usd`). Treat it as an order of magnitude, never as a bill.

### `openai` — one adapter for every compatible endpoint

Configured by `LLM_BASE_URL`, `LLM_API_KEY` (omit for a local server) and one model name
per tier: `LLM_MODEL_STRONG`, `LLM_MODEL_MEDIUM`, `LLM_MODEL_CHEAP`. There are no default
model names on purpose — every endpoint names its models differently, and a stale guess
fails as a confusing 404 instead of a clear "configure this".

**Schema enforcement degrades, it does not disappear.** The adapter asks for
`response_format: json_schema` first. An endpoint that does not implement it answers
400/422, so the call is retried once as `json_object` with the schema pasted into the
prompt; the answer is validated locally either way, and `json_schema_mode` in the cost
report says which path was taken. A weaker model will fail validation more often — that is
information about the model, not a crash.

No prompt caching here: the vendors that offer it do so differently, and `source` being
re-sent is a cost question rather than a correctness one.

## `ai/embedder.py` — the cheap half of deduplication

"Is this fact already in the graph?" and "is this topic already here?" get asked thousands
of times. Asking an LLM about every pair is the most expensive way to answer, so a pgvector
lookup narrows thousands of possibilities to at most three candidates and the LLM decides
between those. It does decide: a threshold deciding by itself merged facts that differ
only in an identifier — see docs/pipeline.md and REWORK.md § 11b.

No major vendor's chat API doubles as an embeddings endpoint, so the provider is separate
and swappable via `EMBEDDINGS_PROVIDER`:

| Provider | What it is | Cost |
|---|---|---|
| `local` (default) | `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` on CPU, 384 dimensions. Multilingual on purpose: a Russian statement must match an English one. Needs `uv sync --extra embeddings`. | free, ~250 MB RAM |
| `hash` | deterministic nonsense vectors, **tests only** — no semantics | free |

**The model must be paraphrase-trained, not retrieval-trained.** The first choice here was
`intfloat/multilingual-e5-small`, and measuring it on the owner's own facts (REWORK.md
§ 11a) showed it gives no usable signal for this job at all: duplicates averaged 0.947 and
*deliberately distinct* facts 0.948, so 28 of 35 facts would have been silently merged into
a neighbour. A retrieval model is trained to pull every passage about a subject towards a
query; telling two statements about one subject apart is a different task. Before changing
this setting, re-run the separability check — a model that cannot separate the two
populations turns deduplication into silent data loss.

> **The dimension is part of the schema.** The `vector(384)` columns mean that a model of
> another size requires a migration, and *any* model change requires re-embedding
> everything: `python -m pipeline reembed`. Vectors from two models are not comparable, so
> a half-re-embedded base answers "nothing is similar" to every question.

## Tests

`uv run python tests/test_ai.py` — no vendor, no model download, no spend:

- the role→tier registry, and that the yes/no steps are not sitting on an expensive model;
- the **handoff** provider end to end: the request file's contents, an answer validated
  from disk, the same request not asked twice, a changed prompt asked again, a fenced
  answer tolerated, a wrong-shaped answer rejected with the schema's error;
- the **openai** adapter against a stub HTTP server on localhost: the request shape, the
  bearer token, source before instruction, the `json_schema` → `json_object` fallback, and
  the 500 / empty-reply / schema-rejected paths;
- the **anthropic** adapter's refusal to run without a key, with an error naming both the
  variable and the two alternatives;
- the embedder's shape, normalisation and determinism.

The real calls are exercised by the stage-2 pipeline run on one real topic, where the point
is output quality and cost, not assertions.
