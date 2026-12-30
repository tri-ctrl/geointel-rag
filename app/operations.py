"""API-only resource limits, dependency checks and low-cardinality telemetry."""

import hashlib
import json
import logging
import os
from contextlib import asynccontextmanager
from time import perf_counter
from typing import Annotated

import psycopg
from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from psycopg_pool import TooManyRequests
from redis import Redis, RedisError
from redis.backoff import NoBackoff
from redis.retry import Retry

from app import security
from app.basemap import tile_service

NAMESPACE = os.environ["PGDATABASE"]
logger = logging.getLogger("uvicorn.error")


def setting(name, default, maximum):
    value = int(os.getenv(name, default))
    if not 1 <= value <= maximum:
        raise ValueError(f"{name} must be between 1 and {maximum}")
    return value


@asynccontextmanager
async def lifespan(app):
    app.state.limits = {
        "query": setting("QUERIES_PER_MINUTE", 20, 10000),
        "ingestion": setting("INGESTIONS_PER_MINUTE", 5, 10000),
    }
    with (
        security.api_pool(setting("API_POOL_SIZE", 8, 32)),
        Redis(
            host="redis",
            password=os.environ["REDIS_PASSWORD"],
            db=1,
            socket_connect_timeout=0.5,
            socket_timeout=0.5,
            retry=Retry(NoBackoff(), 0),
        ) as counters,
    ):
        app.state.counters = counters
        async with tile_service(app):
            yield


# One atomic decision. Rejections do not extend the first request's window.
WINDOW = """
local used = redis.call('INCR', KEYS[1])
if used == 1 then redis.call('EXPIRE', KEYS[1], 60) end
if used > tonumber(ARGV[1]) then return math.max(redis.call('TTL', KEYS[1]), 1) end
return 0
"""


def quota(action):
    def authorize(
        request: Request, access: Annotated[security.Scope, Depends(security.scope)]
    ):
        subject = hashlib.sha256(
            json.dumps([access.owner, access.tenant]).encode()
        ).hexdigest()
        key = f"geo:quota:{NAMESPACE}:{action}:{subject}"
        state = request.app.state
        try:
            wait = state.counters.eval(WINDOW, 1, key, state.limits[action])
        except RedisError:
            raise HTTPException(
                503,
                "Request limits unavailable. Retry later.",
                headers={"Retry-After": "5"},
            ) from None
        if wait:
            raise HTTPException(
                429,
                f"Local {action} limit reached. Retry in {wait} seconds.",
                headers={"Retry-After": str(wait)},
            )
        return access

    return authorize


def unavailable(request, exc):
    return JSONResponse(
        {"detail": "Database temporarily unavailable."},
        503,
        headers={"Retry-After": "2"},
    )


def ready(request: Request):
    try:
        with security.connect() as conn:
            restricted = conn.execute("""SELECT current_user='geo_app' AND
                bool_and(row_security_active(name::regclass)) AS ok FROM unnest(ARRAY[
                'principals','memberships','queries','chunks','ingestion_jobs',
                'station_imports','station_features','rainfall_observations']) AS name""").fetchone()[
                "ok"
            ]
        if restricted and request.app.state.counters.ping():
            return {"status": "ready"}
    except (RedisError, psycopg.Error, TooManyRequests):
        pass
    return JSONResponse({"status": "unavailable"}, 503)


async def observe(request, call_next):
    started = perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        # Route templates only. No request URL, query string, identifiers or bodies.
        route = getattr(request.scope.get("route"), "path", "other")
        stats = security.pool.get_stats() if security.pool else {}
        record = {
            "route": route,
            "status": status,
            "ms": round(1000 * (perf_counter() - started), 2),
            "pool_size": stats.get("pool_size", 0),
            "pool_waiting": stats.get("requests_waiting", 0),
            "pool_errors": stats.get("requests_errors", 0),
        }
        logger.info("geo_request %s", json.dumps(record, separators=(",", ":")))
