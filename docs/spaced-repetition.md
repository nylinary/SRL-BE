# Spaced Repetition (FSRS)

> What the user sees, screen by screen and in plain words, is in [logic.md](logic.md)
> (Russian). This page is the mechanics for developers; keep both in step.

Scheduling is handled by **py-fsrs** (FSRS-6). A *review* is recorded **only** when the
user grades themselves Again/Hard/Good/Easy (1–4) — merely viewing a card records nothing,
so the schedule reflects real recall attempts.

## How it works

- Each card maps to one `fsrs.Card`, persisted as `progress.card_json` (the DSR state:
  difficulty, stability, due date).
- Grading calls `scheduler.review_card(...)`, which updates that state and picks the next
  due time; the review is appended to `reviews`.
- The **preview** intervals under each grade button come from a fuzz-free scheduler so the
  "+10 min / +8 d" hints match what actually happens.

## Atoms: which card comes next

The rework splits a big card into **atoms** — one fact, one short answer — and FSRS
schedules each atom as an ordinary card. FSRS decides *when* an atom is due; *which* atom
the owner sees next is the job of `gitbook/study.py` (`POST /api/study/next`), following
[REWORK.md § 6.4](REWORK.md):

1. **Due first**, oldest due first. Reviews are never held back by the daily limit —
   postponing a due card is exactly what breaks FSRS.
2. **Then new atoms, towards a daily goal** — the owner's `users.daily_new_goal`, else
   `DAILY_NEW_ATOMS` (10). It is a goal, not a cap (Р48): past it new atoms keep coming
   and the app shows "12 of 10". "A day" is the owner's calendar day: the client sends
   its UTC offset. An atom counts as introduced on the day of its first grade.
3. **Which new atom.** In a session over everything (home's "Start") the topic is
   **drawn from one common pool** (Р49): every topic not started yet counts 1 (it means
   reading its text and its first atom), every new atom of a started topic counts 1. With
   7 new atoms in the one open topic and 29 unopened topics, a new topic comes 29 times in
   36; each opened topic adds its atoms, so practice takes over as topics open. A drawn
   started topic gives its next atom in teaching order. The draw is seeded by the day's progress, so the same state gives the same card (home's
   "next topic" is what "Start" opens). Inside the drawn root, and in a session scoped to
   one topic, **teaching order:** a topic already started before a fresh one, then
   topic position, then passage order inside the topic, then card order. A topic whose
   `prerequisite` topic still has new atoms waits (Р32: an edge `from → to` of kind
   `prerequisite` means *from* needs *to*, the same reading as `part_of`). If every
   candidate is blocked — a cycle, or a scope that cut the prerequisite away — the block
   is lifted rather than stalling the session.
