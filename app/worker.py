"""Celery transports opaque job IDs. PostgreSQL controls scheduling and identity."""

import os
from urllib.parse import quote
from uuid import UUID

import psycopg
from celery import Celery
from fastapi import HTTPException
from psycopg.rows import dict_row

from app.ingestion import process
from app.provider import offline
from app.security import Identity, Scope

password = quote(os.environ["REDIS_PASSWORD"], safe="")
queue = Celery("geointel", broker=f"redis://:{password}@redis:6379/0")
queue.conf.update(
    task_default_queue="ingestion-" + os.environ["PGDATABASE"],
    task_serializer="json",
    accept_content=["json"],
    task_ignore_result=True,
    worker_prefetch_multiplier=1,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    broker_transport_options={
        "socket_connect_timeout": 2,
        "socket_timeout": 3,
        "max_retries": 1,
    },
    task_publish_retry=False,
    task_time_limit=260,
    task_soft_time_limit=240,
    beat_schedule={
        "recover-ingestions": {
            "task": "geointel.recover",
            "schedule": 15.0,
            "options": {"expires": 15},
        }
    },
)


def dispatch_connection():
    return psycopg.connect(
        "",
        user="geo_dispatch",
        password=os.environ["DISPATCH_DB_PASSWORD"],
        row_factory=dict_row,
    )


@queue.task(name="geointel.ingest")
def ingest(job_id):
    if offline():
        return
    key = UUID(job_id)
    with dispatch_connection() as conn:
        row = conn.execute(
            "SELECT * FROM pending_ingestions WHERE id=%s", (key,)
        ).fetchone()
    if not row:
        return
    access = Scope(
        Identity(row["issuer"], row["subject"]),
        row["owner"],
        row["tenant_id"],
        row["workspace_id"],
    )
    try:
        process(access, key)
    except HTTPException as exc:
        if exc.status_code != 403:
            raise


@queue.task(name="geointel.recover")
def recover():
    if offline():
        return
    # Recover committed submissions even when the original broker publish failed.
    with dispatch_connection() as conn:
        rows = conn.execute(
            "SELECT id FROM pending_ingestions ORDER BY available_at LIMIT 16"
        ).fetchall()
    for row in rows:
        ingest.apply_async(args=[str(row["id"])], expires=60)
