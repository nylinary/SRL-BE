# Data Model

PostgreSQL via SQLModel. The schema is owned by **Alembic** (see
[Migrations](#migrations--alembic)) — nothing is created at boot. All content, scheduling
and knowledge tables carry `user_id` and every query is scoped to it.

Two layers:

- **the study layer** (`gitbook/models.py`) — users, cards, reading, FSRS state. This is
  what shipped before the rework.
- **the knowledge layer** (`gitbook/knowledge.py`) — sources, topics and their graph,
  passages, facts, checklist points, jobs. Added by the rework; the *why* of each table
  is in `docs/REWORK.md`.

## Study layer (`gitbook/models.py`)

### `users`
| Column | Type | Notes |
|--------|------|-------|
| `id` | str (PK) | uuid hex |
| `email` | str? | indexed; stored **canonical** (see auth docs); may be null if a provider returns none |
| `name`, `avatar_url` | str | profile display |
| `provider` | str | last provider used, or `"password"` |
| `password_hash` | str? | set only for email/password accounts (bcrypt) |
| `is_admin` | bool | recomputed from `ADMIN_EMAILS` each login |
| `created_at`, `last_login` | float | epoch seconds |

### `oauth_accounts`
Links a social identity to a user, so one user can attach several providers.
`(provider, subject)` is the lookup key. Columns: `id` (PK), `provider`, `subject`,
`user_id`, `created_at`.

### `cards`
The authored content. `question`/`answer` are **ProseMirror/TipTap JSON** documents
(JSONB). Columns: `id` (PK, uuid), **`user_id`** (indexed), `question`, `answer`,
`theme` (indexed), `subtheme`, `tags` (JSONB), `position`, `created_at` (indexed),
`updated_at` (indexed), `source_extract_id` (indexed, nullable) — the
`reading_items` extract a card was made from, or `NULL` if authored directly.

Rework columns, all indexed:

| Column | Notes |
|--------|-------|
| `kind` | `atomic` \| `list` \| `synthesis` \| `bridge` \| `toc` \| `legacy`. A `list` card (Р27) asks for a list of detail facts at once; its items are `card_points` rows bound to those facts, it has no `fact_id`. Default **`legacy`**: every card written before the rework is legacy. A legacy card is *material*, not a card to study — the pipeline reads its text into `sources` and the card is archived, keeping nothing of its review history (REWORK.md Р28). A synthesis card belongs to a **topic**, never to the legacy card the topic came from: one legacy card commonly becomes several topics |
| `topic_id` | set on `synthesis`/`toc` cards — the topic the card covers |
| `fact_id` | set on `atomic` cards — the single fact the card asks about |
| `edge_id` | set on `bridge` cards — the `topic_edges` link the card was built from |
| `unlocked_at` | epoch, nullable, read **per kind** (Р38): on `atomic`/`legacy` cards `NULL` = available now; on `synthesis`/`toc` (and `bridge`) cards `NULL` = **locked**, stamped the moment the card opens and never cleared — see [spaced-repetition.md](spaced-repetition.md#synthesis-cards-the-checklist) |
| `archived` | superseded cards are archived, never deleted — their review history is training data for the optimizer |

Exactly one of `topic_id`/`fact_id`/`edge_id` is set, depending on `kind`. These are plain
indexed columns, not foreign keys, so that rebuilding the knowledge layer cannot cascade
into a card the owner has history on.

### `reading_items`
Incremental-reading library: a per-user self-referential tree of documents and extracts
(`reading.py`). A **document** (`kind="document"`, `parent_id=NULL`) holds imported TXT/PDF
text; an **extract** (`kind="extract"`) is a selection lifted from its parent and nests
arbitrarily. Columns: `id` (PK, uuid), **`user_id`** (indexed), `parent_id` (indexed,
nullable), `kind`, `title`, `content` (`TEXT`), `source_kind` (`'text'`/`'pdf'`, documents
only), `position` (indexed, sort key), `created_at`, `updated_at`. Deleting an item removes
its whole subtree. See `docs/reading.md`.

### `reading_blobs`
The original bytes of an uploaded PDF, so the client can render the document as-is (rather
than showing server-extracted text). Kept in a **separate table** — not a column on
`reading_items` — so the tree/content queries never haul megabytes of binary. Columns:
`item_id` (PK = the document's id), `data` (`BYTEA`). One row per PDF document; deleted
together with its item.

### `progress`
One row per card = its FSRS scheduling state. `question_id` (PK) = the card id.
`card_json` is the serialised `fsrs.Card`; `due`/`state` are denormalised for the picker;
`reps`/`rating_sum`/`last_rating` back the stats aggregates. Plus **`user_id`** and cached
`theme/subtheme/section/question_text`.

### `reviews`
Append-only grade log: `id` (PK), **`user_id`**, `question_id`, `rating` (1–4),
`reviewed_at`, `source` (indexed, default `direct`), `due_after` and `stability_after`
(the card's due epoch and FSRS stability right after this grade, so a card's history shows
the interval every grade set; NULL on rows older than revision `7c2e4f1a9b30`). Feeds
stats and the optimizer.

`source` is `direct` | `from_synthesis` | `from_probe`. The optimizer must be able to drop
grades the owner did not give directly: a rating derived from a synthesis checklist, or
from the probe shown after a structural miss, is not an independent recall event. All
pre-rework grades are `direct`, which is true — every one of them was given by hand.

### `fsrs_params`
Trained weight sets, newest-per-user wins: `id` (PK), **`user_id`**, `weights` (JSONB, 21
floats), `desired_retention`, `review_count`, `trained_at`.

## Knowledge layer (`gitbook/knowledge.py`)

The pipeline's output chain is `sources` → `topics` → `passages` → `facts`. FSRS schedules
cards, but what a card is *about* is a **fact**, and a fact can belong to several topics —
which is how overlap between topics is recorded rather than guessed.

| Table | Columns | Meaning |
|---|---|---|
| `sources` | `id` (PK), **`user_id`**, `kind` (`upload`/`text`/`pdf`/`legacy_card`), `title`, `text` (`TEXT`), `meta` (JSONB), `created_at` | the raw material a topic tree was built from |
| `topics` | `id` (PK), **`user_id`**, `title` (indexed), `scope` (`TEXT`), `description` (`TEXT`), `language`, `embedding` (`vector(384)`), `depth_status` (`open`/`saturated`/`leaf`), `visibility`, `source_id`, `position`, `created_at`, `updated_at` | a node of the topic graph |
| `topic_edges` | `id` (PK), **`user_id`**, `from_topic_id`, `to_topic_id`, `kind` (`part_of`/`related`/`prerequisite`), `weight` (`REAL`, indexed), `signals` (JSONB), `created_at` | a weighted link; `(from, to, kind)` is unique (`uq_topic_edges_pair`). A `related` edge is symmetric and stored once, the smaller id as `from`; its `signals` are `{shared, shared_facts, cosine, llm, reason, weights}` (pipeline step 9) |
| `passages` | `id` (PK), **`user_id`**, `topic_id`, `position`, `text` (`TEXT`), `source_id`, `source_span` (JSONB), `created_at` | a meaningful chunk of a topic's text — what facts are extracted from |
| `facts` | `id` (PK), **`user_id`**, `statement` (`TEXT`), `passage_id`, `embedding` (`vector(384)`), `importance` (`core`/`detail`), `created_at` | one atomic statement — the unit of memory |
| `fact_topics` | `fact_id`, `topic_id` (composite PK) | a fact's membership in a topic; the same fact in two topics *is* the overlap |
| `card_points` | `id` (PK), `card_id`, `fact_id`, `label` (`TEXT`), `position`, `miss_streak`, `last_outcome` | one line bound to a fact: a point of a synthesis card's checklist, or an item of a `list` card (the streak fields are unused there) |
| `point_events` | `id` (PK), **`user_id`**, `card_id`, `point_id`, `outcome` (`good`/`weak`/`no_answer`/`no_structure`), `probe_passed`, `created_at` | append-only log of checklist grades — the evidence behind every derived card |
| `jobs` | `id` (PK), **`user_id`**, `kind`, `payload` (JSONB), `status`, `attempts`, `error`, `created_at`, `started_at`, `finished_at` | two kinds of row: a **step** of the pipeline (`plan`, `split`, `facts` …) — the run log the steps consult to resume — and a **run** (`kind='run'`, `payload.source_id`): the queue the jobs worker claims. See [pipeline.md](pipeline.md#running-it-from-the-api) |

**`scope`** (1–2 sentences: what belongs to the topic and what does not) is what keeps the
AI's later splits from drifting. **`description`** is one short sentence for the owner, shown
under the title (Р69; `''` = none). **`importance`** separates what must be known (`core`)
from what fills a topic in (`detail`), so a long tail of details cannot drag a topic's
progress down. **`probe_passed`** records what happened after a structural miss, when the
atom's own question is shown — that is what separates a structural gap from a knowledge gap.

### Foreign keys: belonging vs provenance

Unlike the study layer, these references are real foreign keys, and whether one cascades
is a deliberate choice:

- **`ON DELETE CASCADE`** where a row is meaningless without its parent: `passages.topic_id`,
  both columns of `fact_topics`, both endpoints of `topic_edges`, `card_points.card_id`,
  `card_points.fact_id`, both columns of `point_events`, and the three columns the rework
  added to `cards` — `topic_id`, `fact_id`, `edge_id`.
- **`ON DELETE SET NULL`** where the reference only records *where something came from*:
  `facts.passage_id`, `topics.source_id`, `passages.source_id`. Deleting an upload, or
  re-chunking a topic into new passages, must not delete the knowledge extracted from it —
  a fact already shared with another topic would vanish with it.

Two tables are deliberately left out of this (Р31 in `docs/REWORK.md`):
`progress.question_id` and `reviews.question_id` point at `cards.id` with **no** foreign
key, because history outliving its card is exactly what `restore_orphaned` recovers after
a `?replace=true` re-import (see "Dangling history" below). A pipeline re-run that deletes
cards therefore has to delete their scheduling state and grades itself — a cascade would
have made that automatic at the price of silently killing the recovery path.

`point_events` is the opposite case and does cascade (Р30): a checklist grade cannot be
read, counted or rendered once its card and point are gone, and what the FSRS optimiser
needs is in `reviews`, whose `source` column exists to tell derived grades apart there.

### Embeddings

`topics.embedding` and `facts.embedding` are pgvector columns of **384** dimensions, with
HNSW indexes (`ix_topics_embedding_hnsw`, `ix_facts_embedding_hnsw`) using
`vector_cosine_ops`. The dimension is part of the schema: switching to an embedding model
of a different width needs a migration, not a setting. See `docs/ai.md`.

### Repositories (`gitbook/knowledge_store.py`)

Same shape as `CardRepository`: the engine is held, a short-lived `Session` is opened per
call, and `user_id` comes first so a query cannot reach across owners.

| Repository | Beyond CRUD |
|---|---|
| `SourceRepository` | — |
| `TopicRepository` | `find_similar` (cosine nearest neighbours), `by_title`, `reuse_or_create` — title first, then embedding distance above `SIMILARITY_REUSE` (0.92) |
| `PassageRepository` | `bulk_create` (one commit for a topic's chunks, order preserved) |
| `FactRepository` | `find_similar`, `reuse_or_create` (a reused fact *gains* the new topic — that is how an overlap gets recorded), `attach_topics` (idempotent), `count_for_topic(importance=…)` |
| `GraphRepository` | `upsert_edge` (idempotent: recomputing the graph updates the weight in place), `parents`/`children`, `descendants` (breadth-first **with a visited set** — `part_of` is author-supplied and may be cyclic), `shared_fact_counts` |

`SIMILARITY_REUSE` is deliberately high: a false merge silently loses knowledge, a false
split only costs a duplicate card the owner can merge. It is tuned by measurement in
stage 2 of the rework.

## Per-user scoping

- `content.py::CardRepository` — every method takes `user_id`; `get/update/delete` also
  verify ownership and return `None`/`False` cross-user. `created_since(user_id, epoch)`
  backs the daily limit.
- `gitbook/store.py::ReviewStore` — every read/write is filtered by `user_id`. Schedulers
  are built from *that user's* latest `fsrs_params` and cached per user; `save_weights`
  invalidates the cache so new weights apply with no restart.
- `gitbook/optimizer.py::OptimizerService` — `status(user_id)` / `run(user_id)`.
- `gitbook/knowledge_store.py` — every repository method takes `user_id` first; reads,
  similarity searches and deletes all filter by it, and `tests/test_knowledge.py` proves
  another owner's rows are invisible rather than merely unlisted.

A user therefore never sees another user's cards, schedule, history, or weights.

## Migrations — Alembic

The schema is owned by **Alembic** (`alembic.ini`, `migrations/`). `make_engine()` creates
nothing: it hands back a pooled engine and nothing else. Migrations run on deploy, before
the app starts (the service's start command, `.railway/railway.ts` → `alembic upgrade head && uvicorn …`).

The URL comes from the environment — `ALEMBIC_DATABASE_URL`, else `DATABASE_URL` — never
from `alembic.ini`, which deliberately holds no URL. In-process callers (tests, scripts)
pass it through `gitbook/migrate.py` instead.

```bash
uv run alembic upgrade head                     # apply
uv run alembic revision --autogenerate -m "…"   # new revision from the models
uv run alembic check                            # do models and database agree?
uv run alembic current -v                       # where is this database?
```

| Revision | What it does |
|---|---|
| `b27a05841501` | **baseline** — the schema as deployed before the rework, so a fresh database can be built from migrations alone |
| `03ad3972cb8c` | `CREATE EXTENSION IF NOT EXISTS vector` (pgvector, for topic/fact embeddings) |
| `bc895e25f524` | adds `ix_cards_source_extract_id`, which the old hand-written migration list never created — found by `alembic check` against a copy of prod |
| `80606cda3394` | the **knowledge layer**: the nine tables above, the new columns on `cards`/`reviews`, and the HNSW indexes |

**Databases that predate Alembic are stamped, not upgraded.** Prod and dev already carried
the baseline schema, so they were marked as being at it:

```bash
uv run alembic stamp b27a05841501     # or gitbook.migrate.stamp_baseline(url)
```

Running `upgrade` on such a database instead would fail on the first `CREATE TABLE`.

Before Alembic, `make_engine` ran `create_all` plus a hand-written list of
`ADD COLUMN IF NOT EXISTS` statements (`models._MIGRATIONS`) on every boot. That list is
gone; its end state is exactly what the baseline revision creates.

> **Adding a column?** Add the field to the model, then
> `uv run alembic revision --autogenerate -m "…"`, read the generated file (autogenerate
> is a draft, not an oracle), and commit it with the model change.

Two things autogenerate gets wrong here, both already hit once:

- a `NOT NULL` column added to `cards` or `reviews` needs a **`server_default`**, or the
  migration fails on the rows already there;
- it renders the `vector` type but not its import, and knows nothing about HNSW
  parameters or operator classes — those indexes are written by hand and declared on the
  model too, so `alembic check` stays quiet. `migrations/script.py.mako` carries the
  `pgvector` and `sqlmodel` imports for every new revision.

## Orphan rows & claiming

When the app first migrated from single-user, existing `cards/progress/reviews/
fsrs_params` had no owner, so they get `user_id = ''` ("orphans"). They belong to nobody
until claimed:

- `UserRepository.claim_orphans(user_id)` sets `user_id` on all empty-owner rows to that
  user and returns per-table counts.
- It runs **automatically** whenever an admin logs in (`main._session_for`), and is also
  exposed as `POST /api/admin/claim-orphans` for a manual re-run. Idempotent.

**Dangling history (removed from source).** A `progress` row whose `question_id` no longer
matches any card shows as "removed from source" in stats. This happens when cards are
wiped and re-created (e.g. a `?replace=true` re-import) — history keyed by the old ids is
left behind. `CardRepository.restore_orphaned(user_id)` (endpoint
`POST /api/admin/restore-orphaned`, and a button on the stats screen) rebuilds a card for
each such row **reusing the old `question_id`** so the history reconnects. It's additive
(never edits existing cards) and skips history whose question text already exists as a
card. Answers can't be recovered — only the question text survived — so restored cards
start empty.
