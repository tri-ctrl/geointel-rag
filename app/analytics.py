"""Deterministic comparisons of separately published UAE.Stat observations."""

import json
from datetime import date
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.security import Scope, db, scope

router = APIRouter()
SOURCE = next(
    r
    for r in json.loads(Path("data/sources.json").read_bytes())
    if r.get("id") == "uaestat-rain-3.7.0"
)
EXPORT = SOURCE["files"][0]
UNITS = {"RAIN_TOTAL": "mm", "RAINY_DAYS": "days"}
EXPOSURE = {
    "status": "INSUFFICIENT_DATA",
    "reason": "Verified flood footprints and infrastructure geometries are unavailable.",
}
UNAVAILABLE = {
    "status": "INSUFFICIENT_DATA",
    "reason": "No verified rainfall export is available in this workspace.",
    "exposure": EXPOSURE,
}


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    station: str = Field(pattern=r"^[A-Z]{2}WS$")
    period: str = Field(pattern=r"^[0-9]{4}(-(0[1-9]|1[0-2]))?$")

    @field_validator("period")
    @classmethod
    def calendar_period(cls, value):
        date.fromisoformat(value + ("-01-01" if len(value) == 4 else "-01"))
        return value


class Comparison(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    indicator: Literal["RAIN_TOTAL", "RAINY_DAYS"]
    first: Observation
    second: Observation

    @model_validator(mode="after")
    def comparable(self):
        if len(self.first.period) != len(self.second.period):
            raise ValueError("Choose two calendar months or two calendar years")
        if self.first == self.second:
            raise ValueError("Choose a different station or period")
        return self


def scoped_rows(access, sql, params=()):
    with db(access) as conn:
        if not conn.execute(
            "SELECT row_security_active('rainfall_observations') AS active"
        ).fetchone()["active"]:
            raise HTTPException(503, "Rainfall isolation unavailable")
        return conn.execute(sql, (*access.params, EXPORT["sha256"], *params)).fetchall()


@router.get("/analytics/rainfall")
def options(access: Annotated[Scope, Depends(scope)]):
    rows = scoped_rows(
        access,
        """
        SELECT station,station_name,array_agg(DISTINCT period) AS periods, count(*) AS n
        FROM rainfall_observations
        WHERE owner=%s AND tenant_id=%s AND workspace_id=%s AND source_sha=%s
        GROUP BY station,station_name ORDER BY station_name,station
    """,
    )
    if sum(row["n"] for row in rows) != SOURCE["observations"]:
        return UNAVAILABLE
    periods = sorted({p for row in rows for p in row["periods"]}, reverse=True)
    return {
        "status": "OK",
        "stations": [{"code": r["station"], "name": r["station_name"]} for r in rows],
        "monthly": [p for p in periods if len(p) == 7],
        "annual": [p for p in periods if len(p) == 4],
        "exposure": EXPOSURE,
    }


@router.post("/analytics/rainfall")
def compare(request: Comparison, access: Annotated[Scope, Depends(scope)]):
    first, second = request.first, request.second
    rows = scoped_rows(
        access,
        """
        SELECT station, station_name, period, unit, value, csv_row
        FROM rainfall_observations
        WHERE owner=%s AND tenant_id=%s AND workspace_id=%s AND source_sha=%s
          AND indicator=%s AND (station,period) IN ((%s,%s),(%s,%s))
    """,
        (request.indicator, first.station, first.period, second.station, second.period),
    )
    unit = UNITS[request.indicator]
    found = {(row["station"], row["period"]): row for row in rows}
    if not found:
        return {
            **UNAVAILABLE,
            "reason": "No verified rows for this selection in the current workspace.",
        }
    ordered = [found.get((part.station, part.period)) for part in (first, second)]
    missing = [
        part.model_dump()
        for part, row in zip((first, second), ordered, strict=True)
        if row is None
    ]
    if missing or len(found) != 2 or any(row["unit"] != unit for row in rows):
        return {
            "status": "INSUFFICIENT_DATA",
            "reason": (
                "The export has no observation for this station and period."
                if missing
                else "Two verified observations with matching units are required."
            ),
            "missing": missing,
            "source": SOURCE,
            "exposure": EXPOSURE,
        }
    left, right = ordered
    return {
        "status": "OK",
        "indicator": request.indicator,
        "unit": unit,
        "frequency": "annual" if len(first.period) == 4 else "monthly",
        "first": {**left, "value": str(left["value"])},
        "second": {**right, "value": str(right["value"])},
        "difference": str(left["value"] - right["value"]),
        "method": "First observation minus second, using published OBS_VALUE decimals. CSV row 1 is the header.",
        "source": SOURCE,
        "exposure": EXPOSURE,
        "limitations": "Calendar totals cannot establish storm rainfall, flood depth, extent or future probability.",
    }
