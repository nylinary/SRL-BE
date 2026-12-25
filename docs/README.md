# SRL Backend — Documentation

**SRL** (Spaced Repetition Learning) is a multi-user flashcard trainer with FSRS
scheduling. This is the API service (`SRL-BE`); the web client lives in `SRL-FE`.

Cards are authored in a rich-text editor and stored as ProseMirror/TipTap JSON. Every
user signs in (social or email/password), gets a JWT, and sees only their own cards,
schedule, review history, and trained FSRS weights.

## Contents

| Doc | What's in it |
|-----|--------------|
| [REWORK.md](REWORK.md) | **The SRL rework: plan, decisions, progress — read this first** |
| [logic.md](logic.md) | **How the app behaves now** (in Russian, for the owner): which card comes next, what every number means, the map, its replay and video, the profile. Every change of logic is described there in the same step |
| [ai.md](ai.md) | The AI layer: the provider contract, the three adapters, embeddings |
| [pipeline.md](pipeline.md) | The AI pipeline: material → atomic cards, the CLI, resumability |
| [architecture.md](architecture.md) | Components, request flow, tech stack, module map |
| [authentication.md](authentication.md) | Social + email/password login, JWT, admin, provider setup |
| [data-model.md](data-model.md) | Tables (study + knowledge layers), per-user scoping, migrations, orphan claiming |
| [api-reference.md](api-reference.md) | Every endpoint, auth requirements, payloads |
| [extraction.md](extraction.md) | Text out of uploads on "Add material": PDF, TXT/MD, DOCX, images (OCR), Google Docs links |
| [reading.md](reading.md) | Incremental reading: document/extract tree, upload, card minting |
| [spaced-repetition.md](spaced-repetition.md) | FSRS scheduling and the per-user optimizer |
| [deployment.md](deployment.md) | Railway deploy, all env vars, first-run checklist |
| [development.md](development.md) | Local setup, running, and the test suites |

## 30-second overview

- **Stack:** FastAPI · SQLModel/SQLAlchemy 2 · PostgreSQL (psycopg 3) · py-fsrs · `uv`.
- **Auth:** OAuth2 (Google/GitHub/Yandex) or email+password → app-signed JWT (HS256),
  sent as `Authorization: Bearer` on every call.
- **Isolation:** `user_id` on cards/progress/reviews/fsrs_params; all queries scoped.
- **Rework (branch `rework`):** material → AI pipeline (background jobs worker) → topics,
  facts and atomic cards; atoms are studied through `POST /api/study/next` towards a
  daily goal of new atoms. See [api-reference.md](api-reference.md#knowledge--study-the-rework).
- **Limits:** 1000 new cards / 24h / user. Admin-only endpoints gated by `ADMIN_EMAILS`.
- **GitBook:** the public importer is gone; an **admin-only, add-only** re-import remains
  (`POST /api/admin/import-gitbook`) to restore missing questions, and `/asset` still serves
  already-imported images.

> **Keep this current:** update the relevant page in `docs/` in the *same commit* as any
> change to endpoints, the data model, auth, env vars, or deploy steps.
