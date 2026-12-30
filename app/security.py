"""Verify Keycloak access tokens, then resolve workspace grants in PostgreSQL."""

import os
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from typing import Annotated

import jwt
import psycopg
from fastapi import Depends, Header, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

CLIENT_ID = "geointel-web"
AUDIENCE = "geointel-api"
bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class Identity:
    issuer: str
    subject: str
    expires: int | None = None


@dataclass(frozen=True)
class Scope:
    identity: Identity
    owner: str
    tenant: str
    workspace: str

    @property
    def params(self):
        return (self.owner, self.tenant, self.workspace)


@lru_cache(maxsize=1)
def jwks():
    # Fetch only the configured issuer's public keys. Never follow token URLs.
    return jwt.PyJWKClient(os.environ["OIDC_JWKS_URL"], timeout=5, lifespan=300)


def verify_token(token: str) -> Identity:
    issuer = os.environ["OIDC_ISSUER"]
    try:
        header = jwt.get_unverified_header(token)
        kid = header.get("kid")
        if header.get("alg") != "RS256" or not isinstance(kid, str) or not kid:
            raise ValueError
        claims = jwt.decode(
            token,
            jwks().get_signing_key(kid).key,
            algorithms=["RS256"],
            audience=AUDIENCE,
            issuer=issuer,
            options={"require": ["sub", "iss", "aud", "iat", "exp", "azp", "typ"]},
        )
        if (
            claims["typ"] != "Bearer"
            or claims["azp"] != CLIENT_ID
            or not claims["sub"].strip()
        ):
            raise ValueError
    except jwt.PyJWKClientConnectionError:
        raise HTTPException(503, "Identity service unavailable") from None
    except (ValueError, TypeError, OverflowError, jwt.PyJWTError):
        raise unauthorized() from None
    return Identity(issuer, claims["sub"], int(claims["exp"]))


def unauthorized():
    return HTTPException(
        401, "Valid access token required", headers={"WWW-Authenticate": "Bearer"}
    )


def identity(
    auth: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> Identity:
    if auth is None:
        raise unauthorized()
    return verify_token(auth.credentials)


# Only FastAPI opens a pool. Celery processes keep short, independent connections.
pool: ConnectionPool | None = None


@contextmanager
def api_pool(size, timeout=1.5):
    global pool
    if pool is not None:
        raise RuntimeError("API pool is already running")
    with ConnectionPool(
        "",
        kwargs={
            "row_factory": dict_row,
            "connect_timeout": 3,
            "application_name": "geointel-api",
        },
        min_size=1,
        max_size=size,
        max_waiting=size * 2,
        timeout=timeout,
        check=ConnectionPool.check_connection,
        open=False,
    ) as active:
        pool = active
        try:
            yield active
        finally:
            pool = None


def direct_connection():
    return psycopg.connect("", row_factory=dict_row, connect_timeout=3)


def connect():
    return pool.connection() if pool is not None else direct_connection()


@contextmanager
def transaction(user: Identity, tenant="", workspace=""):
    with connect() as conn:
        # SET LOCAL semantics. No identity or workspace carries into the next transaction.
        session = conn.execute(
            """SELECT current_user = 'geo_app' AND row_security_active('memberships')
                      AND row_security_active('principals') AND row_security_active('queries')
                      AND row_security_active('chunks') AND row_security_active('ingestion_jobs') AS restricted,
                      set_config('geo.issuer',%s,true), set_config('geo.subject',%s,true),
                      set_config('geo.tenant',%s,true), set_config('geo.workspace',%s,true)""",
            (user.issuer, user.subject, tenant, workspace),
        ).fetchone()
        if not session["restricted"]:
            raise HTTPException(503, "Database isolation unavailable")
        yield conn


def workspaces(user: Annotated[Identity, Depends(identity)]):
    with transaction(user) as conn:
        return conn.execute(
            """SELECT m.tenant_id, t.name AS tenant_name, m.workspace_id, w.name AS workspace_name
               FROM memberships m JOIN principals p ON p.owner=m.owner
               JOIN tenants t ON t.id=m.tenant_id
               JOIN workspaces w ON (w.tenant_id,w.id)=(m.tenant_id,m.workspace_id)
               WHERE p.issuer=%s AND p.subject=%s ORDER BY m.tenant_id,m.workspace_id""",
            (user.issuer, user.subject),
        ).fetchall()


def resolve(user: Identity, tenant: str, workspace: str) -> Scope:
    with transaction(user, tenant, workspace) as conn:
        grant = conn.execute(
            """SELECT m.owner FROM memberships m JOIN principals p ON p.owner=m.owner
               WHERE p.issuer=%s AND p.subject=%s AND m.tenant_id=%s AND m.workspace_id=%s""",
            (user.issuer, user.subject, tenant, workspace),
        ).fetchone()
    if not grant:
        raise HTTPException(403, "Workspace access denied")
    return Scope(user, grant["owner"], tenant, workspace)


def scope(
    user: Annotated[Identity, Depends(identity)],
    x_tenant_id: Annotated[str | None, Header()] = None,
    x_workspace_id: Annotated[str | None, Header()] = None,
) -> Scope:
    if not x_tenant_id or not x_workspace_id:
        raise HTTPException(400, "Select a tenant and workspace")
    return resolve(user, x_tenant_id, x_workspace_id)


@contextmanager
def db(access: Scope):
    with transaction(access.identity, access.tenant, access.workspace) as conn:
        if not conn.execute(
            "SELECT 1 FROM memberships WHERE owner=%s AND tenant_id=%s AND workspace_id=%s",
            access.params,
        ).fetchone():
            raise HTTPException(403, "Workspace access denied")
        yield conn
