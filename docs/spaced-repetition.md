# Spaced Repetition (FSRS)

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
2. **Then new atoms, at most `DAILY_NEW_ATOMS` (20) a day.** "A day" is the owner's
   calendar day: the client sends its UTC offset. An atom counts as introduced on the
   day of its first grade.
3. **New atoms in teaching order:** a topic already started before a fresh one, then
   topic position, then passage order inside the topic, then card order. A topic whose
   `prerequisite` topic still has new atoms waits (Р32: an edge `from → to` of kind
   `prerequisite` means *from* needs *to*, the same reading as `part_of`). If every
   candidate is blocked — a cycle, or a scope that cut the prerequisite away — the block
   is lifted rather than stalling the session.
4. **Siblings are spread:** the atom just graded and the next one are not from the same
   passage when anything else is available (Anki's "bury siblings": the second card
   would be answered from the first one's afterglow).
5. **Learn ahead:** with nothing due and no new atom left today, a card due within
   `LEARN_AHEAD_MINUTES` (20) is shown now instead of making the owner wait out a
   ten-minute learning step.
6. **The text before the atoms:** the first atom of a topic nobody has started comes with
   the topic's passages (`intro`) — "read this in two minutes" — so the atoms land on an
   explanation rather than out of nowhere.

Only `kind='atomic'`, unarchived, unlocked cards are in this pool. The old picker
(`POST /api/questions/random`) keeps serving the **legacy** cards only, so the old screen
neither leaks atoms past the daily limit nor schedules archived cards.

Synthesis, bridge and table-of-contents cards join the pool in stages 4–5 through their
own unlock rules; the checklist grading of a synthesis card writes derived grades into
atoms with `reviews.source` = `from_synthesis` / `from_probe`, which the optimizer must
be able to leave out.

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
takes precedence) · `DAILY_NEW_ATOMS` · `LEARN_AHEAD_MINUTES`. See [deployment.md](deployment.md).
