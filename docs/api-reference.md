# API Reference

Base URL is the deployment origin. **Auth** column: 🔓 public · 🔐 Bearer JWT required ·
👑 admin only. JSON everywhere unless noted.

## Auth

| Method | Path | Auth | Body / Query | Returns |
|--------|------|:---:|--------------|---------|
| GET | `/api/auth/providers` | 🔓 | — | `{providers: string[]}` (configured socials) |
| GET | `/api/auth/{provider}/login` | 🔓 | `redirect?` | 302 → provider. `redirect` (a `*.chromiumapp.org` URL, `srl://…`, or `exp://…` / `http://localhost…` in dev) makes the callback bounce the token to the Chrome extension or the mobile app instead of the web app |
| GET | `/api/auth/{provider}/callback` | 🔓 | `code, state` | 302 → `{FRONTEND_URL}/#/auth/callback?token=…` |
| POST | `/api/auth/register` | 🔓 | `{email, password, name?}` | `201 {token, user}` · `400` invalid · `409` taken |
| POST | `/api/auth/login` | 🔓 | `{email, password}` | `{token, user}` · `401` wrong creds |
| GET | `/api/auth/me` | 🔐 | — | `{id, email, name, avatar_url, provider, is_admin}` |

Logout is client-side (drop the token). There is no server session to revoke.

## Study

| Method | Path | Auth | Notes |
|--------|------|:---:|-------|
| GET | `/api/config` | 🔓 | Static: ratings, retention, algorithm |
| GET | `/api/index` | 🔐 | Theme/subtheme tree with counts for the filters |
| POST | `/api/questions/random` | 🔐 | Body `{theme?, subtheme?, answered_only, mode, exclude[]}`; picks the next card (FSRS order) among **legacy, unarchived** cards only — atoms have their own picker below. `404` if the pool is empty |
| POST | `/api/reviews` | 🔐 | Body `{question_id, rating:1–4}`; grades any card — a legacy card, an atom, a toc card — and advances FSRS (`reviews.source='direct'`). **`409`** for a synthesis card: it is graded through its checklist |
| GET | `/api/stats` | 🔐 | Per-card aggregates + `orphaned` flag |

## Cards

| Method | Path | Auth | Notes |
|--------|------|:---:|-------|
| GET | `/api/cards` | 🔐 | Query `theme?, subtheme?, search?, limit, offset` → `{cards, total}` |
| POST | `/api/cards` | 🔐 | Create. **`429`** if over `DAILY_CARD_LIMIT` in the last 24h |
| GET | `/api/cards/{id}` | 🔐 | Full card (raw ProseMirror docs). `404` if not yours |
| GET | `/api/cards/{id}/study` | 🔐 | Study-shaped view (rendered HTML + progress) for inline-edit refresh |
| PUT | `/api/cards/{id}` | 🔐 | Update (partial). `404` if not yours |
| DELETE | `/api/cards/{id}` | 🔐 | `204`. `404` if not yours |

`CardIn` = `{question, answer, theme, subtheme, tags[], position?}` where `question`/
`answer` are ProseMirror docs (`{type:"doc", content:[…]}`).

## Incremental reading

A per-user tree of documents/extracts; cards are minted from extracts. See `docs/reading.md`.

| Method | Path | Auth | Notes |
|--------|------|:---:|-------|
| GET | `/api/reading/tree` | 🔐 | Flat list of the caller's items (no heavy content) ordered by `position`; the client builds the tree → `{items:[…]}` |
| GET | `/api/reading/items/{id}` | 🔐 | One item with full `content`. `404` if not yours |
| GET | `/api/reading/items/{id}/file` | 🔐 | The original PDF bytes (`application/pdf`) for a document, for the client-side viewer. `404` if not yours or no blob |
| POST | `/api/reading/documents` | 🔐 | Create a document from pasted text `{title?, content}` → the new node |
| POST | `/api/reading/upload` | 🔐 | Multipart `file` (TXT/PDF, ≤20 MB); server extracts text → the new document. `400` unsupported/unreadable |
| POST | `/api/reading/items/{id}/extract` | 🔐 | Lift a selection into a child extract `{content, title?}`. `404` if parent not yours |
| PATCH | `/api/reading/items/{id}` | 🔐 | Update `{title?, content?}`. `404` if not yours |
| DELETE | `/api/reading/items/{id}` | 🔐 | Delete the item **and its whole subtree** → `{deleted:n}`. `404` if not yours |
| POST | `/api/reading/items/{id}/card` | 🔐 | Make a card from the extract `{question, answer?, theme?, subtheme?, tags?}`. `question`/`answer` are ProseMirror docs (plain strings also accepted and wrapped); `answer` defaults to the extract text when empty. `source_extract_id` is set. **`429`** over the daily limit |

