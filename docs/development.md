# Local Development

## Setup

```bash
cd backend
uv sync                       # add --extra optimizer (FSRS training) and/or
                              # --extra embeddings (local embedding model)
cp .env.example .env          # then fill in the values below
createdb srl                  # any empty PostgreSQL database
uv run alembic upgrade head   # build the schema (the app creates nothing itself)
```

> **Both extras need torch, which means a native interpreter.** On an Apple-Silicon Mac an
> x86_64 Python (one from `/usr/local` Homebrew) resolves to a torch with no wheel for it
> and `uv sync --extra …` fails on the platform, not on the package. Check with
> `.venv/bin/python -c "import platform; print(platform.machine())"`; if it says `x86_64`,
> rebuild the environment on an arm64 3.12:
>
> ```bash
> uv python install 3.12 && rm -rf .venv
> uv venv --python cpython-3.12-macos-aarch64 && uv sync --extra embeddings
> ```

Minimum `.env` to boot:

```
DATABASE_URL=postgresql://postgres@localhost:5432/srl
JWT_SECRET=<any long random string>
ADMIN_EMAILS=you@example.com
PUBLIC_BACKEND_URL=http://localhost:8000
FRONTEND_URL=http://localhost:5173
```

Email/password login works with just those. For social login locally, add a provider's
`*_CLIENT_ID`/`*_CLIENT_SECRET` and register its callback as
`http://localhost:8000/api/auth/<provider>/callback`.

## Run

```bash
uv run uvicorn main:app --reload --port 8000
# Swagger UI: http://localhost:8000/docs
```

## Tests

```bash
uv run python tests/test_ai.py          # role→model map, embedder shape (no network)
uv run python tests/test_auth.py        # JWT + OAuth URL building (no DB)
uv run python tests/test_content.py     # ProseMirror render / html_to_doc (no DB)
uv run python tests/test_parser.py      # GitBook markdown parser (no DB)
uv run python tests/test_activity.py    # profile activity: buckets, minutes, streak (no DB)
uv run python tests/test_extract.py     # uploads → text: TXT/MD, DOCX, PDF, images via OCR (no DB; OCR needs tesseract)

# Need Postgres; each targets a *_test DB, else SKIPs:
TEST_DATABASE_URL=postgresql://postgres@localhost:5432/qt_test \
  uv run python tests/test_store.py        # FSRS scheduling + per-user isolation
TEST_DATABASE_URL=postgresql://postgres@localhost:5432/qt_test \
  uv run python tests/test_reading.py      # incremental-reading tree
TEST_DATABASE_URL=postgresql://postgres@localhost:5432/qt_test \
  uv run python tests/test_knowledge.py    # topics, facts, graph walks, cascades
TEST_DATABASE_URL=postgresql://postgres@localhost:5432/qt_test \
  uv run python tests/test_pipeline.py     # the pipeline against a stub provider
TEST_DATABASE_URL=postgresql://postgres@localhost:5432/qt_test \
  uv run python tests/test_on_demand.py    # one topic at a time: plan, text, cards (Р90)
TEST_DATABASE_URL=postgresql://postgres@localhost:5432/qt_test \
  uv run python tests/test_study.py        # picker, run queue, worker on handoff, API
TEST_DATABASE_URL=postgresql://postgres@localhost:5432/qt_test \
  uv run python tests/test_synthesis.py    # every branch of the synthesis checklist
TEST_DATABASE_URL=postgresql://postgres@localhost:5432/qt_test \
  uv run python tests/test_graph.py        # step 9 links, bridges, progress roll-up, /api/activity
```

The seven Postgres suites drop and rebuild the whole `public` schema **from the
migrations** (so the suites exercise the migration path), and refuse to run against a
database whose name doesn't contain `test`. Run them one at a time: each resets the
schema on import.

## Common tasks

- **Add an endpoint** → `main.py` (the rework's: `knowledge_api.py`); add a Bearer dep (`get_current_user`) unless it's truly
  public; update [api-reference.md](api-reference.md).
- **Add a table column** → the model in `gitbook/models.py` (or `gitbook/knowledge.py`
  for the knowledge layer), then `uv run alembic revision --autogenerate -m "…"` and read
  the generated revision before committing it — a `NOT NULL` column on a table that
  already holds rows needs a `server_default`, and `vector`/HNSW details autogenerate
  cannot see. Verify with `uv run alembic check`; update [data-model.md](data-model.md).
- **Add an OAuth provider** → extend `auth/oauth.py` (`SUPPORTED`, `authorize_url`, an
  `_exchange` branch) and `OAUTH_PROVIDERS` in `gitbook/config.py`; update
  [authentication.md](authentication.md).
- **Give an account demo topics without the LLM** → `python scripts/seed_topics.py <email>
  scripts/demo_topics.json` with `DATABASE_URL` set. Topics, a passage, a fact per card and
  atomic cards, as the pipeline would leave them; a root the account already has gets its
  children added under it (children it already has are skipped); `renames` in the JSON
  retitles existing topics; a top-level node with `"parent": "<topic title>"` adds its
  children under that existing topic; a node's `text` becomes the topic's intro verbatim.
  `-` reads the JSON from stdin (for data that must not go into this public repo);
  `--replace OLD.json` first deletes the topics an earlier seed made from `OLD.json` with
  their facts, cards and progress (reviews stay); `--dry-run` only prints the plan. The
  owner's old SRL cards: first pass `scripts/legacy_topics.json` (compressed, replaced on
  2026-12-21 by the full version, which is kept outside the repo). On Railway dev the repo is not
  on disk until deployed, so pipe it: `railway ssh --service SRL-BE --environment dev --
  sh -c 'cd /app && .venv/bin/python -' < script.py`.

- **English demo account for screenshots** → `DEMO_PASSWORD=… python scripts/clone_demo_en.py
  <source email> demo@example.com scripts/demo_en_strings.json > scripts/demo_en_cards.json`
  with `DATABASE_URL` set (dev only; refuses production). Copies the source account's topics,
  cards, schedule and grade history with every text replaced from the RU→EN strings file;
  re-running wipes and recopies the demo account. On Railway dev pipe it like the seed script.

## Documentation discipline

Update the relevant `docs/` page in the **same commit** as any change to endpoints, the
data model, auth, env vars, deploy steps, or FSRS behaviour. The docs are the contract.
