"""Durable scoped uploads, worker dispatch and measured usage."""

from alembic import op

revision = "003_ingestion"
down_revision = "002_identity"


def upgrade():
    op.execute("""
        ALTER TABLE queries ADD COLUMN metrics jsonb;
        GRANT UPDATE (metrics) ON queries TO geo_app;
        CREATE TABLE ingestion_jobs (
            id uuid PRIMARY KEY,
            owner text NOT NULL REFERENCES principals,
            tenant_id text NOT NULL,
            workspace_id text NOT NULL,
            source text NOT NULL,
            sha256 text NOT NULL CHECK (length(sha256)=64),
            status text NOT NULL DEFAULT 'QUEUED'
                CHECK (status IN ('QUEUED','RUNNING','RETRYING','COMPLETED','FAILED')),
            attempts integer NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 3),
            available_at timestamptz NOT NULL DEFAULT now(),
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            error text,
            chunks_processed integer,
            chunks_reused integer,
            embedding_batches jsonb NOT NULL DEFAULT '[]',
            FOREIGN KEY (tenant_id,workspace_id) REFERENCES workspaces,
            UNIQUE (owner,tenant_id,workspace_id,sha256)
        );
        CREATE INDEX ingestion_due ON ingestion_jobs (available_at)
          WHERE status IN ('QUEUED','RETRYING','RUNNING');
        ALTER TABLE ingestion_jobs ENABLE ROW LEVEL SECURITY;
        ALTER TABLE ingestion_jobs FORCE ROW LEVEL SECURITY;
        CREATE POLICY private ON ingestion_jobs TO geo_app USING (
            tenant_id = current_setting('geo.tenant',true)
            AND workspace_id = current_setting('geo.workspace',true)
            AND (owner,tenant_id,workspace_id) IN
                (SELECT owner,tenant_id,workspace_id FROM memberships)
        );
        GRANT SELECT ON ingestion_jobs TO geo_app;
        GRANT INSERT (id,owner,tenant_id,workspace_id,source,sha256) ON ingestion_jobs TO geo_app;
        GRANT UPDATE (status,attempts,available_at,updated_at,error,chunks_processed,
                      chunks_reused,embedding_batches) ON ingestion_jobs TO geo_app;

        -- Administrator-owned projection for the worker only. No source or document bytes.
        CREATE VIEW pending_ingestions WITH (security_barrier=true) AS
          SELECT j.id, j.owner, j.tenant_id, j.workspace_id, j.available_at, p.issuer, p.subject
          FROM ingestion_jobs j
          JOIN memberships m USING (owner,tenant_id,workspace_id)
          JOIN principals p USING (owner)
          WHERE j.status IN ('QUEUED','RETRYING','RUNNING') AND j.available_at <= now();
        GRANT USAGE ON SCHEMA public TO geo_dispatch;
        GRANT SELECT ON pending_ingestions TO geo_dispatch;
    """)


def downgrade():
    raise RuntimeError(
        "Restore a verified backup to avoid losing job and usage records."
    )
