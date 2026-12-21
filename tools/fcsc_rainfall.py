"""Local extraction of the reviewed English FCSC report, page 34 only."""

import argparse
import csv
import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import pymupdf

DATA = Path(__file__).resolve().parents[1] / "data"
REVIEW = "reviews/fcsc-rainfall-2024.json"


class InsufficientData(ValueError):
    """Missing or inconsistent evidence. Never release a partial table."""


def digest(data):
    return hashlib.sha256(data).hexdigest()


def verify_pdf(raw, report):
    if len(raw) != report["bytes"] or digest(raw) != report["sha256"]:
        raise InsufficientData("Original PDF size or SHA-256 differs from the registry")


def download(report, path):
    """Explicit acquisition only. No redirects or document-supplied links."""
    url = urlsplit(report["url"])
    if url.scheme != "https" or url.netloc != "fcsc.gov.ae":
        raise InsufficientData("Unexpected FCSC origin")
    path.parent.mkdir(parents=True, exist_ok=True)
    # Use the same HTTPS client as the original acquisition. Ignore curlrc,
    # forbid URL globbing and leave redirects disabled.
    with tempfile.NamedTemporaryFile(dir=path.parent) as f:
        response = subprocess.run(
            [
                "curl",
                "-q",
                "--globoff",
                "--proto",
                "=https",
                "--max-time",
                "90",
                "--max-filesize",
                str(report["bytes"]),
                "--fail",
                "--silent",
                "--output",
                f.name,
                "--write-out",
                "%{http_code} %{content_type}",
                "--",
                report["url"],
            ],
            check=False,
            capture_output=True,
            timeout=100,
        )
        status, _, content_type = response.stdout.partition(b" ")
        if (
            response.returncode
            or status != b"200"
            or content_type.split(b";")[0].lower() != b"application/pdf"
        ):
            raise InsufficientData(
                f"FCSC PDF unavailable (curl {response.returncode}, HTTP {status[:3]!r})"
            )
        acquired = datetime.now(UTC).isoformat(timespec="seconds")
        verify_pdf(f.read(report["bytes"] + 1), report)
        os.fchmod(f.fileno(), 0o444)
        os.fsync(f.fileno())
        os.link(f.name, path)
    return acquired


def section_rows(words, top, bottom):
    # PDF points in the reviewed page layout, never geographic coordinates.
    return sorted(
        (w for w in words if top <= w[1] < bottom),
        key=lambda w: (w[0] + w[2]) / 2,
    )


def center(word):
    return (word[0] + word[2]) / 2


def extract(words):
    """Associate numeric labels by column, independently of PDF stream order."""
    stations_mm = [w for w in section_rows(words, 130, 150) if w[4] != "Rainfall"]
    days = [w for w in section_rows(words, 235, 260) if w[4] not in ("Rainy", "Days")]
    means = section_rows(words, 365, 385)
    months = section_rows(words, 500, 525)
    for row, count, pattern in (
        (stations_mm, 8, r"\d+\.\d{2}"),
        (days, 8, r"\d+"),
        (means, 12, r"\d+\.\d"),
        (months, 12, r"[A-Za-z]+"),
    ):
        if len(row) != count or any(not re.fullmatch(pattern, w[4]) for w in row):
            raise InsufficientData("Missing, extra or invalid chart labels")

    labels = [[] for _ in stations_mm]
    for word in section_rows(words, 260, 300):
        column = min(
            range(len(labels)), key=lambda i: abs(center(stations_mm[i]) - center(word))
        )
        labels[column].append(word)
    stations = []
    for rain, day, label in zip(stations_mm, days, labels, strict=True):
        if not label or abs(center(rain) - center(day)) > 4:
            raise InsufficientData("Station column alignment failed")
        name = " ".join(w[4] for w in sorted(label, key=lambda w: (round(w[1]), w[0])))
        stations.append([name, rain[4], day[4]])
    monthly = []
    for month, value in zip(months, means, strict=True):
        if abs(center(month) - center(value)) > 4:
            raise InsufficientData("Monthly column alignment failed")
        monthly.append([month[4], value[4]])
    return stations, monthly


def reconcile(rows, expected):
    encoded = json.dumps(rows, separators=(",", ":")).encode()
    if digest(encoded) != expected:
        raise InsufficientData("Chart differs from the reviewed transcription")


def csv_bytes(columns, rows, report, review):
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(
        [*columns, "period", "pdf_page", "source_url", "sha256", "publisher"]
    )
    year = str(review["year"])
    for i, row in enumerate(rows, 1):
        period = f"{year}-{i:02d}" if columns[0] == "month" else year
        writer.writerow(
            [
                *row,
                period,
                review["page"],
                report["url"],
                report["sha256"],
                report["publisher"],
            ]
        )
    return out.getvalue().encode()


