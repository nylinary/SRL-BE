# Architecture

## Tech stack

- **FastAPI** — HTTP API (`main.py`).
- **SQLModel** on **SQLAlchemy 2** with **psycopg 3** — PostgreSQL access.
- **py-fsrs** — the FSRS spaced-repetition model and optimizer.
- **PyJWT** — session + OAuth-state tokens. **bcrypt** — password hashing. **httpx** —
  OAuth provider calls.
- **Alembic** — schema migrations (`migrations/`); the app creates no tables itself.
- **anthropic** — the Claude calls behind the AI pipeline (`ai/`), one adapter among
  three (see [ai.md](ai.md)), with **pgvector** in the same database for embeddings.
- **uv** — dependency and virtualenv management (Python 3.11–3.12; the optimizer needs
  torch, which has no 3.13 wheels yet).

## Module map

```
backend/
├── main.py                # FastAPI app: routes, request/response shaping, wiring
├── knowledge_api.py       # the rework's routes: sources & runs, topics, atoms, study
├── content.py             # ProseMirror render + CardRepository (per-user CRUD)
├── ai/
│   ├── llm.py             # the contract: role→tier, the provider protocol, the factory
│   ├── anthropic_provider.py  # the Claude API: structured outputs, prompt caching
│   ├── openai_provider.py     # any OpenAI-compatible endpoint (OpenRouter, Ollama…)
│   ├── handoff_provider.py    # no API: requests to files, answered by the driver
│   └── embedder.py        # the only module that makes vectors; local | hash providers
├── pipeline/              # material → atomic cards (docs/pipeline.md)
│   ├── schemas.py         # what each step may answer — the real specification
│   ├── prompts.py         # the instructions; this is where quality lives
│   ├── steps.py           # the steps and the resumable run
│   ├── worker.py          # the jobs worker: claims queued runs, one pass each
│   └── cli.py             # python -m pipeline …
├── migrations/            # Alembic: env.py + versions/ (the schema's history)
├── auth/
│   ├── tokens.py          # issue/read our session JWT and the OAuth state token
│   ├── oauth.py           # provider configs + code→profile exchange (4 providers)
│   ├── passwords.py       # bcrypt hash/verify
│   ├── users.py           # UserRepository: upsert, register, authenticate, claim_orphans
│   └── deps.py            # get_current_user / require_admin FastAPI dependencies
├── gitbook/               # legacy package name; now the app core
│   ├── config.py          # Settings.from_env() — all configuration
│   ├── models.py          # SQLModel tables + engine factory (creates nothing)
│   ├── knowledge.py       # the knowledge layer's tables: topics, graph, facts, points
│   ├── knowledge_store.py # repositories over them: reuse by similarity, graph walks
│   ├── migrate.py         # running Alembic in-process (tests, scripts)
│   ├── store.py           # ReviewStore: per-user FSRS state + scheduler cache
│   ├── study.py           # the atom picker: due, daily new limit, siblings, order
│   ├── synthesis.py       # synthesis cards: unlock, checklist grading, probes, toc
│   ├── graph.py           # edge weight, bridge unlocks, topic progress roll-up and its replay
│   ├── history.py         # the pace of the map's timeline
│   ├── sky_video.py       # the timeline as an MP4 (Pillow frames → ffmpeg from imageio-ffmpeg)
│   ├── activity.py        # profile activity: buckets, estimated minutes, streak
│   ├── optimizer.py       # OptimizerService: per-user weight training
│   ├── render.py          # GitBook markdown → HTML (used only by /asset-era content)
│   └── source.py          # GitLab asset proxy (backs /asset)
└── tests/                 # test_ai, test_auth, test_content, test_knowledge,
                        # test_on_demand, test_parser, test_pipeline, test_reading, test_store,
                        # test_study, test_synthesis, test_graph, test_activity
```

> The `gitbook/` package keeps its name for git history; it is the application core, not
> GitBook-specific. Only `source.py` (asset proxy) and `render.py` still relate to GitBook.

## Startup wiring (`main.py`)

```
settings = get_settings()                 # env → Settings (cached)
store    = open_store(settings)           # pooled engine (the schema is Alembic's)
cards    = CardRepository(store.engine)
optimizer= OptimizerService(store, settings)
users    = UserRepository(store.engine)
bind_users(users)                         # makes deps.get_current_user work
app.include_router(build_router(...))     # knowledge_api.py: the rework's endpoints
lifespan: Worker(settings, engine).start()  # the jobs worker, unless JOBS_WORKER=0
```

`open_store` only builds the engine. The schema belongs to Alembic and is applied before
the app starts (`alembic upgrade head` in the start command), so a half-migrated database
never serves traffic. See [data-model.md](data-model.md#migrations--alembic).

## Request flow (an authenticated call)

```
Client                         FastAPI                         PostgreSQL
  │  GET /api/cards               │                                  │
  │  Authorization: Bearer <jwt>  │                                  │
  │──────────────────────────────▶│ get_current_user:               │
  │                               │  read_session(jwt) → user_id     │
  │                               │  users.get(user_id) ─────────────▶│
  │                               │◀──────────────── User            │
  │                               │ cards.list(user.id, …) ──────────▶│
  │                               │◀──────────── rows (user's only)  │
  │◀───────────── 200 {cards:[…]} │                                  │
```

Anything without a valid Bearer token gets `401`; the client then drops the session and
shows the login screen.

## Login flow (OAuth)

```
Browser → GET /api/auth/{provider}/login
        → 302 to provider authorize URL (signed `state`)
Provider→ 302 back to /api/auth/{provider}/callback?code&state
Backend → verify state · exchange code → profile · upsert user · issue JWT
        → 302 to {FRONTEND_URL}/#/auth/callback?token=<jwt>
Browser → stores token, calls /api/auth/me, enters the app
```

Email/password skips the provider hops: `POST /api/auth/register` or `/api/auth/login`
returns `{token, user}` directly. See [authentication.md](authentication.md).

## Concurrency

Each graded review takes a per-card Postgres advisory lock (`pg_advisory_xact_lock`) so
the read-modify-write around the FSRS card is atomic across workers. Per-user schedulers
are cached in-process behind a lock and rebuilt lazily after training.
