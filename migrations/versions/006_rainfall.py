"""Read-only, workspace-scoped UAE.Stat observations from reviewed exports."""

from alembic import op

revision = "006_rainfall"
down_revision = "005_stations"


def upgrade():
    op.execute("""
        CREATE TABLE rainfall_observations (
            owner text NOT NULL REFERENCES principals,
            tenant_id text NOT NULL,
            workspace_id text NOT NULL,
            source_sha text NOT NULL CHECK (source_sha ~ '^[0-9a-f]{64}$'),
            csv_row integer NOT NULL CHECK (csv_row > 1),
            station text NOT NULL CHECK (station ~ '^[A-Z]{2}WS$'),
            station_name text NOT NULL CHECK (length(station_name) BETWEEN 1 AND 100),
            period text NOT NULL CHECK (period ~ '^[0-9]{4}(-(0[1-9]|1[0-2]))?$'),
            indicator text NOT NULL,
            unit text NOT NULL,
            value numeric NOT NULL CHECK (value >= 0 AND value < 'Infinity'::numeric),
            CHECK ((indicator = 'RAIN_TOTAL' AND unit = 'mm')
                OR (indicator = 'RAINY_DAYS' AND unit = 'days' AND value = trunc(value)
                    AND value <= CASE WHEN length(period)=4 THEN 366 ELSE 31 END)),
            FOREIGN KEY (tenant_id,workspace_id) REFERENCES workspaces,
            PRIMARY KEY (owner,tenant_id,workspace_id,source_sha,station,period,indicator),
            UNIQUE (owner,tenant_id,workspace_id,source_sha,csv_row)
        );
        ALTER TABLE rainfall_observations ENABLE ROW LEVEL SECURITY;
        ALTER TABLE rainfall_observations FORCE ROW LEVEL SECURITY;
        CREATE POLICY private ON rainfall_observations FOR SELECT TO geo_app USING (
            tenant_id = current_setting('geo.tenant',true)
            AND workspace_id = current_setting('geo.workspace',true)
            AND (owner,tenant_id,workspace_id) IN
                (SELECT owner,tenant_id,workspace_id FROM memberships)
        );
        GRANT SELECT ON rainfall_observations TO geo_app;
    """)


def downgrade():
    raise RuntimeError("Restore a verified backup to retain source provenance.")
