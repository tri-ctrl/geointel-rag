"""Verify a pinned NOAA snapshot offline, then optionally publish station days."""

import argparse
import hashlib
import io
import json
import uuid
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import psycopg

RAW = Path("data/raw/open")
REVIEW = Path("data/reviews/noaa-april-2024.json")
SOURCE = next(
    s
    for s in json.loads(Path("data/sources.json").read_bytes())
    if s.get("id") == "noaa-ghcnh-stations"
)
META = SOURCE["metadata"]
FIRST, LAST = map(date.fromisoformat, META["time_extent"])


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def original(receipt, extension):
    path = RAW / (receipt["sha256"] + "." + extension)
    require(
        not path.is_symlink() and path.stat().st_size == receipt["bytes"],
        "Unexpected source size or path",
    )
    raw = path.read_bytes()
    require(digest(raw) == receipt["sha256"], "Source checksum changed")
    return raw


def inventory(review):
    files = {item["sha256"]: item for item in SOURCE["files"]}
    codes = original(files[review["country_codes_sha256"]], "txt")
    require(
        any(line.strip() == b"AE United Arab Emirates" for line in codes.splitlines()),
        "Country code mismatch",
    )
    country = original(files[review["station_list_sha256"]], "txt").decode("ascii")
    sites = {}
    for line in country.splitlines():
        if line.startswith("AE"):
            require(line[:11] not in sites, "Ambiguous station ID")
            sites[line[:11]] = (
                line[41:71].strip(),
                Decimal(line[21:30]),
                Decimal(line[12:20]),
            )
    counts = {}
    stream = io.BytesIO(original(files[review["inventory_sha256"]], "txt"))
    require(next(stream).split()[5] == b"APR", "Unknown inventory format")
    for line in stream:
        if not line.startswith(b"AE"):
            continue
        station, year, *months = line.decode("ascii").split()
        if year == "2024" and int(months[3]) > 0:
            require(
                station in sites and station not in counts, "Inconsistent inventory"
            )
            counts[station] = int(months[3])
    require(counts.keys() == review["ghcnh"].keys(), "Unreviewed station coverage")
    return sites, counts


def report_days(raw, station, site, count):
    """Use real UTC report dates only. Never extract or infer rainfall."""
    stream = io.BytesIO(raw)
    columns = next(stream).split(b"|", 11)[:10]
    require(
        columns
        == b"STATION Station_name DATE Year Month Day Hour Minute LATITUDE LONGITUDE".split(),
        "Unexpected report schema",
    )
    days = set()
    matched = 0
    for line in stream:
        fields = line.split(b"|", 10)
        require(
            len(fields) == 11 and fields[0].decode() == station, "Wrong station file"
        )
        if not fields[2].startswith(b"2024-04-"):
            continue
        day = datetime.fromisoformat(fields[2].decode()).date()
        require(
            day == date(*map(int, fields[3:6])) and FIRST <= day <= LAST,
            "Conflicting report dates",
        )
        position = (
            fields[1].decode().strip(),
            Decimal(fields[9].decode()),
            Decimal(fields[8].decode()),
        )
        require(position == site, "Station location differs from inventory")
        days.add(day)
        matched += 1
    require(days and matched == count, "April inventory count mismatch")
    return sorted(days)


def covers(entry):
    span = entry["date"]
    end = span["endDate"]
    return date.fromisoformat(span["beginDate"][:10]) <= FIRST and (
        end == "Present" or date.fromisoformat(end[:10]) >= LAST
    )


def corroborate(station, site, history, collection):
    """Use the actual GeoJSON point only where both historical sources agree."""
    stations = [
        r
        for r in history
        if any(
            i["idType"] == "GHCNH" and i["id"] == station and covers(i)
            for i in r.get("identifiers", [])
        )
    ]
    if len(stations) != 1:
        return None
    record = stations[0]
    location = record["location"]
    countries = [r["country"] for r in location["geoInfo"]["countries"] if covers(r)]
    pairs = [r for r in location["latLonPairs"] if covers(r)]
    codes = [
        i["id"] for i in record["identifiers"] if i["idType"] == "ICAO" and covers(i)
    ]
    if (
        countries != ["UNITED ARAB EMIRATES"]
        or len(pairs) != 1
        or codes != [station[-4:]]
    ):
        return None
    candidates = [f for f in collection if f["properties"]["icaoId"] == codes[0]]
    if len(candidates) != 1 or candidates[0]["properties"]["country"] != "AE":
        return None
    feature = candidates[0]
    point = feature["geometry"]
    require(
        feature["type"] == "Feature" and point["type"] == "Point",
        "Expected a station point",
    )
    lon, lat = (Decimal(str(value)) for value in point["coordinates"])
    require(-180 <= lon <= 180 and -90 <= lat <= 90, "Invalid GeoJSON")
    for published, key, value in zip(
        site[1:], ("longitude_dec", "latitude_dec"), (lon, lat), strict=True
    ):
        historical = Decimal(pairs[0][key])
        if historical.quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP
        ) != published or any(
            v.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP) != value
            for v in (historical, published)
        ):
            return None
    return lon, lat


