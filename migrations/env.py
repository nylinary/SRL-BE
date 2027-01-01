"""Alembic environment for SRL-BE.

The database URL always comes from the environment (``ALEMBIC_DATABASE_URL``, else
``DATABASE_URL``) and is normalised to the psycopg 3 driver — the same single source of
truth the app itself uses. ``alembic.ini`` deliberately carries no URL, so there is no
way to migrate the wrong database by forgetting to edit a file.
"""

from __future__ import annotations

import os
import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import create_engine

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from gitbook.config import load_dotenv  # noqa: E402
from gitbook.models import SQLModel, normalise_dsn  # noqa: E402

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

load_dotenv(BASE_DIR / ".env")

# Every table SQLModel knows about is registered by importing the models module above;
# this metadata is what autogenerate diffs the database against.
target_metadata = SQLModel.metadata


def _url() -> str:
    # In-process callers (gitbook/migrate.py, the test suites) pass the URL through
    # config.attributes; the CLI uses the environment.
    attribute = config.attributes.get("db_url")
    url = (attribute or os.environ.get("ALEMBIC_DATABASE_URL")
           or os.environ.get("DATABASE_URL") or "").strip()
    if not url:
        raise RuntimeError(
            "Set DATABASE_URL (or ALEMBIC_DATABASE_URL) before running migrations — "
            "Alembic does not read a URL from alembic.ini."
        )
    return normalise_dsn(url)


def run_migrations_offline() -> None:
    context.configure(
        url=_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        compare_type=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(_url(), pool_pre_ping=True)
    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
        )
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