def reviewed_rows(raw, report, review):
    """Release only the two complete, independently reconciled chart arrays."""
    if (
        review["source_sha256"] != report["sha256"]
        or review["source_url"] != report["url"]
        or review["page"] != 34
        or review["year"] != 2024
        or review["station_columns"] != ["station", "annual_rainfall_mm", "rainy_days"]
        or review["month_columns"] != ["month", "mean_rainfall_mm"]
    ):
        raise InsufficientData("Unexpected review source, period, page or units")
    verify_pdf(raw, report)
    with pymupdf.open(stream=raw, filetype="pdf") as doc:
        if len(doc) != report["pages"] or doc.needs_pass:
            raise InsufficientData("Unexpected page count or encrypted PDF")
        page = doc[review["page"] - 1]
        text = " ".join(page.get_text().split())
        for title in (
            "Rainfall and Number of Rainy Days by Main Station",
            "Mean Rainfall Quantity by Month",
        ):
            if f"{title}, {review['year']} (mm)" not in text:
                raise InsufficientData("Chart heading, unit or period missing")
        stations, monthly = extract(page.get_text("words"))
    reconcile(stations, review["stations_sha256"])
    reconcile(monthly, review["months_sha256"])
    return stations, monthly


def tables(raw, report, review):
    stations, monthly = reviewed_rows(raw, report, review)
    return {
        "annual-stations.csv": csv_bytes(
            review["station_columns"], stations, report, review
        ),
        "monthly-means.csv": csv_bytes(
            review["month_columns"], monthly, report, review
        ),
    }


def run(data=DATA, *, fetch=False, check=False):
    review = json.loads((data / REVIEW).read_text())
    sources = json.loads((data / "sources.json").read_text())
    report = next(
        (
            s
            for s in sources
            if s["url"] == review["source_url"] and s["kind"] == "report"
        ),
        None,
    )
    if (
        not report
        or not re.fullmatch(r"[a-f0-9]{64}", report["sha256"])
        or report["sha256"] != review["source_sha256"]
    ):
        raise InsufficientData("This report version has no matching review")
    path = data / "raw" / (report["sha256"] + ".pdf")
    if path.is_symlink():
        raise InsufficientData("Refusing a symbolic link for the original")
    receipt = path.with_suffix(".acquired-at")
    if not path.exists() and fetch and not check:
        if receipt.exists():
            raise InsufficientData("Acquisition receipt exists but original is missing")
        acquired = download(report, path)
        with receipt.open("x") as f:
            f.write(acquired + "\n")
    if not path.is_file() or path.stat().st_mode & 0o222:
        raise InsufficientData("Read-only original PDF required")
    if path.stat().st_size != report["bytes"]:
        raise InsufficientData("Unexpected PDF size")
    files = tables(path.read_bytes(), report, review)
    acquired = (
        receipt.read_text().strip() if receipt.exists() else report["acquired_at"]
    )
    if datetime.fromisoformat(acquired).tzinfo is None:
        raise InsufficientData("Acquisition timestamp must include a time zone")
    manifest = {
        "source": report,
        "local_acquired_at": acquired,
        "page_url": f"{report['url']}#page={review['page']}",
        "review": review,
        "files": {
            name: {"sha256": digest(content), "rows": len(content.splitlines()) - 1}
            for name, content in files.items()
        },
    }
    files["manifest.json"] = (
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"
    ).encode()
    dest = data / "derived" / "fcsc-rainfall-2024" / report["sha256"]
    if not check and not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=dest.parent) as staging:
            for name, content in files.items():
                (Path(staging) / name).write_bytes(content)
            Path(staging).rename(dest)
    for name, content in files.items():
        if not (dest / name).is_file() or (dest / name).read_bytes() != content:
            raise InsufficientData(f"Missing or altered derived file: {name}")
    return dest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--download-if-missing",
        action="store_true",
        help="Fetch only the reviewed version from FCSC",
    )
    mode.add_argument(
        "--check",
        action="store_true",
        help="Verify existing files without writing or downloading",
    )
    args = parser.parse_args()
    try:
        print(run(fetch=args.download_if_missing, check=args.check))
    except (
        OSError,
        ValueError,
        KeyError,
        subprocess.TimeoutExpired,
        pymupdf.FileDataError,
    ) as exc:
        parser.exit(1, f"INSUFFICIENT_DATA — {exc}\n")
