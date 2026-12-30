"""Workspace-scoped ingestion submission, status, usage and change streams."""

import asyncio
import json
import time
from typing import Annotated
from uuid import UUID, uuid4

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
from kombu.exceptions import OperationalError
from redis.exceptions import RedisError
from starlette.concurrency import run_in_threadpool

from app import operations, storage, worker
from app.ingestion import verify
from app.provider import require_online
from app.security import Scope, db, scope

router = APIRouter()
Access = Annotated[Scope, Depends(scope)]
IngestionAccess = Annotated[Scope, Depends(operations.quota("ingestion"))]
FIELDS = """id, source, sha256, status, attempts, created_at, updated_at, error,
            chunks_processed, chunks_reused, embedding_batches"""
SELECT = f"SELECT {FIELDS} FROM ingestion_jobs WHERE owner=%s AND tenant_id=%s AND workspace_id=%s"


def schedule(job_id):
    try:
        worker.ingest.delay(str(job_id))
    except (OperationalError, OSError, RedisError):
        # The committed QUEUED row is also picked up by periodic recovery.
        pass


@router.post("/documents", status_code=202)
def submit(
    access: IngestionAccess,
    file: Annotated[UploadFile, File()],
    source: Annotated[str, Form()],
):
    require_online()
    raw = file.file.read(storage.MAX_BYTES + 1)
    sha = verify(source, raw)
    with db(access) as conn:
        created = conn.execute(
            """
            INSERT INTO ingestion_jobs (id,owner,tenant_id,workspace_id,source,sha256)
            VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id""",
            (uuid4(), *access.params, source, sha),
        ).fetchone()
        if created:
            try:
                storage.store(access, sha, raw)
            except (BotoCoreError, ClientError):
                raise HTTPException(
                    503, "Could not save the PDF to private storage."
                ) from None
        job = conn.execute(SELECT + " AND sha256=%s", (*access.params, sha)).fetchone()
    if created:
        schedule(job["id"])
    return {**job, "duplicate": not created}


@router.get("/jobs")
def recent(access: Access):
    with db(access) as conn:
        return conn.execute(
            SELECT + " ORDER BY updated_at DESC LIMIT 20", access.params
        ).fetchall()


@router.get("/jobs/{job_id}")
def status(job_id: UUID, access: Access):
    with db(access) as conn:
        job = conn.execute(SELECT + " AND id=%s", (*access.params, job_id)).fetchone()
    if not job:
        raise HTTPException(404, "Job not found")
    return job


@router.post("/jobs/{job_id}/retry", status_code=202)
def retry(job_id: UUID, access: IngestionAccess):
    require_online()
    with db(access) as conn:
        job = conn.execute(
            SELECT + " AND id=%s FOR UPDATE", (*access.params, job_id)
        ).fetchone()
        if not job:
            raise HTTPException(404, "Job not found")
        if job["status"] != "FAILED":
            raise HTTPException(409, "Only failed jobs can be retried")
        job = conn.execute(
            f"""UPDATE ingestion_jobs SET status='QUEUED',attempts=0,
                updated_at=now(),available_at=now(),error=NULL WHERE id=%s RETURNING {FIELDS}""",
            (job_id,),
        ).fetchone()
    schedule(job_id)
    return job


@router.get("/jobs/{job_id}/events")
def events(job_id: UUID, access: Access):
    first = status(job_id, access)

    async def stream():
        previous = None
        for tick in range(45):
            if time.time() >= access.identity.expires:
                break
            try:
                job = (
                    first
                    if not tick
                    else await run_in_threadpool(status, job_id, access)
                )
            except HTTPException:
                break
            if job != previous:
                yield "event: job\ndata: " + json.dumps(jsonable_encoder(job)) + "\n\n"
                previous = job
            elif tick % 10 == 0:
                yield ": keep-alive\n\n"
            if job["status"] in ("COMPLETED", "FAILED"):
                break
            await asyncio.sleep(1)

    return StreamingResponse(
        stream(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"}
    )


@router.get("/usage")
def usage(access: Access):
    """Aggregate only recorded model responses in the selected private scope."""
    with db(access) as conn:
        return conn.execute(
            """
            WITH runs AS (
                SELECT embedding_batches AS batches,NULL::jsonb AS chat FROM ingestion_jobs
                    WHERE owner=%s AND tenant_id=%s AND workspace_id=%s
                UNION ALL
                SELECT metrics->'embedding_batches',metrics FROM queries
                    WHERE owner=%s AND tenant_id=%s AND workspace_id=%s
            ), calls AS (
                SELECT 'embedding' AS operation,b AS data FROM runs, jsonb_array_elements(batches) b
                UNION ALL
                SELECT 'generation',chat FROM runs WHERE chat ? 'generation_ms'
            )
            SELECT operation,data->>'model' AS model,count(*) AS responses,
                sum((data->>'input_tokens')::bigint) AS input_tokens,
                sum((data->>'output_tokens')::bigint) AS output_tokens,
                sum((data->>'cached_tokens')::bigint) AS cached_tokens
            FROM calls GROUP BY operation,model ORDER BY operation,model""",
            (*access.params, *access.params),
        ).fetchall()
