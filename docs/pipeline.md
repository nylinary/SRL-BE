# The AI pipeline

Material in, atomic cards and a synthesis card out. Steps 2–8 of
[REWORK.md § 7](REWORK.md), driven by a command line tool — there is no UI yet, by
design: stage 2 of the rework exists to judge the *output*, and a screen would get in the
way of reading it.

```bash
uv run python -m pipeline ingest-card <card-id>   # step 1: a card becomes a source
uv run python -m pipeline ingest-text <file> --title "…"
uv run python -m pipeline run <source-id>         # steps 2–8; safe to repeat
uv run python -m pipeline pending                 # unanswered handoff requests
uv run python -m pipeline show <source-id> [-v]   # what the run produced
uv run python -m pipeline cost                    # steps, tokens, projected money
```

The owner comes from `--user` or `PIPELINE_USER_ID`; the pipeline writes per-user rows and
refuses to guess whose they are.

## The steps

| Step | Role | In → out | Idempotent because |
|---|---|---|---|
| 1 | — | card or text → `sources` | a card already ingested is found by `meta.card_id` |
| 2 | `plan` | source → tree of topics | the plan is parked on `sources.meta` |
| 3 | `reuse` | plan → `topics` + `part_of` edges | title match, then cosine, then the judge |
| 4 | `split` | topic text → `passages` | a topic that has passages has been split |
| 5 | `facts` | passage → `facts` (+`fact_topics`) | the passage's facts, or the run log |
| 6 | `cards` | facts → `cards` (`kind='atomic'`) | a fact's card, archived or not, or the log |
| 7 | `synthesis` | topic → synthesis card + `card_points` | the topic's synthesis card |
| 8 | `critic` | cards + their passage → fixes, archivals | the run log |

Step 9 (`link`: the topic graph's `related` edges and bridge cards) is stage 4 and not
here yet. Nesting from step 3 is already written as `part_of` edges.

## Two properties worth knowing

**Resumability comes from the data, not a bookmark.** Each step first asks whether its
output already exists, so a run can stop anywhere — an unanswered request, a crash, a
spent quota — and the same command picks it up. Three steps have no row to look at and
use the `jobs` log instead: the critic (it edits cards rather than creating them), the
facts step for a passage whose every statement turned out to be a duplicate, and the
cards step for a fact it deliberately declined to card. All three were found by the first
real run, each re-asking an expensive step on every pass.

**A stop is not a failure.** Under the handoff provider a step raises `AnswerPending`;
the run catches that per item and continues with its siblings, so one pass produces every
request that is currently answerable. A handoff run therefore takes as many rounds as the
pipeline is deep, not as wide as it is — six rounds for the measured run, whatever the
number of passages.

## Deduplication is two-tier

Everywhere a topic or a fact might already exist, the embedder decides the easy cases by
cosine distance and the LLM judge is asked only about the band between the thresholds:

```
similarity ≥ 0.92  →  the same thing, reused          (SIMILARITY_REUSE)
0.80 … 0.92        →  ask the judge                   (SIMILARITY_GREY)
< 0.80             →  different, nothing asked
```

A reused fact *gains* the new topic rather than being copied, and that shared membership
is the overlap signal the topic graph is later built from. Thresholds are a measurement,
not a conviction — see the stage-2 verdict in [REWORK.md](REWORK.md).

> **With `EMBEDDINGS_PROVIDER=hash` only exact duplicates merge.** The hash embedder has
> no semantics, so the judge is never reached and near-duplicates survive. Fine for tests,
> useless for a real measurement: install the real one with `uv sync --extra embeddings`.

## Running it on the handoff provider

No API key, no quota: each request is written to a file and answered by whoever is driving
the run. See [ai.md](ai.md#handoff--the-pipeline-without-an-api) for the mechanics.

```bash
export LLM_PROVIDER=handoff PIPELINE_USER_ID=<owner>
uv run python -m pipeline run <source-id>     # writes requests, names them, exits 2
# answer each file it names, in var/llm/answers/
uv run python -m pipeline run <source-id>     # continues; repeat until it exits 0
```

`run` is authoritative about what is waiting. `pending` lists the queue directory, which
also holds **abandoned** requests: ids are content-addressed, so editing a prompt leaves
the old request behind forever. That is the cost of a cache that never answers a changed
question from a stale answer.

`cost` prices the queue on disk — the whole run, not one process — because a resumed run
makes almost no calls: every step returns early from its own guard.

## Prompts

`pipeline/prompts.py`, one function per role, text only. Kept apart from the code that
runs them because they *are* the pipeline's quality: when a run comes back badly, this is
the file that changes, and a prompt diff should be readable next to the run it fixed.

They are written in English although the material and the cards are Russian: instruction
following is more reliable in English across the models this may run on, so every prompt
states the language rule explicitly rather than relying on the model to mirror its source.

The atomicity rules the `cards` and `critic` prompts enforce come from
[REWORK.md § 6.1](REWORK.md) — if the two disagree, the journal wins.

## Schemas

`pipeline/schemas.py` is the real specification: the provider enforces it, so a step
cannot quietly answer prose or drop a field. Steps that work on a list — the facts of a
passage, the cards of a topic — are given a numbered list and answer **by index**, so the
model never invents a database id and a bad index is caught instead of binding a card to
the wrong fact.

## Tests

`uv run python tests/test_pipeline.py` (needs Postgres, targets a `*_test` database).
A stub provider returns canned answers per role, so what is tested is the mechanics:
the chain lands in the database with its bindings, `parent` becomes an edge, a second run
changes nothing, a withheld answer stops that branch and only that branch, both tiers of
deduplication, and the critic's three outcomes — passed, reworded, archived (never
deleted: an archived card keeps whatever history it has).

Output quality is not testable there. That is what a real run and the stage-2 verdict in
[REWORK.md](REWORK.md) are for.
