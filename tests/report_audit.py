"""Read-only checks for the two operator-managed GEO-001 development identities."""

import hashlib
import json
import re
import sys
from functools import cache
from pathlib import Path

import pymupdf

from app.main import sources
from app.security import db, resolve, verify_token


def original(api):
    report = next(item for item in sources() if item["kind"] == "report")
    registry = api.get("/sources").raise_for_status().json()
    if report not in registry:
        raise SystemExit("Running API registry differs from the test image.")
    path = Path("data/raw") / (report["sha256"] + ".pdf")
    raw = path.read_bytes()
    if (
        len(raw) != report["bytes"]
        or hashlib.sha256(raw).hexdigest() != report["sha256"]
    ):
        raise SystemExit("Original PDF size or SHA-256 mismatch.")
    with pymupdf.open(stream=raw, filetype="pdf") as pdf:
        pages = {p.number + 1: p.get_text().strip() for p in pdf}
    if len(pages) != report["pages"] or not all(pages.values()):
        raise SystemExit("Unexpected page count or missing page text.")
    print("Verified original", report["sha256"], len(pages), "text pages")
    return report, path, pages


@cache
def sessions():
    """Short-lived browser access tokens supplied through a private pipe."""
    if sys.stdin.isatty():
        raise SystemExit("Run through tests/browser.py to sign in with Keycloak.")
    try:
        supplied = json.load(sys.stdin)
    except ValueError:
        raise SystemExit(
            "Run through tests/browser.py to sign in with Keycloak."
        ) from None
    result = {}
    for name in ("analyst-a", "analyst-b"):
        token = supplied[name]
        access = resolve(verify_token(token), "development", "main")
        if access.owner != name:
            raise SystemExit("Unexpected owner for acceptance session")
        result[name] = (
            {
                "Authorization": "Bearer " + token,
                "X-Tenant-ID": access.tenant,
                "X-Workspace-ID": access.workspace,
            },
            access,
        )
    return result


def headers(name):
    return sessions()[name][0]


def histories(api):
    records = []
    for name in ("analyst-a", "analyst-b"):
        response = api.get("/history", headers=headers(name)).raise_for_status()
        assert response.headers["cache-control"] == "no-store"
        records.append({row["id"]: row for row in response.json()})
    assert records[0].keys().isdisjoint(records[1]), "Shared query ID across users"
    return records


def check_storage(api, report, pages, *, require_index):
    """Check exact document text, vector shape and history without another model call."""
    own, other = histories(api)
    with db(sessions()["analyst-b"][1]) as conn:
        count = conn.execute(
            "SELECT count(*) AS n FROM chunks WHERE owner=%s", ("analyst-b",)
        ).fetchone()["n"]
        if count:
            raise SystemExit(
                "Expected analyst-b to have an empty library. No rows changed."
            )
    with db(sessions()["analyst-a"][1]) as conn:
        rows = conn.execute(
            """SELECT id, source, sha, page, part, body, vector_dims(embedding) AS dims,
                      (embedding <=> embedding) AS distance, embedding::text AS vector
               FROM chunks WHERE owner=%s ORDER BY page,part""",
            ("analyst-a",),
        ).fetchall()
    if not rows and require_index:
        raise SystemExit("No indexed report for analyst-a. Persistence unverified.")
    if rows:
        assert len(rows) == len(pages), "Expected one chunk per page for this PDF"
        for number, row in enumerate(rows, 1):
            assert row["page"] == number and row["part"] == 0
            assert row["body"] == pages[number]
            assert row["source"] == report["url"] and row["sha"] == report["sha256"]
            assert row["dims"] == 1536 and abs(row["distance"]) < 1e-6
    print("Indexed chunks A/B", len(rows), count, "history A/B", len(own), len(other))
    # Compare before/after a restart without logging private rows or embeddings.
    for label, value in (("chunks", rows), ("histories", [own, other])):
        digest = hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
        print(label, "SHA-256", digest)
    return {
        r["id"]: {k: r[k] for k in ("id", "source", "sha", "page", "body")}
        for r in rows
    }


def check_answer(result, chunks, *, abstain):
    evidence = result["evidence"]
    assert evidence, "Expected retrieved evidence for the indexed owner"
    for item in evidence:
        assert chunks.get(item["id"]) == item, (
            "Evidence differs from the stored original"
        )
    answer = result["answer"].strip()
    if abstain:
        assert answer == "INSUFFICIENT_DATA", "Unsupported flood claim was not declined"
        return
    references = set()
    for group in re.findall(r"\[([^\]]*)\]", answer):
        assert re.fullmatch(r"\s*\d+(?:\s*,\s*\d+)*\s*", group), (
            "Invalid citation format"
        )
        references.update(int(n) for n in group.split(","))
    assert references, "Missing bracketed chunk citations"
    assert references <= {item["id"] for item in evidence}, "Citation outside retrieval"
    assert any(chunks[n]["page"] == 34 for n in references), "Missing rainfall page"
