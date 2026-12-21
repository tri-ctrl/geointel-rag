"""Bind known local histories to immutable identities and enforce row security."""

import os

import sqlalchemy as sa
from alembic import op

revision = "002_identity"
down_revision = "001_baseline"


def upgrade():
    op.execute("""
        REVOKE CREATE ON SCHEMA public FROM PUBLIC;
        GRANT USAGE ON SCHEMA public TO geo_app;
        CREATE TABLE principals (
            owner text PRIMARY KEY,
            issuer text NOT NULL CHECK (issuer <> ''),
            subject text NOT NULL CHECK (subject <> ''),
            UNIQUE (issuer, subject)
        );
        CREATE TABLE tenants (id text PRIMARY KEY, name text NOT NULL);
        CREATE TABLE workspaces (
            tenant_id text REFERENCES tenants,
            id text,
            name text NOT NULL,
            PRIMARY KEY (tenant_id, id)
        );
        CREATE TABLE memberships (
            owner text REFERENCES principals,
            tenant_id text,
            workspace_id text,
            FOREIGN KEY (tenant_id, workspace_id) REFERENCES workspaces,
            PRIMARY KEY (owner, tenant_id, workspace_id)
        );
        INSERT INTO tenants VALUES ('development','Development'), ('secondary','Secondary');
        INSERT INTO workspaces VALUES
            ('development','main','Main'), ('development','review','Review'),
            ('secondary','main','Main');
    """)
    # Never adopt records from a username or email supplied at sign-in.
    op.get_bind().execute(
        sa.text("""
            INSERT INTO principals VALUES
              ('analyst-a', :issuer, 'd4da2566-ad7f-45c3-9b5a-79d630c6f101'),
              ('analyst-b', :issuer, 'd4da2566-ad7f-45c3-9b5a-79d630c6f102')
        """),
        {"issuer": os.environ["OIDC_ISSUER"]},
    )
    op.execute("""
        INSERT INTO memberships VALUES
            ('analyst-a','development','main'), ('analyst-b','development','main'),
            ('analyst-a','development','review'), ('analyst-b','secondary','main');
        ALTER TABLE chunks DROP CONSTRAINT chunks_owner_sha_page_part_key;
        GRANT SELECT ON principals, memberships, tenants, workspaces TO geo_app;
        GRANT SELECT, INSERT ON chunks, queries TO geo_app;
        GRANT UPDATE (status, answer, evidence) ON queries TO geo_app;
        GRANT USAGE ON SEQUENCE chunks_id_seq TO geo_app;
    """)
    for table in (
        "principals",
        "memberships",
        "tenants",
        "workspaces",
        "chunks",
        "queries",
    ):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY self ON principals FOR SELECT TO geo_app USING (
            issuer = current_setting('geo.issuer',true) AND
            subject = current_setting('geo.subject',true)
        );
        CREATE POLICY self ON memberships FOR SELECT TO geo_app USING (
            owner IN (SELECT owner FROM principals)
        );
        CREATE POLICY visible ON tenants FOR SELECT TO geo_app USING (
            id IN (SELECT tenant_id FROM memberships)
        );
        CREATE POLICY visible ON workspaces FOR SELECT TO geo_app USING (
            (tenant_id,id) IN (SELECT tenant_id, workspace_id FROM memberships)
        );
    """)
    for table in ("queries", "chunks"):
        # Orphaned legacy owners remain preserved with no membership.
        op.execute(f"""
            ALTER TABLE {table}
                ADD COLUMN tenant_id text NOT NULL DEFAULT 'development',
                ADD COLUMN workspace_id text NOT NULL DEFAULT 'main',
                ADD FOREIGN KEY (tenant_id,workspace_id) REFERENCES workspaces;
            ALTER TABLE {table}
                ALTER COLUMN tenant_id DROP DEFAULT,
                ALTER COLUMN workspace_id DROP DEFAULT;
        """)
        predicate = """
            tenant_id = current_setting('geo.tenant',true)
            AND workspace_id = current_setting('geo.workspace',true)
            AND (owner,tenant_id,workspace_id) IN
                (SELECT owner,tenant_id,workspace_id FROM memberships)
        """
        op.execute(f"""
            CREATE POLICY private ON {table} TO geo_app
            USING ({predicate}) WITH CHECK ({predicate})
        """)
    op.execute("""
        ALTER TABLE chunks ADD UNIQUE (tenant_id,workspace_id,owner,sha,page,part);
        CREATE INDEX queries_scope ON queries (tenant_id,workspace_id,owner,created_at DESC);
    """)


def downgrade():
    raise RuntimeError(
        "Restore a verified backup. Collapsing workspace scopes would lose data."
    )
