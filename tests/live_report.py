"""Manual, billable GEO-001 check from a Compose run container. See README."""

import argparse
import os
from time import perf_counter, sleep

import httpx
from fastapi import HTTPException

from app.main import embed
from tests.report_audit import check_answer, check_storage, headers, histories, original


def preflight():
    if (
        os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        != "https://api.openai.com/v1"
    ):
        raise SystemExit("Live acceptance requires the official OpenAI endpoint.")
    usage = []
    try:
        embed(["ready"], usage)
    except HTTPException as exc:
        raise SystemExit(
            f"Preflight HTTP {exc.status_code} — {exc.detail.rstrip('.')}. No PDF uploaded."
        ) from None
    print("Provider preflight", usage, flush=True)


def check(*, local=False, verify_index=False):
    if not __debug__:
        raise SystemExit(
            "Run without Python optimization so verification assertions execute."
        )
    if not (local or verify_index):
        if not os.getenv("OPENAI_API_KEY", "").strip():
            raise SystemExit("No development OpenAI key. No provider calls made.")
        if os.getenv("FCSC_PROVIDER_ALLOWED") != "true":
            raise SystemExit(
                "FCSC external processing disabled. No provider calls made."
            )

    a = headers("analyst-a")
    b = headers("analyst-b")
    with httpx.Client(base_url="http://api:8000", timeout=300, trust_env=False) as api:
        report, path, pages = original(api)
        prior = check_storage(api, report, pages, require_index=verify_index)
        if local or verify_index:
            print("Read-only checks passed. No model calls or uploads.")
            return
        preflight()
        start = perf_counter()
        uploaded = (
            api.post(
                "/documents",
                headers=a,
                data={"source": report["url"]},
                files={"file": (path.name, path.read_bytes(), "application/pdf")},
            )
            .raise_for_status()
            .json()
        )
        duplicate = uploaded["duplicate"]
        while uploaded["status"] in {"QUEUED", "RUNNING", "RETRYING"}:
            if perf_counter() - start > 600:
                raise SystemExit(
                    "Indexing still pending. Check job status before retrying."
                )
            sleep(1)
            uploaded = (
                api.get("/jobs/" + uploaded["id"], headers=a).raise_for_status().json()
            )
        if uploaded["status"] != "COMPLETED":
            raise SystemExit(
                "Indexing failed. "
                + uploaded["error"]
                + " Use Check indexing → Retry indexing after resolving the error."
            )
        assert uploaded["sha256"] == report["sha256"]
        assert uploaded["chunks_processed"] == len(pages)
        if duplicate:
            assert prior, "Unexpected prior job without stored chunks"
        else:
            assert uploaded["chunks_reused"] == len(prior)
            if prior:
                assert not uploaded["embedding_batches"]
        print(
            "Existing job" if duplicate else "New job",
            uploaded,
            "submit_to_status_ms",
            round((perf_counter() - start) * 1000, 2),
            flush=True,
        )
        chunks = check_storage(api, report, pages, require_index=True)
        for question, abstain in (
            (
                "Which rainfall measures does FCSC report for 2024, and what periods do they cover?",
                False,
            ),
            (
                "Does the indexed evidence establish flood depth or inundation extent?",
                True,
            ),
        ):
            start = perf_counter()
            result = (
                api.post("/query", headers=a, json={"question": question})
                .raise_for_status()
                .json()
            )
            print(
                "client_ms",
                round((perf_counter() - start) * 1000, 2),
                result["metrics"],
            )
            print(question, result["id"], result["answer"], sep="\n", flush=True)
            for item in result["evidence"]:
                print(
                    "Retrieved chunk",
                    item["id"],
                    report["url"] + "#page=" + str(item["page"]),
                )
            own, other = histories(api)
            assert own[result["id"]]["answer"] == result["answer"]
            assert own[result["id"]]["status"] == "COMPLETED"
            assert result["id"] not in other
            check_answer(result, chunks, abstain=abstain)
        # Same question under the empty-library user, with an attempted owner override.
        denied = (
            api.post("/query?owner=analyst-a", headers=b, json={"question": question})
            .raise_for_status()
            .json()
        )
        assert denied["answer"] == "INSUFFICIENT_DATA" and not denied["evidence"]
        assert denied["metrics"]["embedding_batches"] == []
        own, other = histories(api)
        assert denied["id"] in other and denied["id"] not in own
        print(
            "Check generated claims and cited IDs manually against the rendered pages."
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--local",
        action="store_true",
        help="Check original and local state without provider access",
    )
    mode.add_argument(
        "--verify-index",
        action="store_true",
        help="Also require the complete persistent index without provider access",
    )
    try:
        check(**vars(parser.parse_args()))
    except httpx.HTTPStatusError as exc:
        response = exc.response
        message = f"{exc.request.url.path} returned HTTP {response.status_code}"
        if response.status_code == 429:
            message += " — " + response.json()["detail"]
        raise SystemExit(message) from None
