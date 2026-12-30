"""Private, source-specific weather station queries."""

import json
from datetime import date
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from psycopg.types.json import Jsonb
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictFloat,
    field_validator,
    model_validator,
)

from app.security import Scope, db, scope

router = APIRouter()
LAYERS = {
    s["id"]: s
    for s in json.loads(Path("data/sources.json").read_text())
    if s.get("id") in ("fgic-aws-50", "noaa-ghcnh-stations")
}
SOURCE = LAYERS["fgic-aws-50"]
META = SOURCE["metadata"]
FIRST, LAST = (date.fromisoformat(day) for day in META["time_extent"])
MAX_STATIONS = 1000
BOUND = Annotated[StrictFloat, Field(allow_inf_nan=False)]


class StationFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: Literal["fgic-aws-50", "noaa-ghcnh-stations"] = "fgic-aws-50"
    bbox: tuple[BOUND, BOUND, BOUND, BOUND] | None = None
    start: date = FIRST
    end: date = LAST

    @model_validator(mode="before")
    @classmethod
    def layer_defaults(cls, data):
        if isinstance(data, dict) and data.get("source_id") == "noaa-ghcnh-stations":
            start, end = LAYERS[data["source_id"]]["metadata"]["time_extent"]
            return {"start": start, "end": end, **data}
        return data

    @field_validator("start", "end", mode="before")
    @classmethod
    def calendar_day(cls, value):
        if (
            not isinstance(value, str)
            or len(value) != 10
            or value[4:5] != "-"
            or value[7:8] != "-"
        ):
            raise ValueError("Use YYYY-MM-DD")
        return date.fromisoformat(value)

    @model_validator(mode="after")
    def check_order(self):
        if self.start > self.end:
            raise ValueError("Start must be on or before end")
        if self.bbox is not None:
            west, south, east, north = self.bbox
            if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
                raise ValueError("Expected an ordered longitude and latitude extent")
        return self


def viewport(conn):
    # Derive the initial camera from the published service envelope, never from assumed UAE coordinates.
    return conn.execute(
        """
        SELECT ARRAY[ST_XMin(bounds),ST_YMin(bounds),ST_XMax(bounds),ST_YMax(bounds)] AS bbox
        FROM (SELECT ST_Transform(ST_MakeEnvelope(%s,%s,%s,%s,3857),4326) AS bounds) projected
        """,
        META["extent"],
    ).fetchone()["bbox"]


def features(conn, access, filters, bounds):
    # Use the same snapshot for the provenance, grant and matching station records.
    source = LAYERS[filters.source_id]
    metadata = source["metadata"]
    manifest = metadata.get("manifest_sha")
    result = conn.execute(
        """
        WITH authorized AS (
            SELECT id, acquired_at, manifest_sha, first_date, last_date
            FROM station_imports
            WHERE owner=%s AND tenant_id=%s AND workspace_id=%s AND source=%s AND metadata_sha=%s
                AND (%s::text IS NULL OR manifest_sha=%s)
            ORDER BY acquired_at DESC,id LIMIT 1
        )
        SELECT a.acquired_at, a.manifest_sha, a.first_date, a.last_date,
               CASE WHEN box IS NOT NULL THEN
                   ARRAY[ST_XMin(box),ST_YMin(box),ST_XMax(box),ST_YMax(box)] END AS viewport,
               p.station_id, p.name, p.observed_on, ST_AsGeoJSON(p.geom,15)::jsonb AS geometry
        FROM authorized a CROSS JOIN LATERAL (
            SELECT ST_Extent(geom) AS box FROM station_features WHERE import_id=a.id AND %s
        ) extent LEFT JOIN LATERAL (
            SELECT DISTINCT ON (station_id) station_id,name,observed_on,geom
            FROM station_features
            WHERE import_id=a.id AND observed_on BETWEEN %s AND %s
                AND (%s OR ST_Intersects(geom,ST_MakeEnvelope(%s,%s,%s,%s,4326)))
            ORDER BY station_id,observed_on DESC,object_id DESC LIMIT %s
        ) p ON true ORDER BY p.station_id
        """,
        (
            *access.params,
            source["url"],
            metadata["sha256"],
            manifest,
            manifest,
            filters.source_id == "noaa-ghcnh-stations",
            filters.start,
            filters.end,
            bounds is None,
            *(bounds or (None,) * 4),
            MAX_STATIONS + 1,
        ),
    ).fetchall()
    if not result:
        return [], None, None
    receipt = {
        k: result[0][k]
        for k in ("acquired_at", "manifest_sha", "first_date", "last_date")
    }
    return (
        [
            {
                "type": "Feature",
                "geometry": r["geometry"],
                "properties": {k: r[k] for k in ("station_id", "name", "observed_on")},
            }
            for r in result
            if r["geometry"] is not None
        ],
        receipt,
        result[0]["viewport"],
    )


def nearest_sites(conn, rows):
    """Measure only the returned NOAA sites, on the WGS84 ellipsoid."""
    if len(rows) < 2:
        return {}
    points = {row["properties"]["station_id"]: row["geometry"] for row in rows}
    distances = conn.execute(
        """WITH sites AS (
            SELECT key AS id, ST_GeomFromGeoJSON(value)::geography AS point
            FROM jsonb_each(%s)
        )
        SELECT DISTINCT ON (a.id) a.id, b.id AS other,
            ST_Distance(a.point,b.point,true) AS metres
        FROM sites a JOIN sites b ON b.id <> a.id
        ORDER BY a.id, metres, b.id""",
        (Jsonb(points),),
    ).fetchall()
    return {
        d["id"]: {"station_id": d["other"], "metres": d["metres"]} for d in distances
    }


@router.post("/gis/stations")
def stations(filters: StationFilter, access: Annotated[Scope, Depends(scope)]):
    with db(access) as conn:
        if not conn.execute("""SELECT row_security_active('station_imports')
            AND row_security_active('station_features') AS restricted""").fetchone()[
            "restricted"
        ]:
            raise HTTPException(503, "Station isolation unavailable")
        source = LAYERS[filters.source_id]
        first, last = map(date.fromisoformat, source["metadata"]["time_extent"])
        camera = viewport(conn) if filters.source_id == SOURCE["id"] else None
        bounds = filters.bbox or camera
        reason = None
        rows, receipt = [], None
        if filters.end < first or filters.start > last:
            reason = "Outside the published date range."
        elif camera and (
            bounds[2] < camera[0]
            or bounds[0] > camera[2]
            or bounds[3] < camera[1]
            or bounds[1] > camera[3]
        ):
            reason = "Outside the published station extent."
        else:
            rows, receipt, observed = features(conn, access, filters, bounds)
            camera = camera or observed
            if not receipt:
                reason = "No authorized station import in this workspace."
            elif len(rows) > MAX_STATIONS:
                rows = []
                reason = "Too many stations. Narrow the map area."
            elif not rows:
                reason = "No verified stations match this area and date range."
        nearest = (
            nearest_sites(conn, rows)
            if filters.source_id == "noaa-ghcnh-stations"
            else {}
        )
    return {
        "nearest": nearest,
        "status": "INSUFFICIENT_DATA" if reason else "OK",
        "reason": reason,
        "viewport": camera,
        "source": source,
        "import": receipt,
        "collection": {"type": "FeatureCollection", "features": rows},
    }
