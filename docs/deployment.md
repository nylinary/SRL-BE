# Deployment

Deployed on **Railway** (backend + frontend as separate services, plus a Postgres
plugin). The backend is API-only; the frontend is a separate origin that calls it.

- Build command: `uv sync --extra optimizer --locked --no-dev`
- Start command: `alembic upgrade head && uvicorn main:app --host 0.0.0.0 --port $PORT`
- Restart policy: on failure

The schema is owned by Alembic and applied **before** the app starts; the app itself
creates no tables. A failed migration therefore fails the deploy instead of leaving a
half-migrated database serving traffic.

## Service settings (`.railway/railway.ts`)

The commands above live in the **service's own settings on Railway**; `.railway/railway.ts`
(Infrastructure as Code) describes them in the repo. It replaced `railway.json`, which
Railway stops reading on 2027-01-01.

- Railway does **not** read this file during a deploy. Editing it and pushing changes
  nothing until it is applied with Railway CLI 5.42.1+, from a folder linked to the right
  environment (the `railway/iac` import comes from the npm package `railway`):

  ```bash
  railway status          # check the environment first
  railway config plan     # show the difference, changes nothing
  railway config apply    # apply it
  ```

- `partial = "SRL-BE"`: the file owns this service only, never `SRL-FE` or Postgres.
- `variables: { managed: false }`: environment variables are set in Railway, not here.
- The branch and domain depend on the environment: `rework` in dev, `main` in prod.
- Prod (`main`) still uses `railway.json`. Put the same commands into the prod service's
  settings **before** merging `rework` into `main`.

## Environment variables

### Required
| Var | Purpose |
|-----|---------|
| `DATABASE_URL` | PostgreSQL DSN. Migrations are applied by the start command. |
| `JWT_SECRET` | Signs session + OAuth-state tokens. Generate: `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `ADMIN_EMAILS` | Comma-separated admin emails (re-checked each login). |
| `PUBLIC_BACKEND_URL` | This API's public origin — builds OAuth `redirect_uri`. |
| `FRONTEND_URL` | Where the OAuth callback bounces the browser back to. |

### Auth / limits (optional, with defaults)
| Var | Default | Purpose |
|-----|---------|---------|
| `JWT_TTL_DAYS` | `30` | Session lifetime. |
| `DAILY_CARD_LIMIT` | `1000` | Max new cards / 24h / user (`0` = unlimited). |
| `CORS_ORIGINS` | `*` | Comma-separated allowed origins for the API. |

### OAuth providers (each optional; a provider shows only when both are set)
`GOOGLE_CLIENT_ID` · `GOOGLE_CLIENT_SECRET` · `GITHUB_CLIENT_ID` · `GITHUB_CLIENT_SECRET` ·
`YANDEX_CLIENT_ID` · `YANDEX_CLIENT_SECRET`.
Register each app with redirect URI `{PUBLIC_BACKEND_URL}/api/auth/{provider}/callback` —
see [authentication.md](authentication.md#registering-the-oauth-apps).

### AI pipeline (optional — the app serves cards without it)
| Var | Default | Purpose |
|-----|---------|---------|
| `LLM_PROVIDER` | `anthropic` | Which transport answers the pipeline: `anthropic`, `handoff` (requests to files, no key), `openai` (any compatible endpoint). |
| `ANTHROPIC_API_KEY` | — | Claude calls behind the card-generation pipeline (`LLM_PROVIDER=anthropic`). |
| `LLM_BASE_URL` · `LLM_API_KEY` | — | The endpoint for `LLM_PROVIDER=openai`. |
| `LLM_MODEL_STRONG` · `_MEDIUM` · `_CHEAP` | — | Model per tier; required for `openai`, optional override for `anthropic`. |
| `LLM_HANDOFF_DIR` | `var/llm` | Where `handoff` writes requests and reads answers. |
| `EMBEDDINGS_PROVIDER` | `local` | `local` (sentence-transformers on CPU) or `hash` (tests). |
| `EMBEDDINGS_MODEL` | `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` | 384-dimensional; the dimension is part of the schema. |
| `JOBS_WORKER` | `true` | Run the pipeline's jobs worker as a thread in the web process. Set `0` when it runs on its own (`python -m pipeline worker`). |
| `MOBILE_DEV_REDIRECTS` | `false` | Let social login hand the token to Expo Go (`exp://`) and to Expo Web on `http://localhost`. Dev environment only; see [authentication.md](authentication.md). |
| `JOB_POLL_SECONDS` | `2` | Idle sleep between looks at the queue. |
| `JOB_STALE_SECONDS` | `900` | A run still `running` after this was orphaned by a crash and is claimed again. |

