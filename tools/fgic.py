"""Operator-only FGIC layer 50 acquisition. No user-supplied network targets."""

import argparse
import hashlib
import json
import math
import os
import uuid
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import psycopg

from app.gis import FIRST, LAST, META, SOURCE, viewport

RAW = Path("data/raw/fgic")
APPROVAL = Path("/run/fgic-approval")
FIELDS = [
    "OBJECTID",
    "AWS_STATION_ID",
    "AWS_Name_En",
    "AWS_DATE",
    "AWS_YEAR",
    "AWS_Month",
]
LAYER = "https://nsdi.fgic.gov.ae/publishing/rest/services/Environment/Atlas_Environment_EN/MapServer/50"


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def day(value):
    require(type(value) is int, "Expected ArcGIS timestamp in UTC milliseconds")
    return datetime.fromtimestamp(value / 1000, UTC).date()


def validate_metadata(raw):
    require(
        SOURCE["url"] == LAYER and META["url"] == LAYER + "?f=pjson",
        "Unexpected origin",
    )
    require(
        len(raw) == META["bytes"] and digest(raw) == META["sha256"],
        "Layer metadata changed. Review source again.",
    )
    info = json.loads(raw)
    require(
        info["id"] == 50
        and info["serviceItemId"] == META["service_item"]
        and info["geometryType"] == "esriGeometryPoint",
        "Unexpected layer",
    )
    extent = info["extent"]
    require(
        info["sourceSpatialReference"]["wkid"] == META["source_epsg"] == 4326
        and extent["spatialReference"]["latestWkid"] == META["extent_epsg"] == 3857
        and [extent[k] for k in ("xmin", "ymin", "xmax", "ymax")] == META["extent"],
        "Unexpected projection or extent",
    )
    fields = {f["name"]: f["type"] for f in info["fields"]}
    require(
        set(FIELDS) <= fields.keys()
        and fields["AWS_DATE"] == "esriFieldTypeDate"
        and fields["OBJECTID"] == "esriFieldTypeOID",
        "Missing station schema",
    )
    time = info["timeInfo"]
    require(
        time["startTimeField"] == "AWS_DATE"
        and info["datesInUnknownTimezone"] is False
        and [day(t) for t in time["timeExtent"]] == [FIRST, LAST],
        "Unexpected observation period",
    )
    return info


def permission(folder):
    # The operator reviews the grant itself. The hash binds that review to the mounted document.
    if not (folder / "approval.json").is_file():
        raise ValueError(
            "Written FGIC authorization required. No feature request made."
        )
    grant = json.loads((folder / "approval.json").read_text())
    require(
        grant["source"] == LAYER
        and grant["metadata_sha"] == META["sha256"]
        and grant["database_storage"] is True
        and grant["local_display"] is True,
        "Layer or use outside permission",
    )
    proof = (folder / "permission.pdf").read_bytes()
    require(
        proof.startswith(b"%PDF-") and digest(proof) == grant["permission_sha"],
        "Check the reviewed permission document",
    )
    require(
        date.fromisoformat(grant["approved_until"]) >= datetime.now(UTC).date(),
        "Permission expired",
    )
    return grant


def retain(raw):
    sha = digest(raw)
    RAW.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = RAW / (sha + ".json")
    if not path.exists():
        with path.open("xb") as out:
            out.write(raw)
        path.chmod(0o400)
    require(
        not path.is_symlink() and digest(path.read_bytes()) == sha,
        "Stored bytes differ",
    )
    return sha


def fetch(client, url, params):
    with client.stream("GET", url, params=params) as response:
        response.raise_for_status()
        raw = bytearray()
        for chunk in response.iter_bytes():
            require(len(raw) + len(chunk) <= 8 * 1024 * 1024, "Oversized response")
            raw.extend(chunk)
    return bytes(raw)


def parse_page(data, ids, bounds):
    require(
        data.get("geometryType") == "esriGeometryPoint"
        and not data.get("exceededTransferLimit"),
        "Partial or non-point page",
    )
    crs = data["spatialReference"]
    require(
        crs["wkid"] == 4326 and crs.get("latestWkid", 4326) == 4326,
        "Unexpected feature CRS",
    )
    expected = set(ids)
    west, south, east, north = bounds
    rows = []
    for feature in data["features"]:
        attrs = feature["attributes"]
        point = feature["geometry"]
        oid, station, name, epoch, year, month = (attrs[k] for k in FIELDS)
        require(type(oid) is int and oid in expected, "Duplicate or unrequested object")
        expected.remove(oid)
        observed = day(epoch)
        require(
            FIRST <= observed <= LAST
            and type(month) in (float, int)
            and type(year) in (float, int)
            and (observed.year, observed.month) == (year, month),
            "Date or month mismatch",
        )
        require(
            type(station) in (float, int)
            and math.isfinite(station)
            and isinstance(name, str)
            and 0 < len(name.strip()) <= 100,
            "Missing station identity",
        )
        x, y = point["x"], point["y"]
        require(
            all(type(v) in (float, int) and math.isfinite(v) for v in (x, y))
            and west <= x <= east
            and south <= y <= north,
            "Point outside the published extent",
        )
        rows.append((oid, str(station), name.strip(), observed, x, y))
    require(not expected, "Incomplete feature page")
    return rows


