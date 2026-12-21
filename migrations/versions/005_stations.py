"""Read-only station access for a reviewed, scope-specific FGIC import."""

from alembic import op

revision = "005_stations"
down_revision = "004_hybrid"


def upgrade():
    op.execute("""
        CREATE EXTENSION IF NOT EXISTS postgis;
        CREATE TABLE station_imports (
            id uuid PRIMARY KEY,
            owner text NOT NULL REFERENCES principals,
            tenant_id text NOT NULL,
            workspace_id text NOT NULL,
            source text NOT NULL,
            metadata_sha text NOT NULL CHECK (metadata_sha ~ '^[a-f0-9]{64}$'),
            manifest_sha text NOT NULL CHECK (manifest_sha ~ '^[a-f0-9]{64}$'),
            permission_sha text NOT NULL CHECK (permission_sha ~ '^[a-f0-9]{64}$'),
            approved_until date NOT NULL,
            acquired_at timestamptz NOT NULL,
            first_date date NOT NULL,
            last_date date NOT NULL CHECK (last_date >= first_date),
            records integer NOT NULL CHECK (records > 0),
            FOREIGN KEY (tenant_id,workspace_id) REFERENCES workspaces,
            UNIQUE(owner,tenant_id,workspace_id,source,manifest_sha)
        );
        CREATE TABLE station_features (
            import_id uuid REFERENCES station_imports,
            object_id bigint,
            station_id text NOT NULL,
            name text NOT NULL CHECK (length(name) BETWEEN 1 AND 100),
            observed_on date NOT NULL,
            geom geometry(Point,4326) NOT NULL CHECK (
                NOT ST_IsEmpty(geom) AND ST_IsValid(geom)
                AND ST_X(geom) BETWEEN -180 AND 180 AND ST_Y(geom) BETWEEN -90 AND 90
            ),
            PRIMARY KEY (import_id,object_id)
        );
        CREATE INDEX station_area ON station_features USING gist (geom);
        CREATE INDEX station_dates ON station_features (import_id,observed_on);
        ALTER TABLE station_imports ENABLE ROW LEVEL SECURITY;
        ALTER TABLE station_imports FORCE ROW LEVEL SECURITY;
        ALTER TABLE station_features ENABLE ROW LEVEL SECURITY;
        ALTER TABLE station_features FORCE ROW LEVEL SECURITY;
        CREATE POLICY private ON station_imports FOR SELECT TO geo_app USING (
            approved_until >= (now() AT TIME ZONE 'UTC')::date
            AND tenant_id = current_setting('geo.tenant',true)
            AND workspace_id = current_setting('geo.workspace',true)
            AND (owner,tenant_id,workspace_id) IN
                (SELECT owner,tenant_id,workspace_id FROM memberships)
        );
        CREATE POLICY private ON station_features FOR SELECT TO geo_app USING (
            import_id IN (SELECT id FROM station_imports)
        );
        GRANT SELECT ON station_imports,station_features TO geo_app;
    """)


def downgrade():
    raise RuntimeError("Restore a verified backup to retain source provenance.")