4. **Siblings are spread:** the atom just graded and the next one are not from the same
   passage when anything else is available (Anki's "bury siblings": the second card
   would be answered from the first one's afterglow).
5. **Learn ahead:** with nothing due and no new atom left at all, a card due within
   `LEARN_AHEAD_MINUTES` (20) is shown now instead of making the owner wait out a
   ten-minute learning step.
6. **The text before the atoms:** the first atom of a topic nobody has started comes with
   the topic's passages (`intro`) — "read this in two minutes" — so the atoms land on an
   explanation rather than out of nowhere.

A topic's session is this same order over the topic and everything beneath it (Р70): its due
cards, then its new ones. `mode: "review"` / `"learn"` (Р52) still cut it to one half; the app
stopped sending it on 31.12. Cards are the same ones, so a review done in a topic also leaves
the common queue.

Only `kind='atomic'` and `kind='list'` (Р27: a list of details asked at once, taught after the topic's atoms), unarchived, unlocked cards are in this pool. The old picker
(`POST /api/questions/random`) keeps serving the **legacy** cards only, so the old screen
neither leaks atoms nor schedules archived cards.

Open **synthesis** and **table-of-contents** cards are in the pool too. They are never
"new": a synthesis card is due from the moment it opens, a toc card from the moment it is
made, and FSRS schedules both from their first grade on — so they come through the due
queue and do not count towards the daily goal of new atoms. Open bridge cards join the
same way.

## Synthesis cards: the checklist

`gitbook/synthesis.py`, [REWORK.md § 6.2](REWORK.md). A synthesis card asks for a whole
topic and is graded **point by point**, one of four outcomes per point of its checklist:

| Outcome | What happens to the point's atoms | Adds to the synthesis score |
|---|---|---|
| `good` — told it well | nothing | 1 |
| `weak` — told it badly | `Hard`, `source=from_synthesis` | 0.5 |
| `no_answer` — knew the point, not the answer | not now: the same **probe** as `no_structure` (Р50). Answered → nothing; not answered → `Again`, `source=from_probe` | 0 |
| `no_structure` — forgot the point exists | not now: the atom's own question is shown as a **probe**. Answered → nothing; not answered → `Again`, `source=from_probe` | 0, and the point's `miss_streak` + 1 |

- A point's atoms are **every** live atomic card of its fact; a derived grade goes to all
  of them (Р36).
- The synthesis card's own grade: `score = (good + 0.5·weak) / points`. A full score is
  `Good` (`Easy` if the owner says so); misses (`no_answer` + `no_structure`) above
  `SYNTHESIS_AGAIN_SHARE` (0.3) of the points are `Again`; anything else `Hard`. It is
  recorded as a `direct` grade. A synthesis card cannot be graded 1–4 directly
  (`POST /api/reviews` answers `409`).
- Recalled points are **not** written to their atoms as `Good`: one big card would pump
  a dozen atoms' intervals and teach the optimizer a process that did not happen.
- A point whose fact has **no** live atom (Р24, Р37) counts for the score, reaches no
  atom and shows no probe; its streak still counts.

**When it opens.** At least `SYNTHESIS_UNLOCK_SHARE` (0.8) of the points that have atoms
are learnt — every live atom of the fact in FSRS `Review` with stability of at least
`SYNTHESIS_UNLOCK_STABILITY` (3) days — and every subtopic's synthesis card is passed
(in `Review`). Points without atoms are left out of the share; a card none of whose
points has an atom opens at once, being the only card that teaches those facts (Р37).
Opening stamps `cards.unlocked_at`, and an open card never locks again: when its atoms
lapse it is simply graded worse (Р38).

**The table-of-contents card.** When a point is forgotten-to-exist `TOC_MISS_STREAK` (3)
times running, the gap is the topic's structure, not one fact. A `kind='toc'` card
"Name the N aspects of X" is made from the checklist labels (no LLM), opens at once and
lives under FSRS on its own; the topic's streaks start over. One per topic: a later
streak refreshes its list and keeps its history.

**Open question for the optimizer.** Derived grades (`from_synthesis`, `from_probe`) are
in `reviews` with their source and the optimizer currently trains on them like any
other. They are real recall evidence about the atom, but given in a different setting;
whether to drop them is decided when there is enough data to compare (REWORK.md § 11f).

## Bridge cards

`gitbook/graph.py`, [REWORK.md § 6.3](REWORK.md). Pipeline step 9 writes one or two
`kind='bridge'` cards on each strong `related` edge between two topics
([pipeline.md](pipeline.md#step-9-linking-topics-63)) — questions that need both topics.
A bridge is **locked** until both of its topics are *started*: at least one atom or list
card of each, or of a subtopic beneath it, has been graded. A question connecting two
things is unanswerable before either has been learnt. Opening stamps `unlocked_at` once
and for good, like a synthesis card (Р38). From then on it is graded 1–4 like an atom,
comes through the due queue from the moment it opened (never under the new-atom limit),
and a session scoped to a topic includes the bridges of that topic **and** of the topic
on the other end.

## Topic progress

One number per topic, for the map and the topic page: the weighted mean of the current
FSRS **retrievability** (predicted recall right now) of the facts of the topic and of
every topic beneath it (`part_of`, with a visited set against cycles).

- A fact's recall is the mean over its live learnable cards — atoms, and list cards for
  each of their items; a card never graded counts 0, and so does a card still in
  Learning or Relearning (FSRS puts R at ~100 % right after any grade, "Again" included,
  so a card just failed would otherwise read as remembered). A fact is known only when
  every card teaching it is.
- `core` facts weigh 2, `detail` facts 1.
- A fact with **no** live card is left out (Р41): nothing could raise it, and counting
  it would cap the topic below 100 % for good. A topic with nothing taught yet has no
  progress (`null`), not 0 %.
- Computed on the fly and cached for `PROGRESS_CACHE_SECONDS` (60). Nothing is stored,
  so progress falls by itself when nothing is reviewed, and a new topic that reuses
  learnt facts does not start from zero.

- The same rule run over the past is the map's timeline (`GraphService.history`,
  `gitbook/history.py`): every card's FSRS states are replayed from `reviews`, the progress
  is worked out at 121–241 moments. Described in full in [logic.md](logic.md), section 10.

## Per-user weights

FSRS has 21 model **weights**. Each user has their own:

- Built from that user's newest `fsrs_params` row, else `FSRS_PARAMETERS` from the env,
  else the library defaults.
- Cached in-process per user (`ReviewStore._schedulers`) and rebuilt lazily after training
  — no restart needed (`save_weights` invalidates the cache).

## The optimizer (Settings tab → "Optimize")

`OptimizerService` (per user):

- `status(user_id)` reports the review count, the count of **effective** reviews (non-same-
  day, Review-state — the only ones training learns from), the readiness gate
  (`REQUIRED_EFFECTIVE_REVIEWS = 512`), and the current weight source.
- `run(user_id)` fits new weights from the user's review log, refuses if a fit would be a
  no-op (so a premature click can't overwrite good weights with defaults), persists them,
  and applies them live.

The optimizer needs the `fsrs[optimizer]` extra (torch/numpy/pandas/tqdm). It's installed
in production via `uv sync --extra optimizer`. Without it, `status` still works but `run`
returns `501`. On Linux, torch is pinned to the CPU-only wheel (see `pyproject.toml`).

## Relevant env

`FSRS_RETENTION` (target recall probability, 0.8–0.97) · `FSRS_MAX_INTERVAL` ·
`FSRS_ENABLE_FUZZ` · `FSRS_PARAMETERS` (optional starting weights; a trained per-user set
takes precedence) · `DAILY_NEW_ATOMS` · `LEARN_AHEAD_MINUTES` · `SYNTHESIS_UNLOCK_SHARE` ·
`SYNTHESIS_UNLOCK_STABILITY` · `SYNTHESIS_AGAIN_SHARE` · `TOC_MISS_STREAK` ·
`PROGRESS_CACHE_SECONDS`. The graph's own (`LINK_*`, `BRIDGE_MIN_WEIGHT`,
`GRAPH_MIN_WEIGHT`) are in [deployment.md](deployment.md#topic-graph-optional).