def acquire(client, bounds):
    # The caller must validate permission and membership before any feature access.
    raw = fetch(client, LAYER, {"f": "pjson"})
    validate_metadata(raw)
    retain(raw)
    responses = []

    def query(params):
        raw = fetch(client, LAYER + "/query", {"f": "json", **params})
        data = json.loads(raw)
        require(
            "error" not in data and not data.get("exceededTransferLimit"),
            "FGIC rejected or truncated the request",
        )
        responses.append(
            {
                "params": params,
                "sha256": retain(raw),
                "acquired_at": datetime.now(UTC).isoformat(),
            }
        )
        return data

    ids = query({"where": "1=1", "returnIdsOnly": "true"})["objectIds"]
    require(
        isinstance(ids, list)
        and 0 < len(ids) <= 100000
        and all(type(n) is int for n in ids)
        and len(ids) == len(set(ids)),
        "Missing, duplicate or excessive object IDs",
    )
    ids.sort()
    rows = []
    for offset in range(0, len(ids), 100):
        batch = ids[offset : offset + 100]
        data = query(
            {
                "objectIds": ",".join(map(str, batch)),
                "outFields": ",".join(FIELDS),
                "returnGeometry": "true",
                "outSR": "4326",
            }
        )
        rows.extend(parse_page(data, batch, bounds))
    return rows, responses


def publish(grant):
    scope = tuple(grant[k] for k in ("owner", "tenant_id", "workspace_id"))
    with psycopg.connect("", row_factory=psycopg.rows.dict_row) as conn:
        require(
            conn.execute(
                """SELECT 1 FROM memberships WHERE owner=%s AND tenant_id=%s AND workspace_id=%s""",
                scope,
            ).fetchone(),
            "Unknown membership",
        )
        with httpx.Client(timeout=30, follow_redirects=False) as client:
            rows, responses = acquire(client, viewport(conn))
        acquired = datetime.now(UTC)
        require(
            acquired.date() <= date.fromisoformat(grant["approved_until"]),
            "Permission expired",
        )
        require(
            conn.execute(
                """SELECT 1 FROM memberships WHERE owner=%s AND tenant_id=%s AND workspace_id=%s FOR SHARE""",
                scope,
            ).fetchone(),
            "Membership revoked",
        )
        manifest = {
            "source": SOURCE,
            "permission_sha": grant["permission_sha"],
            "responses": responses,
            "outSR": 4326,
            "acquired_at": acquired.isoformat(),
        }
        sha = retain(json.dumps(manifest, sort_keys=True).encode())
        dates = [r[3] for r in rows]
        key = uuid.uuid4()
        conn.execute(
            """INSERT INTO station_imports(id,owner,tenant_id,workspace_id,source,metadata_sha,manifest_sha,
                    permission_sha,approved_until,acquired_at,first_date,last_date,records)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                key,
                *scope,
                LAYER,
                META["sha256"],
                sha,
                grant["permission_sha"],
                grant["approved_until"],
                acquired,
                min(dates),
                max(dates),
                len(rows),
            ),
        )
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO station_features(import_id,object_id,station_id,name,observed_on,geom)
                VALUES (%s,%s,%s,%s,%s,ST_SetSRID(ST_MakePoint(%s,%s),4326))""",
                [(key, *row) for row in rows],
            )
    print("Published", len(rows), "station records. Manifest SHA-256", sha)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--acquire", action="store_true")
    mode.add_argument(
        "--metadata",
        action="store_true",
        help="Check and retain only the public metadata",
    )
    args = parser.parse_args()
    os.umask(0o077)
    if args.acquire:
        publish(permission(APPROVAL))
    else:
        if args.metadata:
            with httpx.Client(timeout=30, follow_redirects=False) as client:
                raw = fetch(client, LAYER, {"f": "pjson"})
            validate_metadata(raw)
            retain(raw)
        else:
            validate_metadata((RAW / (META["sha256"] + ".json")).read_bytes())
        print("Verified FGIC layer metadata", META["sha256"], "No feature query.")


if __name__ == "__main__":
    try:
        main()
    except (
        ValueError,
        OSError,
        KeyError,
        TypeError,
        OverflowError,
        httpx.HTTPError,
        psycopg.Error,
    ) as exc:
        # Do not disclose network, database or permission details.
        reason = (
            str(exc)
            if type(exc) is ValueError
            else "Check permission, source format and service access."
        )
        raise SystemExit(f"INSUFFICIENT_DATA — {reason}") from None
