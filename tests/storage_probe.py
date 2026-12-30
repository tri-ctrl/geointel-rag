"""Verify POST /documents and the configured S3 bucket without indexing."""

import hashlib
from contextlib import contextmanager
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from app import jobs, security, storage
from app.ingestion import verify
from app.main import app
from tests.report_audit import original, sessions


def check():
    headers, access = sessions()["analyst-a"]
    # A separate key protects existing objects even if the report is already indexed.
    key = f"storage-checks/{uuid4()}/report.pdf"
    with TestClient(app) as api, security.direct_connection() as conn:
        report, path, _ = original(api)
        raw = path.read_bytes()
        sha = verify(report["url"], raw)

        @contextmanager
        def connection():
            with conn.transaction():
                yield conn

        # The real API and worker cannot see the uncommitted probe job.
        with (
            conn.transaction(force_rollback=True),
            patch.object(security, "connect", side_effect=connection),
            patch.object(storage, "object_key", return_value=key),
            patch.object(jobs, "schedule") as schedule,
        ):
            response = api.post(
                "/documents",
                headers=headers,
                data={"source": report["url"]},
                files={"file": (path.name, raw, "application/pdf")},
            ).raise_for_status()
            job = response.json()
            with security.db(access):
                if job["duplicate"]:
                    # Duplicate submission deliberately skips S3. Still test a fresh write.
                    storage.store(access, sha, raw)
                try:
                    assert response.status_code == 202 and job["sha256"] == sha
                    assert schedule.call_count == int(not job["duplicate"])
                    result = storage.read(access, sha)
                    if hashlib.sha256(result).hexdigest() != sha:
                        raise SystemExit("Storage checksum mismatch")
                finally:
                    storage.client().delete_object(Bucket=storage.BUCKET, Key=key)
            print(
                "POST /documents", response.status_code, "duplicate", job["duplicate"]
            )
    print("Private app bucket write, read and cleanup passed.", len(result), "bytes")


if __name__ == "__main__":
    check()
