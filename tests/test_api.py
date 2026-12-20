"""Exercise the API against pgvector. Never contact a provider or touch user rows."""

import hashlib
import json
import os
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

import jwt
import psycopg
import pymupdf
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from app import ingestion, jobs, main, provider, security, storage

SUB_A = "d4da2566-ad7f-45c3-9b5a-79d630c6f101"
SUB_B = "d4da2566-ad7f-45c3-9b5a-79d630c6f102"

REPORT = next(entry for entry in main.sources() if entry["kind"] == "report")
PDF = Path("data/raw") / (REPORT["sha256"] + ".pdf")
requires_report = unittest.skipUnless(
    PDF.is_file(), "Mount the registered PDF in data/raw"
)


def bearer(value):
    return {
        "Authorization": "Bearer " + value,
        "X-Tenant-ID": "development",
        "X-Workspace-ID": "main",
    }


def unit_vectors(*, input, dimensions, model):
    # Deliberately identical distances for both users. Only SQL isolation can
    # prevent leakage. Never used for a semantic or model quality evaluation.
    assert dimensions == 1536
    return SimpleNamespace(
        data=[
            SimpleNamespace(index=i, embedding=[1.0] + [0.0] * (dimensions - 1))
            for i in range(len(input))
        ]
    )


class ApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.environ.get("PGDATABASE") != "geo003_test":
            raise RuntimeError("Run in the isolated geo003_test database per README")
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def setUp(self):
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "OPENAI_API_KEY": "",
                    "FCSC_PROVIDER_ALLOWED": "false",
                },
            )
        )
        self.api = self.enterContext(TestClient(main.app))
        self.keys = self.enterContext(patch.object(security, "jwks")).return_value
        self.keys.get_signing_key.return_value.key = self.key.public_key()
        self.a = self.signed()
        self.b = self.signed(sub=SUB_B)
        self.review = {**self.a, "X-Workspace-ID": "review"}
        self.secondary = {**self.b, "X-Tenant-ID": "secondary"}
        self.conn = security.connect()
        self.addCleanup(self.conn.close)
        self.addCleanup(self.conn.rollback)
        self.conn.execute("SELECT 1")

        @contextmanager
        def temporary_db():
            # Keep the real grants and RLS. Each simulated connection is a savepoint.
            with self.conn.transaction():
                yield self.conn

        self.enterContext(patch.object(security, "connect", side_effect=temporary_db))
        self.database = self.enterContext(patch.object(main, "db", wraps=security.db))
        self.schedule = self.enterContext(patch.object(jobs, "schedule"))
        self.store = self.enterContext(patch.object(storage, "store"))
        self.read = self.enterContext(
            patch.object(storage, "read", side_effect=lambda *_: PDF.read_bytes())
        )
        self.provider = self.enterContext(patch.object(provider, "OpenAI")).return_value
        self.provider.embeddings.create.side_effect = unit_vectors
        self.chat = self.provider.chat.completions.create
        self.chat.return_value.choices = [
            SimpleNamespace(message=SimpleNamespace(content="INSUFFICIENT_DATA"))
        ]

    def upload(self, auth, contents, source=REPORT["url"]):
        return self.api.post(
            "/documents",
            headers=auth,
            files={"file": ("report.pdf", contents, "application/pdf")},
            data={"source": source, "user": "analyst-b"},
        )

    def access(self, auth):
        identity = security.verify_token(auth["Authorization"].split()[1])
        return security.resolve(identity, auth["X-Tenant-ID"], auth["X-Workspace-ID"])

    def index_upload(self, auth, raw):
        submitted = self.upload(auth, raw)
        self.assertEqual(submitted.status_code, 202)
        job = submitted.json()
        ingestion.process(self.access(auth), UUID(job["id"]))
        return (
            self.api.get("/jobs/" + job["id"], headers=auth).raise_for_status().json()
        )

    def ask(self, auth):
        return self.api.post(
            "/query?owner=analyst-a",
            headers=auth,
            json={"question": "Is there evidence of inundation?", "user": "analyst-a"},
        )

    def history(self, auth):
        response = self.api.get("/history?owner=analyst-a", headers=auth)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        return response.json()

    def check_denial(self, auth, status):
        for response in (
            self.api.get("/history", headers=auth),
            self.ask(auth),
            self.upload(auth, b""),
        ):
            self.assertEqual(response.status_code, status)
            self.assertEqual(response.headers["cache-control"], "no-store")
        self.database.assert_not_called()
        self.store.assert_not_called()
        self.schedule.assert_not_called()
        self.provider.embeddings.create.assert_not_called()
        self.chat.assert_not_called()

    def signed(self, **changes):
        claims = {
            "sub": SUB_A,
            "iss": os.environ["OIDC_ISSUER"],
            "iat": int(time.time()),
            "exp": int(time.time()) + 60,
            "aud": security.AUDIENCE,
            "azp": security.CLIENT_ID,
            "typ": "Bearer",
        }
        claims.update(changes)
        return bearer(
            jwt.encode(claims, self.key, algorithm="RS256", headers={"kid": "test"})
        )

    def test_missing_malformed_invalid_expired_and_wrong_audience(self):
        for auth in (
            {},
            bearer("invalid"),
            bearer(
                jwt.encode(
                    {"sub": SUB_A},
                    "retired",
                    algorithm="HS256",
                    headers={"kid": "test"},
                )
            ),
            self.signed(exp=0),
            self.signed(iat=int(time.time()) + 600),
            self.signed(aud="other"),
            self.signed(sub=" "),
            self.signed(typ="ID"),
            self.signed(azp="other"),
            self.signed(iss="https://other.invalid"),
        ):
            self.check_denial(auth, 401)
        self.keys.get_signing_key.return_value.key = rsa.generate_private_key(
            public_exponent=65537, key_size=2048
        ).public_key()
        self.check_denial(self.a, 401)

    def test_jwks_outage_denies_access(self):
        self.keys.get_signing_key.side_effect = jwt.PyJWKClientConnectionError(
            "unavailable"
        )
        self.check_denial(self.a, 503)

    def test_denied_without_authentication_for_workspace_list(self):
        response = self.api.get("/workspaces")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.headers["www-authenticate"], "Bearer")
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(
            self.api.get("/workspaces", headers=self.signed(sub="unknown")).json(), []
        )

    def test_missing_mapping_cannot_be_replaced_by_an_owner_or_grant_claim(self):
        auth = self.signed(
            preferred_username="analyst-b", owner="analyst-b", tenant="secondary"
        )
        self.check_denial({**auth, "X-Tenant-ID": "secondary"}, 403)
        run = self.ask(auth).json()["id"]
        self.assertEqual(self.history(self.a)[0]["id"], run)
        self.assertEqual(self.history(self.b), [])
        self.assertEqual(self.conn.execute("select * from queries").fetchall(), [])

    def test_membership_required_before_data_or_provider(self):
        self.check_denial(
            self.signed(sub="unknown", preferred_username="analyst-a"), 403
        )
        self.check_denial({**self.a, "X-Tenant-ID": "secondary"}, 403)
        self.check_denial({**self.b, "X-Workspace-ID": "review"}, 403)
        self.check_denial({"Authorization": self.a["Authorization"]}, 400)
        scopes = self.api.get("/workspaces", headers=self.a)
        self.assertEqual(scopes.headers["cache-control"], "no-store")
        self.assertEqual(
            [(r["tenant_id"], r["workspace_id"]) for r in scopes.json()],
            [("development", "main"), ("development", "review")],
        )

    def test_same_subject_history_split_and_unfiltered_rls(self):
        for own, other in ((self.a, self.review), (self.b, self.secondary)):
            run = self.ask(own).json()["id"]
            self.assertEqual(len(self.history(own)), 1)
            self.assertEqual(
                self.conn.execute("select count(*) n from queries").fetchone()["n"], 1
            )
            self.assertEqual(self.history(other), [])
            self.assertEqual(self.conn.execute("select * from queries").fetchall(), [])
            self.assertEqual(
                self.conn.execute(
                    "UPDATE queries SET status='FAILED' WHERE id=%s", (run,)
                ).rowcount,
                0,
            )
            self.assertEqual(self.history(own)[0]["status"], "COMPLETED")

    def test_role_cannot_bypass_or_write_outside_scope(self):
        role = self.conn.execute(
            """SELECT current_user, rolsuper, rolbypassrls, rolcreaterole, rolcreatedb
               FROM pg_roles WHERE rolname=current_user"""
        ).fetchone()
        self.assertEqual(role.pop("current_user"), "geo_app")
        self.assertFalse(any(role.values()))
        self.assertEqual(self.conn.execute("SELECT * FROM memberships").fetchall(), [])
        self.ask(self.a).raise_for_status()
        for sql in (
            "INSERT INTO memberships VALUES ('analyst-a','secondary','main')",
            "UPDATE queries SET owner='analyst-b'",
            "ALTER TABLE queries DISABLE ROW LEVEL SECURITY",
            "SET ROLE postgres",
            "SET ROLE geo_keycloak",
            "DELETE FROM chunks",
            "INSERT INTO queries SELECT gen_random_uuid(),'analyst-b',question,answer,evidence,status,created_at,tenant_id,workspace_id FROM queries",
            "INSERT INTO queries SELECT gen_random_uuid(),owner,question,answer,evidence,status,created_at,tenant_id,'review' FROM queries",
        ):
            with (
                self.subTest(sql=sql),
                self.assertRaises(psycopg.errors.InsufficientPrivilege),
                self.conn.transaction(),
            ):
                self.conn.execute(sql)
        self.conn.rollback()
        self.assertEqual(self.conn.execute("SELECT * FROM principals").fetchall(), [])

    def test_source_and_file_validation_before_provider(self):
        for response in (
            self.upload(self.a, b"", "unregistered"),
            self.upload(self.a, b""),
            self.upload(self.a, b"%PDF"),
        ):
            self.assertEqual(response.status_code, 400)
        self.database.assert_not_called()
        self.provider.embeddings.create.assert_not_called()

    def test_empty_library_and_private_history(self):
        run = self.ask(self.a)
        self.assertEqual(run.status_code, 200)
        self.assertEqual(run.headers["cache-control"], "no-store")
        self.assertEqual(run.json()["answer"], "INSUFFICIENT_DATA")
        self.assertEqual(run.json()["evidence"], [])
        self.assertEqual(self.history(self.b), [])
        history = self.history(self.a)
        self.assertEqual([r["id"] for r in history], [run.json()["id"]])
        self.assertEqual(history[0]["status"], "COMPLETED")
        self.provider.embeddings.create.assert_not_called()
        self.chat.assert_not_called()

    @requires_report
    def test_provider_disabled(self):
        raw = PDF.read_bytes()
        failed = self.index_upload(self.a, raw)
        self.assertEqual(failed["status"], "FAILED")
        self.assertIn("not configured", failed["error"])
        with patch.dict(os.environ, OPENAI_API_KEY="disabled"):
            failed = self.index_upload(self.b, raw)
            self.assertIn("disabled", failed["error"])
        self.provider.embeddings.create.assert_not_called()
        self.assertEqual(self.conn.execute("SELECT * FROM chunks").fetchall(), [])

    @requires_report
    @patch.dict(os.environ, OPENAI_API_KEY="mock", FCSC_PROVIDER_ALLOWED="true")
    def test_document_isolation_deduplication_and_retrieval(self):
        raw = PDF.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), REPORT["sha256"])
        with pymupdf.open(stream=raw, filetype="pdf") as doc:
            original = {p.number + 1: p.get_text().strip() for p in doc}
        job = self.index_upload(self.a, raw)
        self.assertEqual(job["status"], "COMPLETED")
        self.assertEqual(job["chunks_processed"], len(original))
        self.assertEqual(job["sha256"], REPORT["sha256"])
        duplicate = self.upload(self.a, raw).json()
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(duplicate["id"], job["id"])
        ingestion.process(self.access(self.a), UUID(job["id"]))
        self.assertEqual(self.provider.embeddings.create.call_count, 2)
        self.store.assert_called_once()
        self.schedule.assert_called_once()
        self.read.assert_called_once()
        rows = self.conn.execute(
            "SELECT owner,page,body FROM chunks ORDER BY page"
        ).fetchall()
        self.assertEqual(len(rows), REPORT["pages"])
        self.assertEqual({r["owner"] for r in rows}, {"analyst-a"})
        self.assertEqual({r["page"]: r["body"] for r in rows}, original)
        with (
            self.assertRaises(psycopg.errors.InsufficientPrivilege),
            self.conn.transaction(),
        ):
            self.conn.execute(
                """INSERT INTO chunks (owner,tenant_id,workspace_id,source,sha,page,part,body,embedding)
                   SELECT 'analyst-b',tenant_id,workspace_id,source,sha,page,part,body,embedding
                   FROM chunks LIMIT 1"""
            )
        self.provider.embeddings.create.reset_mock()
        self.assertEqual(self.ask(self.b).json()["evidence"], [])
        self.assertEqual(self.ask(self.review).json()["evidence"], [])
        self.assertEqual(self.conn.execute("SELECT * FROM chunks").fetchall(), [])
        self.provider.embeddings.create.assert_not_called()
        self.chat.assert_not_called()
        self.assertEqual(self.history(self.a), [])
        self.assertEqual(self.index_upload(self.b, raw)["status"], "COMPLETED")
        self.assertEqual(self.ask(self.secondary).json()["evidence"], [])
        self.assertEqual(self.conn.execute("SELECT * FROM chunks").fetchall(), [])
        self.assertEqual(self.index_upload(self.secondary, raw)["chunks_reused"], 0)
        secondary_ids = {r["id"] for r in self.conn.execute("SELECT id FROM chunks")}
        self.assertEqual(len(secondary_ids), REPORT["pages"])
        for name, auth, other in (
            ("analyst-a", self.a, self.b),
            ("analyst-b", self.b, self.a),
        ):
            result = self.ask(auth).json()
            evidence = result["evidence"]
            self.assertEqual(len(evidence), 6)
            ids = {
                r["id"]
                for r in self.conn.execute(
                    "SELECT id FROM chunks WHERE owner=%s", (name,)
                )
            }
            self.assertTrue(ids.isdisjoint(secondary_ids))
            for item in evidence:
                self.assertIn(item["id"], ids)
                self.assertEqual(item["body"], original[item["page"]])
                self.assertEqual(item["sha"], REPORT["sha256"])
                self.assertEqual(item["source"], REPORT["url"])
            sent = json.loads(self.chat.call_args.kwargs["messages"][-1]["content"])
            self.assertEqual(sent["evidence"], evidence)
            self.assertIn(result["id"], [r["id"] for r in self.history(auth)])
            self.assertNotIn(result["id"], [r["id"] for r in self.history(other)])

    @requires_report
    @patch.dict(os.environ, OPENAI_API_KEY="mock", FCSC_PROVIDER_ALLOWED="true")
    def test_partial_embeddings_rollback_and_failed_query_is_private(self):
        def incomplete(**kwargs):
            return (
                unit_vectors(**kwargs)
                if len(kwargs["input"]) == 32
                else SimpleNamespace(data=[])
            )

        raw = PDF.read_bytes()
        self.provider.embeddings.create.side_effect = incomplete
        failed = self.index_upload(self.a, raw)
        self.assertEqual(failed["status"], "FAILED")
        self.assertEqual(self.conn.execute("SELECT * FROM chunks").fetchall(), [])
        self.provider.embeddings.create.side_effect = unit_vectors
        retry = self.api.post("/jobs/" + failed["id"] + "/retry", headers=self.a)
        self.assertEqual(retry.status_code, 202)
        ingestion.process(self.access(self.a), UUID(failed["id"]))
        self.chat.side_effect = RuntimeError("private provider error")
        response = self.ask(self.a)
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("private provider error", response.text)
        self.assertEqual(self.history(self.a)[0]["status"], "FAILED")
        self.assertEqual(self.history(self.b), [])

    @requires_report
    def test_private_jobs_stream_retry_and_worker_scope(self):
        submission = self.upload(self.b, PDF.read_bytes())
        self.assertEqual(submission.status_code, 202)
        job = submission.json()
        self.assertEqual(job["status"], "QUEUED")
        path = "/jobs/" + job["id"]
        for other in (self.a, self.secondary):
            self.assertEqual(self.api.get("/jobs", headers=other).json(), [])
            self.assertEqual(self.api.get("/usage", headers=other).json(), [])
            for result in (
                self.api.get(path, headers=other),
                self.api.post(path + "/retry", headers=other),
                self.api.get(path + "/events", headers=other),
            ):
                self.assertEqual(result.status_code, 404)
                self.assertEqual(result.headers["cache-control"], "no-store")
            ingestion.process(self.access(other), UUID(job["id"]))
        self.read.assert_not_called()
        self.assertEqual(
            self.api.post(path + "/retry", headers=self.b).status_code, 409
        )
        self.assertEqual(self.api.get(path + "/events").status_code, 401)
        self.assertEqual(
            self.api.get(
                path, headers={**self.a, "X-Tenant-ID": "secondary"}
            ).status_code,
            403,
        )
        self.assertEqual(
            self.api.get(
                path + "/events", headers={**self.b, "X-Workspace-ID": "review"}
            ).status_code,
            403,
        )
        ingestion.process(self.access(self.b), UUID(job["id"]))
        event = self.api.get(path + "/events", headers=self.b)
        self.assertTrue(event.headers["content-type"].startswith("text/event-stream"))
        self.assertEqual(event.headers["cache-control"], "no-store")
        self.assertEqual(json.loads(event.text.split("data: ")[1])["status"], "FAILED")
        self.assertEqual(self.api.get(path, headers=self.b).json()["attempts"], 1)

    @requires_report
    def test_integrity_and_object_key_separation(self):
        original = PDF.read_bytes()
        self.read.side_effect = lambda *_: original[:-1]
        failed = self.index_upload(self.a, original)
        self.assertIn("checksum", failed["error"])
        self.provider.embeddings.create.assert_not_called()
        self.assertEqual(self.conn.execute("SELECT * FROM chunks").fetchall(), [])
        keys = {
            storage.object_key(self.access(auth), REPORT["sha256"])
            for auth in (self.a, self.review, self.b, self.secondary)
        }
        self.assertEqual(len(keys), 4)

    @requires_report
    def test_retry_budget_and_duplicate_delivery(self):
        self.read.side_effect = storage.ClientError(
            {"Error": {"Code": "ServiceUnavailable"}}, "GetObject"
        )
        job = self.index_upload(self.a, PDF.read_bytes())
        self.assertEqual(job["status"], "RETRYING")
        access = self.access(self.a)
        job_id = UUID(job["id"])
        ingestion.process(access, job_id)
        self.assertEqual(self.read.call_count, 1)
        for attempt in (2, 3):
            self.conn.execute("UPDATE ingestion_jobs SET available_at=now()")
            ingestion.process(access, job_id)
            self.assertEqual(self.read.call_count, attempt)
        job = self.api.get("/jobs/" + str(job_id), headers=self.a).json()
        self.assertEqual((job["status"], job["attempts"]), ("FAILED", 3))
        self.provider.embeddings.create.assert_not_called()

    @requires_report
    @patch.dict(os.environ, OPENAI_API_KEY="mock", FCSC_PROVIDER_ALLOWED="true")
    def test_usage_scoped_to_models_owner_and_workspace(self):
        self.index_upload(self.a, PDF.read_bytes())
        self.ask(self.a).raise_for_status()
        usage = self.api.get("/usage", headers=self.a).raise_for_status().json()
        self.assertEqual(
            [(m["operation"], m["responses"]) for m in usage],
            [("embedding", 3), ("generation", 1)],
        )
        self.assertTrue(all(m["input_tokens"] is None for m in usage))
        self.assertEqual(self.api.get("/usage", headers=self.b).json(), [])
        self.assertEqual(self.api.get("/usage", headers=self.review).json(), [])
        self.assertIn("generation_ms", self.history(self.a)[0]["metrics"])

    def test_upload_size_limit_before_storage(self):
        self.assertEqual(
            self.upload(self.a, b"%PDF" + bytes(storage.MAX_BYTES)).status_code, 413
        )
        self.store.assert_not_called()
        self.schedule.assert_not_called()

    @requires_report
    def test_storage_failure_rolls_back_job(self):
        self.store.side_effect = storage.ClientError(
            {"Error": {"Code": "AccessDenied"}}, "PutObject"
        )
        self.assertEqual(self.upload(self.a, PDF.read_bytes()).status_code, 503)
        self.schedule.assert_not_called()
        self.assertEqual(self.api.get("/jobs", headers=self.a).json(), [])