## Knowledge & study (the rework)

Routes live in `knowledge_api.py`; the mechanics are in [REWORK.md § 6](REWORK.md),
[pipeline.md](pipeline.md#running-it-from-the-api) and
[spaced-repetition.md](spaced-repetition.md#atoms-which-card-comes-next). Everything is
scoped to the caller: another owner's id answers `404`.

### Sources and pipeline runs

| Method | Path | Auth | Notes |
|--------|------|:---:|-------|
| GET | `/api/sources` | 🔐 | Newest first → `{sources:[{id, kind, title, chars, created_at, run, on_demand, has_topics, items?}]}`; `items` (as in `GET /api/sources/{id}`) only for a material learnt on request (Р98); `run` is the latest run or `null` (on request: the latest run of the plan); `has_topics` — the source already has passages (also without any run, e.g. seeded data) |
| POST | `/api/sources` | 🔐 | `{title?, text}` → `201` source. `400` empty · `413` over 800 000 characters |
| POST | `/api/extract` | 🔐 | Multipart `file` (PDF, TXT/MD, DOCX, PNG/JPEG/WEBP/HEIC… image) → `{title, text, kind, ocr, chars}`. Stores nothing: the client creates the source from the text. `400` unreadable/unsupported · `413` over 20 MB. See [extraction.md](extraction.md) |
| POST | `/api/extract/jobs/{id}` | 🔐 | The mobile app's way: same `file`, under a UUID the client makes. `202` as soon as the file is in; it is read apart from the request. The same id again is the same file. `413` over 20 MB |
| POST | `/api/extract/jobs/{id}/link` | 🔐 | The same for a Google Docs `{url}`. `202` |
| POST | `/api/sources/from-files` | 🔐 | `{id, files: [job ids], name, title?, text?}` → one material out of files already read, its plan queued. `id` is a UUID made by the client: repeating the request gives the same material (`200`), never a second plan. `404`: a file is not here any more, send it again. `503` without an AI provider |
| GET | `/api/extract/jobs/{id}` | 🔐 | `{status: 'reading'\|'done'\|'failed', page, pages, ocr, error}`; the text stays on the server. `404`: no such file (never arrived, over 15 minutes old, or the server restarted) → send it again |
| DELETE | `/api/extract/jobs/{id}` | 🔐 | Stop reading and forget the file. `204` |
| POST | `/api/extract/url` | 🔐 | `{url}` of a Google Docs document shared to anyone with the link → same shape, `kind='gdoc'`. `400` with a sharing hint otherwise |
| POST | `/api/client-errors` | 🔐 | `{where, reason, app?}`: a failure the server can't see by itself → one line of the `srl.client` log, `204`. Stored nowhere ([logic.md](logic.md), section 13) |
| POST | `/api/sources/from-card` | 🔐 | `{card_id}` → the card's answer as Markdown becomes material (`kind='legacy_card'`). `201`, or `200` with the existing source if that card was already ingested. `400` if the card has no answer |
| POST | `/api/sources/from-reading` | 🔐 | `{item_id}` → a reading document/extract becomes material. `201` |
| GET | `/api/sources/{id}/text` | 🔐 | The material to read (Р71): `{id, title, topics:[{id, title, passages[]}], html}` — the texts of the topics it became, subtopics after their parent; `html` = the text as added, only while there are no topics |
| GET | `/api/sources/{id}` | 🔐 | The source with `text` (left out with `?text=false`), the stored `plan` (or `null`), `produced` (below), all its `runs`, and `items`: on request (Р90), the plan's topics `{key, parent, title, description, topic_id, joins, passages, cards, passages_ready, run:{id, stage, status, error}\|null}`; `joins`: for a heading without a topic, the existing topic of the same title it will become; `passages_ready` counts only while the topic's cards are being made |
| POST | `/api/sources/{id}/runs` | 🔐 | Queue the pipeline over it: whole without a body, or `{stage: "plan"\|"text"\|"cards", item?}` for one step on request (Р90; `item` = a `key` of `items`, a topic without subtopics) → `202 {…run, created:true}`. If a run of this source is already pending/running/waiting → `200` with **that** run, `created:false` (one per source and item). `409` if the material is handled the other way or the plan has no such topic · `413` whole, over 200 000 characters · `503` if no LLM provider is configured |
| GET | `/api/runs/{id}` | 🔐 | The run plus `produced` — poll this |
| POST | `/api/runs/{id}/retry` | 🔐 | Queue a `failed`, `waiting` or `done` run again (steps resume from their output, so nothing is redone). `409` while it is pending/running |

A **run**: `{id, source_id, status, passes, last_pass, waiting_on, error, created_at,
started_at, finished_at}`. `status` is `pending` → `running` → `done` | `waiting` (handoff
answers outstanding; moves on by itself once one appears) | `failed`. `last_pass` is
`{ran:{step:n}, skipped:{step:n}, waiting, calls, usd, usd_estimated,
roles:{role:{model, calls, input, output, usd}}, critic:{ok, fixed, archived}, seconds,
provider}`. `waiting_on` is a count.
`error` is empty or the same "The run failed.": the reason stays in `jobs.error` and the log (Р92).

**`produced`**: `{topics, passages, facts, atoms, atoms_archived, synthesis, lists, bridges}` — what this
source has turned into so far. Topics are counted where the source created them; a topic
reused from another source counts there.

### Topics and atoms

| Method | Path | Auth | Notes |
|--------|------|:---:|-------|
| GET | `/api/topics` | 🔐 | Every topic → `{topics:[{id, title, scope, description, parents[], source_id, position, facts, core_facts, atoms, new, due, learned, synthesis_card_id, progress, facts_total, due_total, learn_total}], upcoming:[{id, due, topics[]}], now}`. `upcoming` = the cards that come due within 24 hours, soonest first, each with its own topics, and `now` = the server's clock (Р66: the app counts them in by itself). `parents` are `part_of` targets; `learned` = atoms in FSRS `Review` state; `facts`/`due` are the topic's own, `facts_total` (distinct facts), `due_total` and `learn_total` cover the topic and every topic beneath it: the cards `/api/study/next` with this `topic_id` would show now in `mode` `review` and `learn` (Р52; `GET /api/topics/{id}` has the last two as well). `due` counts atoms and lists only, `due_total` every due card, a bridge under both of its topics; `progress` below |
| GET | `/api/topics/{id}` | 🔐 | The topic page: `parents[]`/`children[]` (`{id,title}`; children in the catalogue's order, by `position`), `passages[]` (`{id, position, heading, text, html}`, in order — the topic's text), `facts[]`, `synthesis`, `progress` and `related` (below) |
| GET | `/api/graph` | 🔐 | The knowledge map → `{nodes:[{id, title, source_id, cards, progress, facts, known, started}], edges:[{id, from, to, kind, weight, signals, bridges}], min_weight}`. `part_of` and `prerequisite` edges always; `related` ones from `?min_weight=` up (default `GRAPH_MIN_WEIGHT`, 0.3). `cards` = the topic's own live cards (atoms and lists), without its subtopics'. `bridges` = live bridge cards on the edge |
| GET | `/api/graph/history` | 🔐 | The map's timeline → `{times[], topics:{id: [percent, …]}, added:[{from, to, topics:[id, …]}], seconds}`: 121–241 moments (Unix seconds) from the first topic added to now, and each topic's `progress` in whole percent at every one of them. The first moment is all zeros, the last is the map as it is now; topics never lit are absent. `added`: the topics that came together and the stretch of the track (0 to 1) on which they appear, every topic in one; `times` stand still there. `seconds`: how long the replay runs. All are empty while nothing is learnt. Replayed from `reviews` for today's cards. The moments are spaced by a mix of calendar time and activity, not evenly (`gitbook/history.py`). Cached like `progress` |
| POST | `/api/graph/video` | 🔐 | The timeline as a video. Body `{stars:[{id, x, y, big, r?, a?, t?, spin?}]}`: where the app's map puts each topic (any units; at most 3000), which have subtopics, and for a star that goes round `(x, y)` its distance, starting angle in radians, seconds a round and direction (`spin`: 1 clockwise, the default, or -1) → `video/mp4`, 1080×1920, 30 fps, up to 22 s (`gitbook/sky_video.py`). Takes a few seconds, one at a time. `409` while nothing is learnt |
| GET | `/api/activity` | 🔐 | The profile screen. `?period=week|month|year` (default `week`), `?offset=` (periods back, 0–520: the week, 30 days or 12 months before; `streak` and `calendar` always end today), `?tz_offset_minutes=` (minutes east of UTC, as for `/api/study/next`) → `{period, from, to, offset, buckets:[{start, reviews, minutes, new}], totals:{reviews, minutes, new, active_days}, streak, calendar:[{date, reviews}], focus_topic, weakest_topic}`. Buckets are days (7 or 30) or months (12); `calendar` is the last 84 days. Only grades the user gave count (`source='direct'`); `new` = cards first graded that day. `minutes` is an estimate from the gaps between answers (each capped at 120 s, a pause over 10 min starts a new sitting worth 30 s; `gitbook/activity.py`). `focus_topic` `{id, title, reviews}` = the home topic answered most in the period; `weakest_topic` `{id, title, progress}` = the started topic with the lowest progress. `400` for another period or an offset beyond ±14 h |
| GET | `/api/forecast` | 🔐 | The profile's review calendar. `?days=` (1–366, default 30), `?tz_offset_minutes=` → `{days:[{date, cards}], total}`: cards to repeat on each of the next `days` local days, today first. Every card study could show is counted once, on the day of its stored due time; overdue ones and open synthesis/toc/bridge cards never graded land on today; new cards are not counted. `400` out of range |
| GET | `/api/atoms/{id}` | 🔐 | One atom (or `list` card) as the study screen shows it (below). `404` for any other kind |

A **fact** on the topic page: `{id, statement, importance, passage_id, topics, atoms[],
has_live_atom, list_card_id}` — `topics` is how many topics share it (2+ is the overlap the graph is
built from), `atoms[]` is `{id, question_text, archived, state, due}`. Facts with **no**
live atom are listed too (`has_live_atom:false`): the `detail` facts the pipeline chose
not to card and those whose card the critic archived. `list_card_id` is set when the
fact is taught as an item of a list card (Р27). The page also has `lists: [{card_id,
question_text, items:[{fact_id, label}]}]`.

`synthesis` is `null` or `{card_id, question_text, unlocked, unlock, points:[{id, label,
fact_id, has_live_atom, miss_streak, last_outcome}]}`; `has_live_atom` flags a point
whose fact has no atom to fall back on (Р24). `unlock` is `{unlocked, points,
points_with_atom, points_learnt, share, needed_share, children_pending[]}` — how far the
card is from opening. `toc` is `null` or `{card_id, question_text}`.

**`progress`** (topic page, `/api/graph` nodes): `{progress, facts, known, started}` — `progress`
is 0..1, the weighted mean current recall of the facts of the topic **and its
subtopics** (core facts count twice; a fact with no live card is left out), or `null`
while nothing is taught yet; `facts` is how many were counted, `known` how many are at
recall ≥ 0.9 now, `started` how many have at least one graded card (learnt or being
learnt; `facts − started` are new — the home screen's "New"). It is live (cached 60 s or until the next grade) and falls when nothing is reviewed. The
topic list carries the number alone. Rules: [spaced-repetition.md](spaced-repetition.md#topic-progress).

**`related`** (topic page): `[{edge_id, topic_id, title, weight, signals, bridges:[{card_id,
question_text, unlocked}]}]`, strongest first, from `GRAPH_MIN_WEIGHT` up. `signals` is
what the weight was made of: `{shared, shared_facts, cosine, llm, reason, weights}`.

### Study

| Method | Path | Auth | Notes |
|--------|------|:---:|-------|
| POST | `/api/study/next` | 🔐 | Body `{topic_id?, mode?, exclude[], tz_offset_minutes}` → `{reason, card, intro, counts}`. `card.after` = what each grade will change: `{again|hard|good|easy: {state, due_in, topics:{id: {progress, facts, known, started}}}}`, for every topic the card counts in (Р66; absent for a synthesis card). Grade an atom, list, toc or bridge card with `POST /api/reviews` (a bridge still locked → `409`), a synthesis card with the endpoint below |
| POST | `/api/study/synthesis/{card_id}/grade` | 🔐 | Body `{outcomes:[{point_id, outcome}], easy?}` — every point exactly once, `outcome` ∈ `good`·`weak`·`no_answer`·`no_structure`. → `{card_id, rating, score, progress, points[], toc}`. `400` incomplete/unknown · `404` not a synthesis card of yours · `409` still locked |
| POST | `/api/study/probe/{event_id}` | 🔐 | Body `{passed}` — the answer to a probe → `{event_id, passed, atoms_graded[]}`. `409` if that event is not `no_answer`/`no_structure` or is already answered. Each probe in the grade response carries `outcome` (which miss it follows) |

- `topic_id` limits the pool to that topic **and its subtopics** (`part_of`, cycle-safe);
  a bridge card is in when **either** of its topics is. `404` if unknown.
- `mode` (Р52) — `review`: only cards that have a schedule (never a new one); `learn`: only
  new cards and those in their first learning steps. Omitted: reviews, then new cards.
  `counts` then cover only the cards of that mode, except `new_today`/`new_left`.
- `exclude` — the card on screen. `tz_offset_minutes` — minutes **east** of UTC (Moscow
  `180`; that is `-new Date().getTimezoneOffset()`), so the daily goal counts the
  owner's calendar day.
- `reason`: `due` · `new` · `ahead` (nothing due, no new card left at all, shown early within
  `LEARN_AHEAD_MINUTES`) · `none` (session over: `card` is `null`).
- `card` (also the shape of `GET /api/atoms/{id}`): `{id, kind, topic_id, fact_id,
  question_html, question_text, answer_html, progress, preview, archived, fact, passage,
  topic}` — `fact` and `passage` are what the atom was cut from, for after the answer.
- `intro` is set when `card` is the first atom of a topic nobody has started:
  `{topic_id, title, scope, description, path[], passages[]}` — show it before the card. `path` is
  `[{id, title}]`, the topics it lies in, root first; empty for a root topic.
- `counts`: `{due, new_available, new_today, new_limit, new_left, reviewed_today, next_due_at}`. `new_limit` is the owner's **daily goal** of new cards (Р48: not a cap — new cards keep coming past it), `new_left` = what is left to the goal (0 once met). `reviewed_today` = cards learnt before today and graded again today (the home ring fills with it while reviews are left). With `topic_id`, `due`, `new_available` and `reviewed_today` count only the scope; `new_today`/`new_left` stay the whole day's (one daily goal).
- A synthesis `card` (`kind:"synthesis"`) also has `checklist: [{point_id, label,
  has_live_atom}]` — the points to grade.
- A bridge `card` (`kind:"bridge"`) also has `bridge: {edge_id, weight, topics:[{id,
  title}]}` — the two topics it connects.

Grading a synthesis card returns, per point, `{point_id, label, outcome, atoms_graded:
[{card_id, rating}], probe, has_live_atom}`. `probe` is `null` or `{event_id, card_id,
card}` for a `no_structure` point that has an atom: show `card` (the atom, same shape as
above) — "and this one, do you remember it?" — then post the answer to
`/api/study/probe/{event_id}`. `toc` is `{card_id, created}` when a point has just been
forgotten `TOC_MISS_STREAK` times running. The rules are in
[spaced-repetition.md](spaced-repetition.md#synthesis-cards-the-checklist).

## Optimizer (per user)

| Method | Path | Auth | Notes |
|--------|------|:---:|-------|
| GET | `/api/optimizer/status` | 🔐 | Effective-review count, readiness, current weight source |
| POST | `/api/optimizer/run` | 🔐 | Train + apply this user's weights. `400` too few reviews · `501` optimizer extra not installed |

## Admin & assets

| Method | Path | Auth | Notes |
|--------|------|:---:|-------|
| POST | `/api/admin/claim-orphans` | 👑 | Assign unowned rows to the caller → `{claimed:{…}, user_id}` |
| POST | `/api/admin/purge-orphaned` | 👑 | **Delete** the caller's review history not linked to a real card (the "removed from source" rows). Cards untouched → `{deleted: {progress, reviews}}` |
| POST | `/api/admin/restore-orphaned` | 👑 | Rebuild cards from the caller's dangling study history (text only, no answers), reusing the old id so history reconnects; additive, skips existing → `{restored, skipped_duplicates}` |
| POST | `/api/admin/import-gitbook` | 👑 | Re-import the GitBook source into the caller's account. Adds missing questions; for questions already present it **fills an empty answer** from the source (never overwrites) and **reconnects dangling history** to that card → `{imported, filled_answers, reconnected, total_cards}` |
| GET | `/asset?path=…` | 🔓 | Image proxy for already-imported cards (public: `<img>` can't send Bearer) |
| GET | `/` | 🔓 | `{service, docs}` |

Interactive schema (Swagger UI) is served at **`/docs`** by FastAPI.
