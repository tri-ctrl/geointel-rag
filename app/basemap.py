"""Authenticated NASA Blue Marble tiles. Only public imagery can enter this cache."""

import asyncio
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from time import monotonic

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response

from app import atlas
from app.atlas import MAX_BYTES, WMTS
from app.provider import offline
from app.security import scope

router = APIRouter()
MAX_TILES = 256
TTL = 3600


@asynccontextmanager
async def tile_service(app):
    if offline():
        try:
            app.state.receipts = atlas.manifest()
        except (OSError, ValueError, KeyError, TypeError):
            app.state.receipts = {}
        yield
        return
    async with httpx.AsyncClient(
        limits=httpx.Limits(max_connections=8),
        timeout=8,
        follow_redirects=False,
    ) as client:
        app.state.imagery = client
        app.state.tiles = OrderedDict()
        try:
            yield
        finally:
            app.state.tiles.clear()


async def download(client, url):
    # Build an independent request. Never pass through user headers, cookies or query parameters.
    upstream = httpx.Request("GET", url, headers={"Accept": "image/jpeg"})
    response = await client.send(upstream, stream=True)
    try:
        if (
            response.status_code != 200
            or response.headers.get("content-type", "").split(";")[0] != "image/jpeg"
        ):
            raise ValueError
        raw = bytearray()
        async for block in response.aiter_raw():
            if len(raw) + len(block) > MAX_BYTES:
                raise ValueError
            raw.extend(block)
        return bytes(raw)
    finally:
        await response.aclose()


@router.get(
    "/gis/basemap/{z}/{x}/{y}.jpeg",
    dependencies=[Depends(scope)],
    response_class=Response,
)
async def basemap(request: Request, z: int, x: int, y: int):
    if not (0 <= z <= atlas.DETAIL and 0 <= x < 2**z and 0 <= y < 2**z):
        raise HTTPException(404, "Outside the NASA tile matrix")
    # The client uses XYZ. The WMTS path orders the row before the column.
    key = f"{z}/{y}/{x}.jpeg"
    url = f"{WMTS}/{key}"
    if offline():
        try:
            receipt = request.app.state.receipts[key]
            data = await asyncio.to_thread(atlas.read, key, receipt)
            return Response(
                data,
                media_type="image/jpeg",
                headers={
                    "X-Source-URL": url,
                    "X-Source-SHA256": receipt["sha256"],
                    "X-Acquired-At": receipt["acquired_at"],
                    "X-Tile-Mode": "offline",
                },
            )
        except (OSError, ValueError, KeyError, TypeError):
            raise HTTPException(503, "Verified local imagery unavailable") from None
    cache = request.app.state.tiles
    entry = cache.get(url)
    if entry is None or monotonic() >= entry[0]:
        try:
            async with asyncio.timeout(12):
                data = await download(request.app.state.imagery, url)
                digest = atlas.validate(data)
        except (httpx.HTTPError, TimeoutError, ValueError):
            raise HTTPException(503, "NASA reference imagery unavailable") from None
        entry = (
            monotonic() + TTL,
            data,
            {
                "X-Source-URL": url,
                "X-Source-SHA256": digest,
                "X-Acquired-At": datetime.now(UTC).isoformat(timespec="seconds"),
            },
        )
        cache[url] = entry
        if len(cache) > MAX_TILES:
            cache.popitem(last=False)
    cache.move_to_end(url)
    return Response(entry[1], media_type="image/jpeg", headers=entry[2])
