"""Reproducible page retrieval comparison. Run via tests/browser.py."""

import argparse
import json
import math
import os
import re
from collections import Counter
from pathlib import Path
from statistics import median
from time import perf_counter

import httpx

from app.citations import unsupported
from app.ingestion import CHART, extract, rainfall_rows
from app.provider import embed
from app.retrieval import hybrid
from app.security import db
from tests.report_audit import original, sessions


def dataset(report, pages):
    labels = json.loads(Path("data/reviews/fcsc-retrieval.json").read_text())
    if (
        labels["source_url"] != report["url"]
        or labels["source_sha256"] != report["sha256"]
    ):
        raise ValueError("Unexpected evaluation source")
    seen = set()
    for case in labels["cases"]:
        if not case["question"].strip() or case["id"] in seen:
            raise ValueError("Invalid question or duplicate case")
        seen.add(case["id"])
        for page in case["pages"]:
            text = " ".join(pages[page].casefold().split())
            if labels["anchors"][str(page)].casefold() not in text:
                raise ValueError(f"Missing reviewed heading on page {page}")
    return labels["cases"]


def local_vectors(texts):
    """Build an offline vocabulary from the report alone. Never use for live search."""

    def counts(text):
        return Counter(re.findall(r"[a-z]+|[0-9]+", text.lower()))

    frequency = Counter(word for text in texts for word in counts(text))
    if len(frequency) > 1536:
        raise ValueError("Vocabulary exceeds the embedding column")
    weights = {
        t: math.log((len(texts) + 1) / (n + 1)) + 1
        for t, n in sorted(frequency.items())
    }

    def encode(text):
        terms = counts(text)
        values = [
            (1 + math.log(terms[t])) * w if t in terms else 0.0
            for t, w in weights.items()
        ]
        if not any(values):
            raise ValueError("No terms shared with the report")
        return values + [0.0] * (1536 - len(values))

    return encode


def fixture(conn, access, report, raw, questions):
    if os.environ["PGDATABASE"] != "geo003_test" or os.environ.get("OPENAI_API_KEY"):
        raise SystemExit(
            "Local comparison requires the isolated test database with no provider key"
        )
    if conn.execute("SELECT 1 FROM chunks LIMIT 1").fetchone():
        raise SystemExit("Existing scoped index. Refusing to mix embedding providers.")
    parts = extract(raw)
    encode = local_vectors([text for _, _, text in parts])
    chart = rainfall_rows(raw, report["url"], report["sha256"])
    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO chunks(owner,tenant_id,workspace_id,source,sha,page,part,body,embedding,rainfall)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::vector,%s)""",
            [
                (
                    *access.params,
                    report["url"],
                    report["sha256"],
                    n,
                    part,
                    t,
                    str(encode(t)),
                    chart if (n, part) == (CHART["page"], 0) else None,
                )
                for n, part, t in parts
            ],
        )
    return [encode(q) for q in questions]


def indexed_vectors(conn, report, pages, questions):
    stored = conn.execute(
        "SELECT source,sha,page,part,body FROM chunks ORDER BY page,part"
    ).fetchall()
    if len(stored) != len(pages) or any(
        (r["source"], r["sha"], r["page"], r["part"], r["body"])
        != (report["url"], report["sha256"], n, 0, pages[n])
        for n, r in enumerate(stored, 1)
    ):
        raise SystemExit(
            "INSUFFICIENT_DATA. A complete verified private index is required. No provider call."
        )
    batches = conn.execute(
        "SELECT embedding_batches FROM ingestion_jobs WHERE sha256=%s AND status='COMPLETED'",
        (report["sha256"],),
    ).fetchone()
    if not batches or {b["model"] for b in batches["embedding_batches"]} != {
        os.environ["EMBED_MODEL"]
    }:
        raise SystemExit("Index model unverified. No provider call.")
    if (
        os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        != "https://api.openai.com/v1"
    ):
        raise SystemExit("Evaluation requires the official OpenAI endpoint.")
    usage = []
    vectors = embed(questions, usage)
    print("Question embedding usage", usage)
    return vectors


def baseline(conn, access, vector, question):
    return conn.execute(
        """SELECT id,source,page,body,sha FROM chunks
        WHERE owner=%s AND tenant_id=%s AND workspace_id=%s
        ORDER BY embedding <=> %s::vector, id LIMIT 6""",
        (*access.params, str(vector)),
    ).fetchall()


def compare(conn, access, cases, vectors, methods):
    results = {name: [] for name in methods}
    for i, (case, vector) in enumerate(zip(cases, vectors, strict=True)):
        required = set(case["pages"])
        # Alternate execution order to avoid always warming caches for the same method.
        order = list(methods)
        if i % 2:
            order.reverse()
        for name in order:
            start = perf_counter()
            rows = methods[name](conn, access, vector, case["question"])
            elapsed = (perf_counter() - start) * 1000
            pages = [row["page"] for row in rows]
            rr = next((1 / n for n, p in enumerate(pages, 1) if p in required), 0)
            results[name].append(
                {
                    "case": case["id"],
                    "pages": pages,
                    "mrr@6": rr,
                    "ms": elapsed,
                    **{
                        f"recall@{k}": len(required.intersection(pages[:k]))
                        / len(required)
                        for k in (1, 3, 6)
                    },
                }
            )
    for name, values in results.items():
        scores = {
            key: round(sum(row[key] for row in values) / len(values), 4)
            for key in ("recall@1", "recall@3", "recall@6", "mrr@6")
        }
        scores["median_ms"] = round(median(row["ms"] for row in values), 3)
        print(name, len(values), scores)
        print(
            name, "top pages", json.dumps({row["case"]: row["pages"] for row in values})
        )


def run(indexed=False, baseline_only=False):
    _, access = sessions()["analyst-a"]
    with httpx.Client(base_url="http://api:8000", timeout=15, trust_env=False) as api:
        report, path, pages = original(api)
    cases = dataset(report, pages)
    positives = [case for case in cases if case["pages"]]
    questions = [case["question"] for case in positives]
    methods = {"vector": baseline}
    if not baseline_only:
        negatives = [case for case in cases if not case["pages"]]
        rejected = [c["id"] for c in negatives if unsupported(c["question"])]
        blocked = [c["id"] for c in positives if unsupported(c["question"])]
        print(
            "Abstention guard",
            len(rejected),
            "of",
            len(negatives),
            "false positives",
            blocked,
        )
        if blocked or len(rejected) != len(negatives):
            raise SystemExit("Unexpected abstention decisions")
        methods["hybrid"] = hybrid
    with db(access) as conn, conn.transaction(force_rollback=True):
        if indexed:
            vectors = indexed_vectors(conn, report, pages, questions)
        else:
            vectors = fixture(conn, access, report, path.read_bytes(), questions)
        print(
            "Evaluation space",
            os.environ["EMBED_MODEL"] if indexed else "local report TF-IDF",
        )
        compare(conn, access, positives, vectors, methods)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--indexed", action="store_true")
    parser.add_argument("--baseline-only", action="store_true")
    run(**vars(parser.parse_args()))