def verify():
    raw = REVIEW.read_bytes()
    require(digest(raw) == META["manifest_sha"], "Unreviewed manifest")
    review = json.loads(raw)
    require(
        review["source_id"] == SOURCE["id"]
        and review["station_list_sha256"] == META["sha256"]
        and review["period"] == META["time_extent"]
        and review["time_zone"] == "UTC",
        "Review scope changed",
    )
    sites, counts = inventory(review)
    history = json.loads(original(review["homr"], "json"))["stationCollection"][
        "stations"
    ]
    geo = json.loads(original(review["awc"], "geojson"), parse_float=Decimal)
    require(
        geo["type"] == "FeatureCollection" and "crs" not in geo,
        "Unknown spatial reference",
    )
    rows = []
    accepted = []
    for station, receipt in sorted(review["ghcnh"].items()):
        site = sites[station]
        days = report_days(original(receipt, "psv"), station, site, counts[station])
        point = corroborate(station, site, history, geo["features"])
        if point is not None:
            accepted.append(station)
            rows.extend((station, site[0], day, *point) for day in days)
    require(
        rows
        and accepted == review["accepted"]
        and counts.keys() - set(accepted) == review["excluded"].keys(),
        "Station decisions differ from review",
    )
    return review, rows


def publish(scope, review, rows):
    licenses = digest(json.dumps(review["licenses"], sort_keys=True).encode())
    receipts = [review["homr"], review["awc"], *review["ghcnh"].values()]
    acquired = max(item["acquired_at"] for item in receipts)
    dates = [r[2] for r in rows]
    with psycopg.connect("") as conn:
        require(
            conn.execute(
                "SELECT 1 FROM memberships WHERE owner=%s AND tenant_id=%s AND workspace_id=%s FOR SHARE",
                scope,
            ).fetchone(),
            "Unknown membership",
        )
        result = conn.execute(
            """
            INSERT INTO station_imports(id,owner,tenant_id,workspace_id,source,metadata_sha,
                manifest_sha,permission_sha,approved_until,acquired_at,first_date,last_date,records)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'infinity',%s,%s,%s,%s)
            ON CONFLICT(owner,tenant_id,workspace_id,source,manifest_sha) DO NOTHING RETURNING id
        """,
            (
                uuid.uuid4(),
                *scope,
                SOURCE["url"],
                META["sha256"],
                META["manifest_sha"],
                licenses,
                acquired,
                min(dates),
                max(dates),
                len(rows),
            ),
        ).fetchone()
        if result:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO station_features(import_id,object_id,station_id,name,observed_on,geom)
                    VALUES (%s,%s,%s,%s,%s,ST_SetSRID(ST_MakePoint(%s,%s),4326))
                """,
                    [(result[0], i, *row) for i, row in enumerate(rows, 1)],
                )
        stored = conn.execute(
            """
            SELECT f.station_id,f.name,f.observed_on,ST_X(f.geom),ST_Y(f.geom)
            FROM station_features f JOIN station_imports s ON f.import_id=s.id
            WHERE (s.owner,s.tenant_id,s.workspace_id,s.source,s.manifest_sha,s.metadata_sha,s.permission_sha,s.records)
                  = (%s,%s,%s,%s,%s,%s,%s,%s) ORDER BY f.object_id
        """,
            (
                *scope,
                SOURCE["url"],
                META["manifest_sha"],
                META["sha256"],
                licenses,
                len(rows),
            ),
        ).fetchall()
        require(
            stored == [(s, n, d, float(x), float(y)) for s, n, d, x, y in rows],
            "Stored points differ from source",
        )
    return "Published" if result else "Already published"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publish", nargs=3, metavar=("OWNER", "TENANT", "WORKSPACE"))
    args = parser.parse_args()
    review, rows = verify()
    status = publish(args.publish, review, rows) if args.publish else "Verified"
    print(
        status,
        len(rows),
        "station days for",
        len(review["accepted"]),
        "stations",
        META["manifest_sha"],
    )


if __name__ == "__main__":
    try:
        main()
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        ArithmeticError,
        psycopg.Error,
    ):
        raise SystemExit(
            "INSUFFICIENT_DATA — check pinned originals, station dates, locations and database access."
        ) from None
