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
uv run python -m pipeline reembed                 # recompute vectors after a model change
uv run python -m pipeline neighbours [--min 0.7]  # closest fact pairs and their band
uv run python -m pipeline worker [--once]         # process runs queued through the API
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
| 7b | `lists` | the topic's uncarded `detail` facts → `cards` (`kind='list'`) + items | a list card of the topic, or the log; waits for every passage's facts and cards |
| 8b | `dedupe` | every live atom of the source → archivals, fact merges | the run log; runs once, after everything else |
| 9 | `link` | the source's topics × every topic → `related` edges with weights | edges are upserted; the run log; runs after 8b |
| 9 | `bridge` | a strong edge → 1–2 `cards` (`kind='bridge'`, `edge_id`) | a card on the edge, or the log |

Nesting from step 3 is written as `part_of` edges; step 9 adds the `related` ones.

Step 4 divides the text, it does not condense it: the passages are all the learner reads, and
steps 5, 6 and 8 see only them, never the source (Р99). Dense text gets more passages.

Step 4 rejects a passage that ends on an announcement (its last line ends with a colon, as in
"Есть два (три) способа:") — the list or code it announces was left out. The split is
asked once more with the problem named; if the second answer repeats it, such a passage
is joined with the next one. A last passage that still dangles is kept as it is.

## Running it from the API

The CLI is for judging output; the app runs the same `run_source` in the background.
`POST /api/sources/{id}/runs` only **queues** a run — a `jobs` row of kind `run` — and the
**jobs worker** (`pipeline/worker.py`) takes it from there. The worker is a daemon thread
in the web process (Р7; `JOBS_WORKER=0` turns it off) or its own process
(`python -m pipeline worker`); runs are claimed with `FOR UPDATE SKIP LOCKED`, so any
number of workers can poll one table. The client polls `GET /api/runs/{id}`.

```
pending ─claim─▶ running ─one pass─▶ done      nothing waits, nothing failed
   ▲                              ├─▶ waiting   handoff requests unanswered
   │                              └─▶ failed    a step's LlmError, or a crash
   └──── an awaited answer appears / POST /api/runs/{id}/retry ────┘
```

- **One active run per source** (per topic, on request). Two passes at once would race each other's "does my
  output exist yet?" guards; queuing again returns the active run instead.
- **A waiting run advances by itself.** It stores the request stems it waits on
  (`payload.waiting_on`); on every tick the worker asks the handoff provider whether any
  of them has an answer, and if so puts the run back in the queue. Answering files is the
  whole of the driver's job — nobody re-runs anything — and an abandoned run costs no
  passes, unlike re-running on a timer.
- **A crash is not lost.** A run left `running` longer than `JOB_STALE_SECONDS` is
  claimed again; every step resumes from its own output, so a second pass redoes nothing.
  `attempts` counts passes.
- **What a pass did** is in `payload.last_pass`: steps run and skipped, errors, how many
  answers it waits on, calls and (projected) money — in all and per role (`roles`), and how
  many cards the critic kept, fixed and archived (`critic`).

The step rows and the run rows share `jobs` but never a `kind`, so the steps' resume
checks (`JobRepository.has_done`) cannot mistake one for the other.

> The CLI `run` does not go through the queue. Running it on a source the worker is
> processing at the same moment is the race the one-run rule prevents — don't.

## On request: one topic at a time (Р90)

`pipeline/on_demand.py`. What the phone app does since 1.1.2027; the rules as the learner sees
them are in [logic.md](logic.md) § 8. A run with a `stage` does one piece:

| `payload.stage` | Steps | Output |
|---|---|---|
| `plan` | `outline` | `sources.meta.plan`: topics in two levels, each with `spans` (places in the text); no `topics` rows |
| `text` + `item` | `item` (the topic and its parent, `sources.meta.built`), `split` over the item's spans | the topic, its passages |
| `cards` + `item` | `facts`, `cards`, `critic`, `synthesis`, `lists`, `dedupe`, `link`, `bridge`, all for this topic | its cards and edges |

- `item` is the topic's index in `meta.plan.topics`. `meta.on_demand` marks such a source; it
  cannot be run whole, and a source already run whole cannot be planned.
- **One active run per source and item.** Creating topics is serialised per owner with an
  advisory lock, so two items asked for together share one parent.
- **Two lanes.** The worker has two threads: one takes any run, the other only `plan` and
  `text`, so a topic's cards (minutes) never hold up another topic's text.
