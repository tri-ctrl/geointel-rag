import json
import os
import secrets
import uuid
from pathlib import Path
from time import perf_counter
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from openai import OpenAIError
from psycopg import OperationalError
from psycopg.types.json import Jsonb
from psycopg_pool import TooManyRequests
from pydantic import BaseModel, Field

from app import analytics, atlas, basemap, citations, gis, local_report, operations
from app.ingestion import sources
from app.jobs import router
from app.provider import (
    client,
    elapsed_ms,
    embed,
    offline,
    provider_error,
    require_online,
)
from app.retrieval import hybrid
from app.security import CLIENT_ID, Scope, db, scope, workspaces

app = FastAPI(title="GeoIntel AI", lifespan=operations.lifespan)
app.get("/health/ready", include_in_schema=False)(operations.ready)
app.add_exception_handler(OperationalError, operations.unavailable)
app.add_exception_handler(TooManyRequests, operations.unavailable)
app.mount("/vendor", StaticFiles(directory="vendor", check_dir=False), name="vendor")
app.get("/workspaces")(workspaces)
app.get("/sources")(sources)
app.include_router(router)
app.include_router(gis.router)
app.include_router(basemap.router)
app.include_router(analytics.router)
app.include_router(local_report.router)


@app.middleware("http")
async def no_store(request, call_next):
    if (
        request.url.path.rstrip("/") in ("/documents", "/local/report")
        and request.method == "POST"
    ):
        size = request.headers.get("content-length", "")
        if not size.isdecimal():
            return JSONResponse(
                {"detail": "Upload length required"},
                411,
                headers={"Cache-Control": "no-store"},
            )
        if len(size) > 10 or int(size) > 21 * 1024 * 1024:
            return JSONResponse(
                {"detail": "Upload exceeds request limit"},
                413,
                headers={"Cache-Control": "no-store"},
            )
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    if not request.url.path.startswith("/vendor/"):
        response.headers["Cache-Control"] = "no-store"
    return response


app.middleware("http")(operations.observe)


@app.get("/auth/config")
def auth_config():
    url, realm = os.environ["OIDC_ISSUER"].rsplit("/realms/", 1)
    return {"url": url, "realm": realm, "clientId": CLIENT_ID}


@app.get("/", response_class=HTMLResponse)
def home():
    nonce = secrets.token_urlsafe(24)
    issuer = urlsplit(os.environ["OIDC_ISSUER"])
    origin = f"{issuer.scheme}://{issuer.netloc}"
    template = Path(__file__).with_name("index.html").read_text(encoding="utf-8")
    return HTMLResponse(
        template.replace("__CSP_NONCE__", nonce)
        .replace("__MODE__", "offline" if offline() else "online")
        .replace(
            "__ATLAS__",
            json.dumps(
                {"world": atlas.WORLD, "detail": atlas.DETAIL, "bounds": atlas.bounds()}
            ),
        ),
        headers={
            "Content-Security-Policy": (
                "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
                f"script-src 'nonce-{nonce}' 'strict-dynamic' 'self'; "
                f"style-src 'nonce-{nonce}' 'self'; img-src 'self' data:; worker-src 'self'; "
                f"connect-src 'self' {origin}; form-action 'self' {origin}"
            ),
            "Permissions-Policy": "clipboard-read=(), camera=(), microphone=(), geolocation=()",
        },
    )


class Query(BaseModel):
    question: str = Field(min_length=1, max_length=4000)
    mode: Literal["offline", "online"] | None = None


