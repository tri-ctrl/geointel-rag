"""Claim a durable job and publish all verified chunks in one transaction."""

import hashlib
import json
from pathlib import Path

import psycopg
import pymupdf
from billiard.exceptions import SoftTimeLimitExceeded
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException
from psycopg.types.json import Jsonb

from app import storage
from app.provider import TransientProviderError, embed, offline
from app.security import db
from tools.fcsc_rainfall import DATA, REVIEW, reviewed_rows

CHART = json.loads((DATA / REVIEW).read_text())

MAX_ATTEMPTS = 3
MAX_PAGES = 300
MAX_CHUNKS = 512


def sources():
    return json.loads(Path("data/sources.json").read_text())


def rainfall_rows(raw, source, sha):
    if (source, sha) != (CHART["source_url"], CHART["source_sha256"]):
        return None
    report = next(s for s in sources() if s["url"] == source and s["kind"] == "report")
    return Jsonb(reviewed_rows(raw, report, CHART))


def verify(source, raw):
    allowed = {
        s["url"]: s["sha256"]
        for s in sources()
        if s["kind"] == "report" and s.get("sha256")
    }
    if source not in allowed:
        raise HTTPException(400, "Use a registered official report URL")
    if len(raw) > storage.MAX_BYTES:
        raise HTTPException(413, "File exceeds 20 MB")
    if not raw.startswith(b"%PDF"):
        raise HTTPException(400, "PDF required")
    sha = hashlib.sha256(raw).hexdigest()
    if sha != allowed[source]:
        raise HTTPException(400, "PDF checksum differs from the verified report")
    return sha


def extract(raw):
    rows = []
    try:
        with pymupdf.open(stream=raw, filetype="pdf") as doc:
            if len(doc) > MAX_PAGES:
                raise HTTPException(400, "Maximum 300 pages")
            for number, page in enumerate(doc, 1):
                text = page.get_text().strip()
                for part, start in enumerate(range(0, len(text), 1800)):
                    if len(rows) >= MAX_CHUNKS:
                        raise HTTPException(400, "Maximum 512 chunks")
                    rows.append((number, part, text[start : start + 2000]))
    except (RuntimeError, ValueError, pymupdf.FileDataError):
        raise HTTPException(400, "Unreadable PDF") from None
    if not rows:
        raise HTTPException(422, "No extractable text. OCR unavailable.")
    return rows


def claim(access, job_id):
    with db(access) as conn:
        row = conn.execute(
            """
            SELECT attempts FROM ingestion_jobs WHERE id=%s
            AND owner=%s AND tenant_id=%s AND workspace_id=%s
            AND status IN ('QUEUED','RETRYING','RUNNING') AND available_at <= now()
            FOR UPDATE SKIP LOCKED""",
            (job_id, *access.params),
        ).fetchone()
        if not row:
            return None
        if row["attempts"] >= MAX_ATTEMPTS:
            conn.execute(
                """UPDATE ingestion_jobs SET status='FAILED',updated_at=now(),
                error='Worker interrupted repeatedly. Retry manually.' WHERE id=%s""",
                (job_id,),
            )
            return None
        return conn.execute(
            """
            UPDATE ingestion_jobs SET status='RUNNING',attempts=attempts+1,error=NULL,
                updated_at=now(),available_at=now()+interval '5 minutes'
            WHERE id=%s RETURNING attempts""",
            (job_id,),
        ).fetchone()["attempts"]


def index(access, job_id, attempt, batches):
    with db(access) as conn:
        job = conn.execute(
            """SELECT source,sha256 FROM ingestion_jobs
            WHERE id=%s AND attempts=%s AND status='RUNNING' FOR UPDATE""",
            (job_id, attempt),
        ).fetchone()
        if not job:
            return
        sha = job["sha256"]
        raw = storage.read(access, sha)
        if verify(job["source"], raw) != sha:
            raise HTTPException(400, "Stored object integrity check failed")
        rows = extract(raw)
        chart = rainfall_rows(raw, job["source"], sha)
        stored = conn.execute(
            "SELECT page,part FROM chunks WHERE owner=%s AND tenant_id=%s AND workspace_id=%s AND sha=%s",
            (*access.params, sha),
        ).fetchall()
        existing = {(r["page"], r["part"]) for r in stored}
        pending = [row for row in rows if row[:2] not in existing]
        for start in range(0, len(pending), 32):
            # A revoked grant must prevent any further provider batches.
            if not conn.execute(
                "SELECT 1 FROM ingestion_jobs WHERE id=%s", (job_id,)
            ).fetchone():
                raise HTTPException(403, "Workspace access denied")
            batch = pending[start : start + 32]
            vectors = embed([r[2] for r in batch], batches)
            for (page, part, body), v in zip(batch, vectors, strict=True):
                conn.execute(
                    """INSERT INTO chunks(owner,tenant_id,workspace_id,source,sha,page,part,body,embedding,rainfall)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::vector,%s) ON CONFLICT DO NOTHING""",
                    (
                        *access.params,
                        job["source"],
                        sha,
                        page,
                        part,
                        body,
                        str(v),
                        chart if (page, part) == (CHART["page"], 0) else None,
                    ),
                )
        conn.execute(
            """UPDATE ingestion_jobs SET status='COMPLETED',updated_at=clock_timestamp(),
            chunks_processed=%s, chunks_reused=%s, embedding_batches=embedding_batches || %s
            WHERE id=%s""",
            (len(rows), len(rows) - len(pending), Jsonb(batches), job_id),
        )


def process(access, job_id):
    if offline():
        return
    attempt = claim(access, job_id)
    if not attempt:
        return
    batches = []
    try:
        index(access, job_id, attempt, batches)
        return
    except (BotoCoreError, ClientError):
        message, transient = "Private object storage unavailable.", True
    except HTTPException as exc:
        if exc.status_code == 403:
            raise
        message, transient = exc.detail, isinstance(exc, TransientProviderError)
    except (psycopg.Error, RuntimeError, ValueError, TypeError, SoftTimeLimitExceeded):
        message, transient = "Indexing failed. Check the worker configuration.", False
    retry = transient and attempt < MAX_ATTEMPTS
    with db(access) as conn:
        conn.execute(
            """UPDATE ingestion_jobs SET status=%s, error=%s,
            available_at=now()+make_interval(secs => %s), updated_at=clock_timestamp(),
            embedding_batches=embedding_batches || %s
            WHERE id=%s AND attempts=%s AND status='RUNNING'""",
            (
                "RETRYING" if retry else "FAILED",
                message,
                15 * 2 ** (attempt - 1),
                Jsonb(batches),
                job_id,
                attempt,
            ),
        )
