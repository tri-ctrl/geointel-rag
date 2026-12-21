"""Private FGIC station queries. The layer extent is camera metadata only."""

import json
from datetime import date
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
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
SOURCE = next(
    s
    for s in json.loads(Path("data/sources.json").read_text())
    if s.get("id") == "fgic-aws-50"
)
META = SOURCE["metadata"]
FIRST, LAST = (date.fromisoformat(day) for day in META["time_extent"])
MAX_STATIONS = 1000
BOUND = Annotated[StrictFloat, Field(allow_inf_nan=False)]


class StationFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bbox: tuple[BOUND, BOUND, BOUND, BOUND] | None = None
    start: date = FIRST
    end: date = LAST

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
    result = conn.execute(
        """
        WITH authorized AS (
            SELECT id, acquired_at, manifest_sha, first_date, last_date
            FROM station_imports
            WHERE owner=%s AND tenant_id=%s AND workspace_id=%s AND source=%s AND metadata_sha=%s
            ORDER BY acquired_at DESC,id LIMIT 1
        )
        SELECT a.acquired_at, a.manifest_sha, a.first_date, a.last_date,
               p.station_id, p.name, p.observed_on, ST_AsGeoJSON(p.geom,15)::jsonb AS geometry
        FROM authorized a LEFT JOIN LATERAL (
            SELECT DISTINCT ON (station_id) station_id,name,observed_on,geom
            FROM station_features
            WHERE import_id=a.id AND observed_on BETWEEN %s AND %s
                AND ST_Intersects(geom,ST_MakeEnvelope(%s,%s,%s,%s,4326))
            ORDER BY station_id,observed_on DESC,object_id DESC LIMIT %s
        ) p ON true ORDER BY p.station_id
        """,
        (
            *access.params,
            SOURCE["url"],
            META["sha256"],
            filters.start,
            filters.end,
            *bounds,
            MAX_STATIONS + 1,
        ),
    ).fetchall()
    if not result:
        return [], None
    receipt = {
        k: result[0][k]
        for k in ("acquired_at", "manifest_sha", "first_date", "last_date")
    }
    return [
        {
            "type": "Feature",
            "geometry": r["geometry"],
            "properties": {k: r[k] for k in ("station_id", "name", "observed_on")},
        }
        for r in result
        if r["geometry"] is not None
    ], receipt


@router.post("/gis/stations")
def stations(filters: StationFilter, access: Annotated[Scope, Depends(scope)]):
    with db(access) as conn:
        if not conn.execute("""SELECT row_security_active('station_imports')
            AND row_security_active('station_features') AS restricted""").fetchone()[
            "restricted"
        ]:
            raise HTTPException(503, "Station isolation unavailable")
        camera = viewport(conn)
        bounds = filters.bbox or camera
        reason = None
        rows, receipt = [], None
        if filters.end < FIRST or filters.start > LAST:
            reason = "Outside the published date range."
        elif (
            bounds[2] < camera[0]
            or bounds[0] > camera[2]
            or bounds[3] < camera[1]
            or bounds[1] > camera[3]
        ):
            reason = "Outside the published station extent."
        else:
            rows, receipt = features(conn, access, filters, bounds)
            if not receipt:
                reason = "No authorized station import in this workspace."
            elif len(rows) > MAX_STATIONS:
                rows = []
                reason = "Too many stations. Narrow the map area."
            elif not rows:
                reason = "No verified stations match this area and date range."
    return {
        "status": "INSUFFICIENT_DATA" if reason else "OK",
        "reason": reason,
        "viewport": camera,
        "source": SOURCE,
        "import": receipt,
        "collection": {"type": "FeatureCollection", "features": rows},
    }
