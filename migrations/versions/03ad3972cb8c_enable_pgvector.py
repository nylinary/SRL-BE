"""enable pgvector

The rework stores embeddings of topics and facts, so fact deduplication and
"is this topic already here?" become an index lookup instead of an LLM call. The
extension lives in the same database — pgvector 0.8.6 on Railway, 0.5.0 locally; both
have the HNSW index the facts table will use.

``CREATE EXTENSION IF NOT EXISTS`` is a no-op (and needs no privileges) where the
extension is already installed, e.g. where it was added through Railway's own tooling.

Revision ID: 03ad3972cb8c
Revises: b27a05841501
Create Date: 2026-12-12

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = '03ad3972cb8c'
down_revision: Union[str, Sequence[str], None] = 'b27a05841501'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")


def downgrade() -> None:
    # Safe only because no column uses the type yet at this point in the history.
    op.execute("DROP EXTENSION IF EXISTS vector")