- `dedupe` and `link` are logged per `topic_id` here, per `source_id` in a whole run. `dedupe`
  never archives a card that has been answered. A bridge to a topic without facts waits for
  that topic's own cards.
- `outline` is streamed (up to 64 000 output tokens) and its source is not written to the
  prompt cache: nothing re-reads it.

## Lists with code inside

A code block (or paragraph, or sub-list) that belongs to a list item is written indented
under the item, and numbering goes on after it; `LANGUAGE_RULE` asks every role for that.
When the text comes unindented anyway, `content.markdown_to_doc` puts the block back: if the
next numbered list starts exactly where the previous one stopped (2, code, 3), everything
between them joins the previous list's last item. A list that starts over from 1 stays
separate, and a list that starts at another number keeps it as `attrs.start`.

Bold is repaired the same way: `**text **` (GitBook's habit) becomes `**text** `, because
Markdown shows the asterisks when a space sits inside the markers.

## Tables

`content.markdown_to_doc` reads pipe tables (since 28.12, Р60) in topic texts and in cards, also
inside list items and quotes. The rule is our own, not mistune's `table` plugin: that one turns
the whole table back into raw text when a row has a cell too many or too few, and keeps the
backslash of a pipe escaped inside code. What counts as a table, with the edge cases, is in
[logic.md](logic.md) § 4. `doc_to_markdown` writes the same table back with pipes escaped and
line breaks as `<br>`, so a table survives the trip into a prompt and back. The prompts do not
ask for tables; when a model writes one, it shows as a table.

## Step 7b: lists of details (Р27)

Step 6 declines, on purpose, to card a fact that is one item of a list — "what does
`wraps` do with `__qualname__`?" has the same answer as four neighbours. Such facts used
to fall through every crack: no atom, and not a checklist point either (points are core
facts). Step 7b shows the `lists` role a topic's `detail` facts that have **no card at
all**, plus the facts that do, and gets back one card per list (`kind='list'`, graded
1–4 like an atom, taught after the topic's atoms). Its items are `card_points` rows bound
to their facts, which is how the topic page knows which facts a list card teaches.

The list is often the remainder of a longer one whose other items already are atoms, so
the question has to say so to stay true: on the owner's `wraps` card it is "which
**three** attributes, besides `__name__` and `__doc__`, does wraps copy?" — not "name
the three attributes", which would be false (it copies five). That rule came from the
first real run (REWORK.md § 11g).

## Step 8b: duplicates across a material (Р23)

The critic sees the cards of one passage, so a duplicate across passages or topics is
invisible to it. Once **everything** of a source is done — nothing waiting, nothing
failed — step 8b shows the `dedupe` role every live atom of the source, grouped by
topic, and gets back groups of cards that test the same knowledge with one card to keep.
The rest are archived (never deleted).

If an archived card was the **only** live atom of its fact, the fact is merged into the
kept card's fact: the kept fact joins the old fact's topics, checklist points are
re-pointed to it **with their ids** (so their grades survive — the open question of
Р30), and the old fact leaves its topics and loses its vector, so no later
deduplication attaches new material to it. It stays as the provenance of its archived
card.

The scope is the source, not the topic, because the motivating case crossed topics.
Duplicates across sources are fact-level and step 5 catches those. The prompt errs
towards keeping: two cards about different subjects that share an answer are two facts.
On the owner's three cards the step found **no** duplicates (REWORK.md § 11f).

## Step 9: linking topics (§ 6.3)

Once the material is done (after 8b, whose fact merges change the shared-facts signal),
`link_topics` finds **candidate pairs** between the source's topics and every topic of
the owner: topics sharing a fact, and the `LINK_CANDIDATES` (5) nearest by vector at
cosine ≥ `LINK_MIN_COSINE` (0.45). Pairs already joined by `part_of` are left out — a
subtopic is related to its parent by construction. The `link` role (cheap tier) judges
**all** pairs in one call: `strong` (alternatives for one job, one built on the other,
easy to confuse), `weak` (same field) or `none`. The weight:

```
weight = LINK_WEIGHT_SHARED · jaccard(facts) + LINK_WEIGHT_EMBEDDING · cosine + LINK_WEIGHT_LLM · verdict
         (0.2)                                  (0.4)                            (0.4; strong 1, weak 0.5, none 0)
```

Every judged pair is stored, weak ones too, with its `signals` — the map filters by
weight, and a weight nobody can trace is one nobody can tune. The journal's first
weights were 0.4/0.3/0.3; on the owner's material the shared-facts signal is almost
always 0, which made a bridge arithmetically impossible, hence 0.2/0.4/0.4 (Р42, to be
re-measured at stage 7).

An edge at `BRIDGE_MIN_WEIGHT` (0.6) or above gets **bridge cards**: the `bridge` role
sees both topics' scopes and facts and the judge's reason, and writes one or two cards
that need both topics to answer (a contrast, when to choose which, how one uses the
other) — or none, if the facts give nothing honest. One step per edge, so one unanswered
bridge holds back no other. A bridge is created locked and opens when both topics are
started ([spaced-repetition.md](spaced-repetition.md#bridge-cards)).

On the owner's three cards (REWORK.md § 11h): 14 edges, five judged `strong`, two of
them above the cut, two bridge cards.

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
pipeline is deep, not as wide as it is — six rounds for the first measured run, whatever
the number of passages.

With one exception: step 7 waits for **all** of its topic's passages, not just for a
core fact to exist. A checklist is built in one shot and `write_synthesis` returns early
for good once the card is there, so a synthesis card written while a passage was still
unanswered would be short of points permanently, with nothing to say so. The re-run of
card 1 hit exactly that on two topics of five (REWORK.md § 11d). On a real API a pass
resolves everything at once and the case never arises.

## Deduplication is two-tier

Everywhere a topic or a fact might already exist, the embedder finds the candidates by
cosine distance and the LLM judge decides:

```
similarity ≥ 0.999  →  the same text, reused unasked   (SIMILARITY_REUSE)
0.65 … 0.999        →  ask the judge, closest first    (SIMILARITY_GREY)
< 0.65              →  different, nothing asked
```

**Nothing merges without being asked.** The top threshold is effectively "the same
string": five facts differing only in the identifier they name (`__name__`, `__module__`,
`__qualname__` …) score 0.87 to 0.98, because an embedding of a sentence barely carries
the identifier — which here is the whole content of the fact. Half of them sat above the
0.92 this used to be, and would have been merged with no call and no trace. Measured in
REWORK.md § 11b; on three real cards the judge cost 0.46% of the run.

The judge sees up to `JUDGE_CANDIDATES` (3) neighbours, closest first, and stops at the
first "yes": one is not enough, because two statements about the same mechanism can
out-score the real duplicate and a top-1 search would then ask about the wrong pair.

A reused fact *gains* the new topic rather than being copied, and that shared membership
is the overlap signal the topic graph is later built from.

**The floor is low on purpose.** Measured on the owner's own facts (REWORK.md § 11a) the
two populations overlap — the weakest true duplicate scored 0.68 and the strongest
deliberately-distinct pair 0.85 — so no threshold splits them and the only question is
which way to err. The judge is the cheap tier, so the floor sits *below* the weakest
duplicate and the judge decides.

Every statement of a passage is decided before any of them is written, and the
candidates include the passage's own earlier statements, not only stored facts. Both
halves came from runs. Asking as we write spends one round per statement under the
handoff provider and — far worse — commits the statements settled so far while the step
reports itself as waiting: the next pass sees rows for the passage, returns from its own
guard, and the rest are lost. And a statement's real duplicate is often a sibling in the
same batch (the five `wraps` attribute facts are each other's nearest neighbours), which
no stored fact knows about yet.

> **With `EMBEDDINGS_PROVIDER=hash` only exact duplicates merge.** The hash embedder has
> no semantics, so the judge is never reached and near-duplicates survive. Fine for tests,
> useless for a real measurement: install the real one with `uv sync --extra embeddings`.

> **After changing the model, re-embed:** `python -m pipeline reembed`. Then
> `python -m pipeline neighbours` prints the closest pairs with the band each falls in,
> which is how the thresholds are judged on real material instead of being assumed.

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

`uv run python tests/test_on_demand.py` and
`uv run python tests/test_pipeline.py` (need Postgres, targets a `*_test` database).
A stub provider returns canned answers per role, so what is tested is the mechanics:
the chain lands in the database with its bindings, `parent` becomes an edge, a second run
changes nothing, a withheld answer stops that branch and only that branch, both tiers of
deduplication, and the critic's three outcomes — passed, reworded, archived (never
deleted: an archived card keeps whatever history it has).

Output quality is not testable there. That is what a real run and the stage-2 verdict in
[REWORK.md](REWORK.md) are for.
