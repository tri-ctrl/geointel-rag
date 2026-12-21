"""Add full-text retrieval and optional layout-verified rainfall evidence."""

from alembic import op

revision = "004_hybrid"
down_revision = "003_ingestion"


def upgrade():
    op.execute("""
        ALTER TABLE chunks ADD COLUMN search_vector tsvector
            GENERATED ALWAYS AS (to_tsvector('english'::regconfig, body)) STORED,
            ADD COLUMN rainfall jsonb;
        CREATE INDEX chunks_search_gin ON chunks USING gin (search_vector);
    """)


def downgrade():
    raise RuntimeError("Restore a verified backup to preserve reviewed chart evidence.")
