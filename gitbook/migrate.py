"""Running Alembic from inside the process.

The deploy runs ``alembic upgrade head`` from the shell (see ``.railway/railway.ts``), but local
development and the test suites need the same thing in-process, against a URL they
choose. Everything here is a thin wrapper over Alembic's own API — there is no second
implementation of migrations anywhere.
"""

from __future__ import annotations

from alembic import command
from alembic.config import Config

from .config import BASE_DIR
from .models import normalise_dsn

# The baseline revision: the schema as it stood before the rework. A database that
# already has that schema is *stamped* with this, never upgraded to it.
BASELINE = "b27a05841501"


def alembic_config(database_url: str) -> Config:
    config = Config(str(BASE_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(BASE_DIR / "migrations"))
    config.attributes["db_url"] = normalise_dsn(database_url)
    return config


def upgrade_to_head(database_url: str) -> None:
    """Apply every pending migration to this database."""
    command.upgrade(alembic_config(database_url), "head")


def stamp_baseline(database_url: str) -> None:
    """Mark a database that already carries the pre-rework schema as being at BASELINE."""
    command.stamp(alembic_config(database_url), BASELINE)


def current_revision(database_url: str) -> None:
    command.current(alembic_config(database_url), verbose=True)
