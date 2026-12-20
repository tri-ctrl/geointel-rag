"""Privileged Compose bootstrap. Never imported by the request path."""

import os

import psycopg
from alembic import command
from alembic.config import Config
from psycopg import sql


def ensure_role(conn, name, password):
    if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (name,)).fetchone():
        conn.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(name), sql.Literal(password)
            )
        )
    unsafe = conn.execute(
        """SELECT rolsuper OR rolbypassrls OR rolcreatedb OR rolcreaterole OR rolreplication
                  OR EXISTS (SELECT FROM pg_auth_members WHERE member=r.oid)
           FROM pg_roles r WHERE rolname=%s""",
        (name,),
    ).fetchone()[0]
    if unsafe:
        raise SystemExit(f"Unsafe privileges for {name}")


def bootstrap():
    with psycopg.connect("", autocommit=True) as conn:
        ensure_role(conn, "geo_app", os.environ["APP_DB_PASSWORD"])
        ensure_role(conn, "geo_dispatch", os.environ["DISPATCH_DB_PASSWORD"])
        ensure_role(conn, "geo_keycloak", os.environ["KC_DB_PASSWORD"])
        if not conn.execute(
            "SELECT 1 FROM pg_database WHERE datname='keycloak'"
        ).fetchone():
            conn.execute("CREATE DATABASE keycloak OWNER geo_keycloak")
        conn.execute("REVOKE ALL ON DATABASE keycloak FROM PUBLIC")
        db = sql.Identifier(conn.info.dbname)
        conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(db))
        conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO geo_app").format(db))
        conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO geo_dispatch").format(db))
    command.upgrade(Config("alembic.ini"), "head")
    command.current(Config("alembic.ini"))


if __name__ == "__main__":
    bootstrap()