def generate(question, evidence, rows, metrics):
    chat_started = perf_counter()
    # Keep full evidence for local citation validation. For chart questions the
    # provider needs only the matching verified row IDs and their text.
    payload = {"question": question, "evidence": evidence, "verified_rows": rows}
    if citations.RAIN.search(question) and len(rows) == 1:
        key, options = next(iter(rows.items()))
        selected = local_report.choose(question, options)
        if selected:
            payload["evidence"] = [
                {"id": item["id"], "page": item["page"]}
                for item in evidence
                if item["id"] == key
            ]
            rows = {key: {k: options[k] for k in selected}}
            payload["verified_rows"] = {key: {k: options[k]["text"] for k in selected}}
    result = client().chat.completions.create(
        model=os.getenv("LLM_MODEL", "gpt-4.1-mini"),
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": citations.INSTRUCTIONS},
            {
                "role": "user",
                "content": json.dumps(
                    payload, ensure_ascii=False, separators=(",", ":")
                ),
            },
        ],
        max_completion_tokens=1200,
    )
    metrics["generation_ms"] = elapsed_ms(chat_started)
    if isinstance(result.model, str):
        metrics["model"] = result.model
    if result.usage and isinstance(result.usage.prompt_tokens, int):
        metrics["input_tokens"] = result.usage.prompt_tokens
        metrics["output_tokens"] = result.usage.completion_tokens
        metrics["cached_tokens"] = getattr(
            result.usage.prompt_tokens_details, "cached_tokens", None
        )
    content = result.choices[0].message.content if result.choices else None
    answer, status, ids = citations.validate(content, question, evidence, rows)
    metrics.update(citation_status=status, cited_ids=ids)
    return answer


@app.post("/query")
def query(q: Query, access: Annotated[Scope, Depends(operations.quota("query"))]):
    if q.mode == "online":
        require_online()
    local = offline() or q.mode == "offline"
    started = perf_counter()
    metrics = {"embedding_batches": []}
    run = uuid.uuid4()
    with db(access) as c:
        c.execute(
            "INSERT INTO queries(id,owner,tenant_id,workspace_id,question,status) VALUES (%s,%s,%s,%s,%s,'RUNNING')",
            (run, *access.params, q.question),
        )
    try:
        evidence = []
        answer = citations.INSUFFICIENT
        metrics.update(citation_status="empty", cited_ids=[])
        count = 0
        if local:
            answer, evidence = local_report.search(q.question, access, metrics)
        else:
            with db(access) as c:
                count = c.execute(
                    "SELECT count(*) AS n FROM chunks WHERE owner=%s AND tenant_id=%s AND workspace_id=%s",
                    access.params,
                ).fetchone()["n"]
        if count:
            vector = embed([q.question], metrics["embedding_batches"])[0]
            retrieval_started = perf_counter()
            with db(access) as c:
                hits = hybrid(c, access, vector, q.question)
            evidence, rows = citations.prepare(hits)
            metrics["retrieval_ms"] = elapsed_ms(retrieval_started)
            metrics["retrieval_method"] = "hybrid"
            if not hits:
                raise HTTPException(403, "Evidence is no longer accessible")
            if (
                not evidence
                or citations.unsupported(q.question)
                or (citations.RAIN.search(q.question) and not rows)
            ):
                metrics["citation_status"] = "abstained"
            else:
                answer = generate(q.question, evidence, rows, metrics)
        metrics["server_ms"] = elapsed_ms(started)
        with db(access) as c:
            c.execute(
                "UPDATE queries SET answer=%s,evidence=%s::jsonb,status='COMPLETED',metrics=%s WHERE id=%s AND owner=%s AND tenant_id=%s AND workspace_id=%s",
                (answer, json.dumps(evidence), Jsonb(metrics), run, *access.params),
            )
        return {
            "id": str(run),
            "answer": answer,
            "evidence": evidence,
            "metrics": metrics,
        }
    except Exception as exc:
        with db(access) as c:
            c.execute(
                "UPDATE queries SET status='FAILED',metrics=%s WHERE id=%s AND owner=%s AND tenant_id=%s AND workspace_id=%s",
                (Jsonb(metrics), run, *access.params),
            )
        if isinstance(exc, HTTPException):
            raise
        if isinstance(exc, OpenAIError):
            raise provider_error(exc) from None
        raise HTTPException(
            502, "Query failed; check configuration and provider"
        ) from None


@app.get("/history")
def history(access: Annotated[Scope, Depends(scope)]):
    with db(access) as c:
        return c.execute(
            "SELECT id,question,answer,status,created_at,metrics FROM queries WHERE owner=%s AND tenant_id=%s AND workspace_id=%s ORDER BY created_at DESC LIMIT 100",
            access.params,
        ).fetchall()