See [ai.md](ai.md).

### Text from files (optional)

| Var | Default | Purpose |
|-----|---------|---------|
| `OCR_PROVIDER` | `auto` | `tesseract`, `claude` or `auto` (Claude when `ANTHROPIC_API_KEY` is set). See [extraction.md](extraction.md). |
| `OCR_LANGS` | `rus+eng` | Tesseract languages, limited to the installed packs. |
| `OCR_MODEL` | `LLM_MODEL_CHEAP` or `claude-haiku-5-5` | Model for `OCR_PROVIDER=claude`. |
| `RAILPACK_DEPLOY_APT_PACKAGES` | — | Set to `tesseract-ocr tesseract-ocr-rus tesseract-ocr-eng` so the Tesseract binary is in the image. Without it (and without Claude) image OCR answers "not available". |

### FSRS (optional)
`FSRS_RETENTION` (0.9) · `FSRS_MAX_INTERVAL` (36500) · `FSRS_ENABLE_FUZZ` (true) ·
`FSRS_PARAMETERS` (blank = library defaults). See [spaced-repetition.md](spaced-repetition.md).

### Study discipline (optional)
`DAILY_NEW_ATOMS` (10; default daily goal of new atoms for an owner without `users.daily_new_goal` — a goal, not a cap, Р48) · `LEARN_AHEAD_MINUTES` (20; with
nothing due, a card due this soon is shown early) · `SYNTHESIS_UNLOCK_SHARE` (0.8) and
`SYNTHESIS_UNLOCK_STABILITY` (3 days): when a synthesis card opens · `SYNTHESIS_AGAIN_SHARE`
(0.3): misses above this grade it `Again` · `TOC_MISS_STREAK` (3): consecutive "forgot the
point exists" before a table-of-contents card. See
[spaced-repetition.md](spaced-repetition.md#atoms-which-card-comes-next).

### Topic graph (optional)
`LINK_WEIGHT_SHARED` (0.2), `LINK_WEIGHT_EMBEDDING` (0.4), `LINK_WEIGHT_LLM` (0.4): the
weight of a `related` edge from shared facts, vector cosine and the LLM's verdict ·
`LINK_CANDIDATES` (5) and `LINK_MIN_COSINE` (0.45): which topics are judged at all ·
`BRIDGE_MIN_WEIGHT` (0.6): an edge this strong gets bridge cards · `GRAPH_MIN_WEIGHT`
(0.3): the map's default cut for `related` edges · `PROGRESS_CACHE_SECONDS` (60). See
[pipeline.md](pipeline.md#step-9-linking-topics-63) and
[spaced-repetition.md](spaced-repetition.md#topic-progress).

### GitBook `/asset` (optional, legacy)
`GITLAB_TOKEN`, `GITLAB_URL`, `GITLAB_PROJECT`, `GITLAB_REF`, `GITBOOK_FILE` — only needed
if imported cards still reference images served through `/asset`.

`.env.example` in the repo root documents all of these for local runs.

## First-run checklist (new deployment)

1. Set the **Required** vars + at least one login method (a provider pair, or nothing extra
   for email/password which works out of the box).
2. Deploy. The start command runs `alembic upgrade head`, which builds the schema from
   scratch on an empty database. An existing pre-Alembic database must be **stamped**
   first — see [data-model.md](data-model.md#migrations--alembic).
3. Sign in with an address listed in `ADMIN_EMAILS` (email/password is easiest to start).
   As an admin, your login **auto-claims** any pre-existing single-user data into your
   account — no manual step. (Manual re-run: `POST /api/admin/claim-orphans` with your
   Bearer token, found in the browser's `localStorage['srl:token']`.)
4. On the frontend service, set `VITE_API_URL` to this backend's origin and redeploy — see
   the frontend `docs/deployment.md`.

## Upgrades

Migrations run on every deploy via the start command, so a release that changes the schema
needs no manual step. When you add a column, generate a revision
(`uv run alembic revision --autogenerate -m "…"`) and commit it with the model change —
see [data-model.md](data-model.md#migrations--alembic).

## Environments

The Railway project `SRL` has two environments, **dev** and **prod**, each with its own
Postgres. `SRL-BE` deploys from `rework` in dev and from `main` in prod.
