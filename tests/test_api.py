"""Exercise the API against pgvector. Never contact a provider or touch user rows."""

import hashlib
import json
import math
import os
import re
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

from app import (
    citations,
    gis,
    ingestion,
    jobs,
    main,
    provider,
    retrieval,
    security,
    storage,
)
from tests.evaluate import dataset
from tools import fgic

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
        self.schedule = self.enterContext(patch.object(jobs.worker.ingest, "delay"))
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

    def ask(
        self, auth, question="What annual rainfall did Dubai Airport report in 2024?"
    ):
        return self.api.post(
            "/query?owner=analyst-a",
            headers=auth,
            json={"question": question, "user": "analyst-a"},
        )

    def history(self, auth):
        response = self.api.get("/history?owner=analyst-a", headers=auth)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        return response.json()

    def check_denial(self, auth, status):
        for response in (
            self.api.get("/history", headers=auth),
            self.api.post("/gis/stations", headers=auth, json={}),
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

    def test_sign_in_page_security_and_public_configuration(self):
        first = self.api.get("/")
        second = self.api.get("/")
        policy = first.headers["content-security-policy"]
        self.assertIn("frame-ancestors 'none'", policy)
        self.assertIn("default-src 'none'", policy)
        self.assertIn("base-uri 'none'", policy)
        self.assertNotIn("unsafe-inline", policy)
        self.assertNotIn("unsafe-eval", policy)
        nonce = re.search(r"script-src 'nonce-([^']+)'", policy)[1]
        self.assertEqual(first.text.count(f'nonce="{nonce}"'), 2)
        self.assertNotIn(nonce, second.text)
        self.assertEqual(first.headers["cache-control"], "no-store")
        self.assertEqual(first.headers["referrer-policy"], "no-referrer")
        self.assertEqual(first.headers["x-frame-options"], "DENY")
        self.assertEqual(first.headers["x-content-type-options"], "nosniff")
        self.assertIn("clipboard-read=()", first.headers["permissions-policy"])
        self.assertNotIn('type="password"', first.text)
        config = self.api.get("/auth/config").json()
        self.assertEqual(set(config), {"url", "realm", "clientId"})
        self.assertEqual(config["clientId"], security.CLIENT_ID)
        self.assertEqual(
            config["url"] + "/realms/" + config["realm"], os.environ["OIDC_ISSUER"]
        )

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

    def test_station_viewport_from_original_metadata_and_no_features(self):
        for auth in (self.a, self.review, self.b, self.secondary):
            response = self.api.post("/gis/stations", headers=auth, json={})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["cache-control"], "no-store")
            data = response.json()
            self.assertEqual(data["status"], "INSUFFICIENT_DATA")
            self.assertEqual(
                data["collection"], {"type": "FeatureCollection", "features": []}
            )
            self.assertIsNone(data["import"])
            # Independent spherical Mercator inverse on the two published extent corners.
            radius = 6378137
            for i, (coord, projected) in enumerate(
                zip(data["viewport"], gis.META["extent"], strict=True)
            ):
                radians = projected / radius
                reference = math.atan(math.sinh(radians)) if i % 2 else radians
                self.assertAlmostEqual(coord, math.degrees(reference), places=9)
            filtered = (
                self.api.post(
                    "/gis/stations",
                    headers=auth,
                    json={
                        "bbox": data["viewport"],
                        "start": gis.FIRST.isoformat(),
                        "end": gis.LAST.isoformat(),
                    },
                )
                .raise_for_status()
                .json()
            )
            self.assertEqual(filtered, data)
            self.assertEqual(self.history(auth), [])
        self.provider.embeddings.create.assert_not_called()
        self.chat.assert_not_called()

    def test_station_invalid_extent_dates_and_ownership_overrides(self):
        bounds = self.api.post("/gis/stations", headers=self.a, json={}).json()[
            "viewport"
        ]
        for payload in (
            {"bbox": bounds[:2]},
            {"bbox": list(reversed(bounds))},
            {"bbox": bounds[:2] * 2},
            {"bbox": gis.META["extent"]},
            {"bbox": list(map(str, bounds))},
            {"start": gis.LAST.isoformat(), "end": gis.FIRST.isoformat()},
            {"start": gis.META["acquired_at"]},
            {"end": None},
            {"owner": "analyst-b"},
            {"tenant_id": "secondary"},
            {"workspace_id": "review"},
        ):
            response = self.api.post("/gis/stations", headers=self.a, json=payload)
            self.assertEqual(response.status_code, 422)
            self.assertEqual(response.headers["cache-control"], "no-store")
        after = gis.META["acquired_at"][:10]
        result = (
            self.api.post(
                "/gis/stations", headers=self.a, json={"start": after, "end": after}
            )
            .raise_for_status()
            .json()
        )
        self.assertEqual(result["status"], "INSUFFICIENT_DATA")
        self.assertIn("date range", result["reason"])

    def test_station_policies_no_application_or_dispatch_writes(self):
        with security.db(self.access(self.a)) as conn:
            for table in ("station_imports", "station_features"):
                row = conn.execute(
                    """SELECT relrowsecurity AND relforcerowsecurity AND row_security_active(oid) AS restricted,
                    has_table_privilege('geo_app',oid,'INSERT,UPDATE,DELETE,TRUNCATE') AS writable,
                    has_table_privilege('geo_dispatch',oid,'SELECT,INSERT,UPDATE,DELETE') AS dispatch
                    FROM pg_class WHERE oid=%s::regclass""",
                    (table,),
                ).fetchone()
                self.assertEqual(
                    row, {"restricted": True, "writable": False, "dispatch": False}
                )
            self.assertIn(
                "USING gist",
                conn.execute(
                    "SELECT indexdef FROM pg_indexes WHERE indexname='station_area'"
                ).fetchone()["indexdef"],
            )
            self.assertEqual(
                conn.execute("SELECT count(*) AS n FROM station_features").fetchone()[
                    "n"
                ],
                0,
            )

    def test_station_permission_gate_precedes_network_and_database(self):
        with (
            patch.object(fgic, "APPROVAL", Path("/nonexistent")),
            patch("sys.argv", ["fgic", "--acquire"]),
            patch.object(fgic, "publish") as publish,
            patch.object(fgic, "fetch") as fetch,
            patch.object(fgic.os, "umask"),
        ):
            with self.assertRaisesRegex(ValueError, "Written FGIC authorization"):
                fgic.main()
            publish.assert_not_called()
            fetch.assert_not_called()

    @unittest.skipUnless(
        (fgic.RAW / (gis.META["sha256"] + ".json")).is_file(),
        "Mount the original FGIC layer metadata",
    )
    def test_station_original_metadata_integrity_and_incomplete_pages(self):
        raw = (fgic.RAW / (gis.META["sha256"] + ".json")).read_bytes()
        info = fgic.validate_metadata(raw)
        self.assertEqual(
            [fgic.day(t) for t in info["timeInfo"]["timeExtent"]], [gis.FIRST, gis.LAST]
        )
        with self.assertRaises(ValueError):
            fgic.validate_metadata(raw[:-1])
        with self.assertRaises(ValueError):
            fgic.day(None)
        with self.assertRaisesRegex(ValueError, "CRS"):
            fgic.parse_page(
                {
                    "geometryType": info["geometryType"],
                    "spatialReference": info["extent"]["spatialReference"],
                },
                [],
                [],
            )
        with self.assertRaisesRegex(ValueError, "Partial"):
            fgic.parse_page(
                {"geometryType": info["geometryType"], "exceededTransferLimit": True},
                [],
                [],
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

    @requires_report
    @patch.dict(os.environ, OPENAI_API_KEY="mock", FCSC_PROVIDER_ALLOWED="true")
    def test_lexical_search_rank_fusion_and_scope(self):
        self.index_upload(self.a, PDF.read_bytes())
        access = self.access(self.a)
        with security.db(access) as conn:
            hits = retrieval.full_text(conn, access, ["rainfall"])
            self.assertEqual(hits[0]["page"], ingestion.CHART["page"])
            self.assertEqual(retrieval.full_text(conn, access, []), [])
            self.assertTrue(
                conn.execute(
                    "SELECT to_regclass('chunks_search_gin') AS idx"
                ).fetchone()["idx"]
            )
            candidates = conn.execute(
                "SELECT id FROM chunks ORDER BY id LIMIT 2"
            ).fetchall()
            first, second = candidates
            ranked = retrieval.fuse([first, second, second], [second])
            self.assertEqual([row for row, _ in ranked], [second, first])
            self.assertAlmostEqual(
                ranked[0][1], 1 / (retrieval.RRF_K + 2) + 1 / (retrieval.RRF_K + 1)
            )
        # Identical vector distances put this page beyond the vector candidate limit.
        result = self.ask(self.a).raise_for_status().json()
        self.assertEqual(result["evidence"][0]["id"], hits[0]["id"])
        self.assertEqual(result["metrics"]["retrieval_method"], "hybrid")
        self.assertEqual(
            len({item["id"] for item in result["evidence"]}), retrieval.LIMIT
        )
        for auth in (self.review, self.b, self.secondary):
            other = self.access(auth)
            with security.db(other) as conn:
                self.assertEqual(retrieval.full_text(conn, other, ["rainfall"]), [])
                self.assertEqual(retrieval.full_text(conn, access, ["rainfall"]), [])

    @requires_report
    @patch.dict(os.environ, OPENAI_API_KEY="mock", FCSC_PROVIDER_ALLOWED="true")
    def test_validated_station_month_and_private_history(self):
        raw = PDF.read_bytes()
        self.index_upload(self.a, raw)
        hit = self.conn.execute(
            "SELECT * FROM chunks WHERE rainfall IS NOT NULL"
        ).fetchone()
        stations, months = hit["rainfall"]
        name, mm, days = next(
            station for station in stations if station[0] == "Dubai Airport"
        )
        month, mean = next(row for row in months if row[0] == "April")
        question = f"Give 2024 annual rainfall for {name} and the separate {month} monthly mean."
        options = citations.chart_rows(hit["rainfall"])
        claims = [
            {"id": hit["id"], "row": k}
            for k, v in options.items()
            if v.get("label") in (name, month)
        ]
        self.chat.return_value.choices[0].message.content = json.dumps(
            {"claims": claims}
        )
        response = self.ask(self.a, question).raise_for_status()
        self.assertEqual(response.headers["cache-control"], "no-store")
        result = response.json()
        self.assertEqual(result["metrics"]["citation_status"], "validated")
        self.assertEqual(result["metrics"]["cited_ids"], [hit["id"]])
        self.assertIn(
            f"{name} · 2024 annual rainfall {mm} mm, {days} rainy days.",
            result["answer"],
        )
        self.assertIn(f"{month} 2024 · mean rainfall {mean} mm.", result["answer"])
        self.assertEqual(result["answer"].count(f"[{hit['id']}]"), 2)
        self.assertNotIn("rainfall", result["evidence"][0])
        self.assertEqual(self.history(self.a)[0]["metrics"], result["metrics"])
        self.assertEqual(self.history(self.b), [])
        self.assertEqual(self.history(self.review), [])
        self.assertEqual(self.history(self.secondary), [])
        # The same two genuine rows cannot support a station-specific monthly value.
        ambiguous = (
            self.ask(self.a, f"What was the {month} rainfall at {name}?")
            .raise_for_status()
            .json()
        )
        self.assertEqual(ambiguous["answer"], "INSUFFICIENT_DATA")
        self.assertEqual(ambiguous["metrics"]["cited_ids"], [])

    @requires_report
    @patch.dict(os.environ, OPENAI_API_KEY="mock", FCSC_PROVIDER_ALLOWED="true")
    def test_all_reviewed_rainfall_rows_round_trip_with_retrieved_id(self):
        self.index_upload(self.a, PDF.read_bytes())
        hit = self.conn.execute(
            "SELECT id,page,rainfall FROM chunks WHERE rainfall IS NOT NULL"
        ).fetchone()
        self.assertEqual(hit["page"], ingestion.CHART["page"])
        stations, months = hit["rainfall"]
        claims = [
            {"id": hit["id"], "row": k}
            for k, row in citations.chart_rows(hit["rainfall"]).items()
            if row["kind"] != "overview"
        ]
        self.chat.return_value.choices[0].message.content = json.dumps(
            {"claims": claims}
        )
        result = (
            self.ask(
                self.a,
                "Give all 2024 annual station rainfall, rainy days and monthly means.",
            )
            .raise_for_status()
            .json()
        )
        self.assertIn(
            (hit["id"], hit["page"]), [(e["id"], e["page"]) for e in result["evidence"]]
        )
        year = ingestion.CHART["year"]
        expected = [
            *(
                f"{name} · {year} annual rainfall {mm} mm, {days} rainy days."
                for name, mm, days in stations
            ),
            *(f"{month} {year} · mean rainfall {mm} mm." for month, mm in months),
        ]
        self.assertEqual(
            result["answer"].removeprefix("FCSC · ").splitlines(),
            [f"{text} [{hit['id']}]" for text in expected],
        )

    @requires_report
    @patch.dict(os.environ, OPENAI_API_KEY="mock", FCSC_PROVIDER_ALLOWED="true")
    def test_invalid_foreign_and_partial_citations_are_never_published(self):
        raw = PDF.read_bytes()
        hits = []
        for auth in (self.a, self.secondary):
            self.index_upload(auth, raw)
            hits.append(
                self.conn.execute(
                    "SELECT * FROM chunks WHERE rainfall IS NOT NULL"
                ).fetchone()
            )
        own, foreign = hits
        options = citations.chart_rows(own["rainfall"])
        station = next(
            k for k, v in options.items() if v.get("label") == "Dubai Airport"
        )
        correct = {"id": own["id"], "row": station}
        for payload in (
            "unverified output",
            json.dumps({"claims": [correct, {**correct, "id": foreign["id"]}]}),
            json.dumps({"claims": [{**correct, "row": True}]}),
            json.dumps({"claims": [{**correct, "row": len(options) + 1}]}),
            json.dumps({"claims": [{**correct, "row": 1}]}),
            json.dumps({"claims": [{**correct, "extra": "unverified output"}]}),
            json.dumps({"claims": [{"id": own["id"], "quote": own["body"][:60]}]}),
        ):
            self.chat.return_value.choices[0].message.content = payload
            result = self.ask(self.a).raise_for_status().json()
            self.assertEqual(result["answer"], "INSUFFICIENT_DATA")
            self.assertEqual(result["metrics"]["citation_status"], "rejected")
            self.assertEqual(result["metrics"]["cited_ids"], [])
        self.assertTrue(
            all(row["answer"] == "INSUFFICIENT_DATA" for row in self.history(self.a))
        )
        self.assertEqual(self.history(self.secondary), [])
        for field in ("source", "sha"):
            self.assertEqual(citations.prepare([{**own, field: ""}]), ([], {}))
        for malformed in (None, [], [own["rainfall"][0][:-1], own["rainfall"][1]]):
            self.assertEqual(citations.prepare([{**own, "rainfall": malformed}])[1], {})

    @requires_report
    @patch.dict(os.environ, OPENAI_API_KEY="mock", FCSC_PROVIDER_ALLOWED="true")
    def test_report_guards_and_exact_quote(self):
        self.index_upload(self.a, PDF.read_bytes())
        pages = {r["page"]: r for r in self.conn.execute("SELECT * FROM chunks")}
        cases = dataset(REPORT, {n: r["body"] for n, r in pages.items()})
        for case in cases:
            self.assertEqual(citations.unsupported(case["question"]), not case["pages"])
            if not case["pages"]:
                result = self.ask(self.a, case["question"]).raise_for_status().json()
                self.assertEqual(result["answer"], "INSUFFICIENT_DATA")
                self.assertEqual(result["metrics"]["citation_status"], "abstained")
        self.chat.assert_not_called()
        hit = pages[37]
        quote = "Number of Marine Reserves"
        question = "Which heading covers marine reserves?"
        for selected, status in ((quote, "validated"), (question, "rejected")):
            self.chat.return_value.choices[0].message.content = json.dumps(
                {"claims": [{"id": hit["id"], "quote": selected}]}
            )
            result = self.ask(self.a, question).raise_for_status().json()
            self.assertEqual(result["metrics"]["citation_status"], status)
            self.assertEqual(quote in result["answer"], status == "validated")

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

    @requires_report
    def test_extraction_limits_before_embedding(self):
        for setting in ("MAX_PAGES", "MAX_CHUNKS"):
            with (
                self.subTest(setting=setting),
                patch.object(ingestion, setting, 1),
                self.assertRaises(main.HTTPException) as failure,
            ):
                ingestion.extract(PDF.read_bytes())
            self.assertEqual(failure.exception.status_code, 400)
        self.provider.embeddings.create.assert_not_called()

    @requires_report
    def test_abandoned_claim_and_replay(self):
        raw = PDF.read_bytes()
        job = self.upload(self.a, raw).json()
        access = self.access(self.a)
        job_id = UUID(job["id"])
        self.assertEqual(ingestion.claim(access, job_id), 1)
        self.assertIsNone(ingestion.claim(access, job_id))
        self.conn.execute("UPDATE ingestion_jobs SET available_at=now()")
        self.assertEqual(ingestion.claim(access, job_id), 2)
        ingestion.index(access, job_id, 1, [])
        self.read.assert_not_called()
        self.assertEqual(
            self.api.get("/jobs/" + job["id"], headers=self.a).json()["status"],
            "RUNNING",
        )

    @requires_report
    def test_broker_failure_leaves_work_for_recovery(self):
        self.schedule.side_effect = jobs.OperationalError("offline")
        submitted = self.upload(self.a, PDF.read_bytes()).raise_for_status().json()
        self.schedule.assert_called_once_with(submitted["id"])
        job = self.api.get("/jobs/" + submitted["id"], headers=self.a).json()
        self.assertEqual(job["status"], "QUEUED")
        self.assertEqual(job["attempts"], 0)
