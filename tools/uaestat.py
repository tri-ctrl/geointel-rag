"""Verify a retained FCSC SDMX CSV offline and publish to one explicit membership."""

import argparse
import calendar
import csv
import hashlib
import io
import re
from decimal import Decimal
from pathlib import Path

import psycopg

from app.analytics import EXPORT, SOURCE, UNITS

CSV = Path("data/raw/open") / (EXPORT["sha256"] + ".csv")
HEADER = [
    "STRUCTURE",
    "STRUCTURE_ID",
    "ACTION",
    "MEASURE",
    "UNIT_MEASURE",
    "REF_AREA",
    "FREQ",
    "STATION",
    "CLIMATE_INDIC",
    "SOURCE_DETAIL",
    "TIME_PERIOD",
    "OBS_VALUE",
    "DECIMALS",
    "OBS_STATUS",
    "OBS_COMMENT",
    "UNIT_MULT",
]
CODES = {"AAWS", "ADWS", "AJWS", "DUWS", "FJWS", "RKWS", "SHWS", "UQWS"}
INDICATORS = {
    "RAIN_TOTAL: Rainfall": "MM: Milimetres",
    "RAINY_DAYS: Rainy Days": "NUMBER: Number",
}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def parse(raw):
    reader = csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
    require(
        [field.split(":")[0] for field in next(reader, [])] == HEADER,
        "Unexpected SDMX header",
    )
    records = []
    names = {}
    keys = set()
    for n, row in enumerate(reader, 2):
        require(len(row) == len(HEADER) and reader.line_num == n, "Invalid CSV row")
        require(
            row[:4]
            == ["DATAFLOW", SOURCE["dataflow"], "I", "RAIN: Rainfall Indicators"]
            and row[5] == "AE: UAE"
            and row[9] == "NCM: National Center of Meteorology"
            and row[12] in ("", "1: One")
            and not any(row[13:]),
            "Unreviewed series or flags",
        )
        require(
            row[8] in INDICATORS and row[4] == INDICATORS[row[8]],
            "Indicator and unit mismatch",
        )
        station, _, label = row[7].partition(": ")
        name = " ".join(label.split())
        require(
            station in CODES and name and names.setdefault(station, name) == name,
            "Unknown or inconsistent station",
        )
        indicator = row[8].split(":")[0]
        period, raw_value = row[10:12]
        if row[6] == "M: Monthly":
            require(
                re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", period),
                "Expected calendar month",
            )
            days = calendar.monthrange(*map(int, period.split("-")))[1]
        else:
            require(
                row[6] == "A: Annual" and re.fullmatch(r"[0-9]{4}", period),
                "Expected calendar year",
            )
            days = 366 if calendar.isleap(int(period)) else 365
        require(
            re.fullmatch(r"[0-9]+(\.[0-9]{1,2})?", raw_value), "Invalid observation"
        )
        value = Decimal(raw_value)
        if indicator == "RAINY_DAYS":
            require(value == int(value) and value <= days, "Invalid rainy-day count")
        key = (station, period, indicator)
        require(key not in keys, "Duplicate observation")
        keys.add(key)
        records.append((n, station, name, period, indicator, UNITS[indicator], value))

    # Validate the reviewed coverage independently. No fill, roll-up or unit conversion.
    periods = [str(y) for y in range(2017, 2026)] + [
        f"{y}-{m:02}" for y in range(2016, 2026) for m in range(1, 13)
    ]
    expected = {(s, p, i) for s in CODES for p in periods for i in UNITS}
    gaps = {("AJWS", f"2021-{m:02}", "RAIN_TOTAL") for m in range(1, 13)}
    require(
        keys == expected - gaps and len(records) == SOURCE["observations"],
        "Unexpected coverage",
    )
    return records


def verify():
    require(
        not CSV.is_symlink() and CSV.stat().st_size == EXPORT["bytes"],
        "Missing or changed CSV",
    )
    raw = CSV.read_bytes()
    require(hashlib.sha256(raw).hexdigest() == EXPORT["sha256"], "CSV checksum changed")
    return parse(raw)


def publish(scope, rows):
    with psycopg.connect("") as conn:
        require(
            conn.execute(
                "SELECT 1 FROM memberships WHERE owner=%s AND tenant_id=%s AND workspace_id=%s FOR UPDATE",
                scope,
            ).fetchone(),
            "Unknown membership",
        )
        key = (*scope, EXPORT["sha256"])
        query = """SELECT csv_row,station,station_name,period,indicator,unit,value
                 FROM rainfall_observations WHERE owner=%s AND tenant_id=%s AND workspace_id=%s
                 AND source_sha=%s ORDER BY csv_row"""
        existing = conn.execute(query, key).fetchall()
        if not existing:
            with conn.cursor().copy("""COPY rainfall_observations
                (owner,tenant_id,workspace_id,source_sha,csv_row,station,station_name,period,indicator,unit,value)
                FROM STDIN""") as copy:
                for row in rows:
                    copy.write_row((*key, *row))
        require(
            (existing or conn.execute(query, key).fetchall()) == rows,
            "Stored rows do not match original",
        )
    return "Already published" if existing else "Published"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publish", nargs=3, metavar=("OWNER", "TENANT", "WORKSPACE"))
    args = parser.parse_args()
    rows = verify()
    result = publish(args.publish, rows) if args.publish else "Verified"
    print(result, len(rows), "observations", EXPORT["sha256"])


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, csv.Error, psycopg.Error) as exc:
        message = (
            str(exc)
            if type(exc) is ValueError
            else "Check the reviewed CSV, database and operator access."
        )
        raise SystemExit("INSUFFICIENT_DATA — " + message) from None
