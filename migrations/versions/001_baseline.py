"""Adopt the original pgvector schema without replacing existing rows."""

from pathlib import Path

from alembic import op

revision = "001_baseline"
down_revision = None


def upgrade():
    op.execute(Path("app/schema.sql").read_text())


def downgrade():
    raise RuntimeError("Restore a verified backup to roll back the baseline")
