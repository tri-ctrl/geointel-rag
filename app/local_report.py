"""Private, on-demand search of the registered FCSC original without a model."""

import base64
import json
import re
from time import perf_counter
from typing import Annotated

import pymupdf
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile

from app import citations, ingestion, operations, storage
from app.provider import elapsed_ms
from app.retrieval import terms
from app.security import Scope, db, scope
from tools.fcsc_rainfall import InsufficientData, reviewed_rows

router = APIRouter(prefix="/local/report")
Access = Annotated[Scope, Depends(scope)]
CHART = ingestion.CHART
REPORT = next(r for r in ingestion.sources() if r["url"] == CHART["source_url"])
SHA = REPORT["sha256"]


def original(access):
    # Neither a cloud job nor a failed upload grants access to an offline copy.
    try:
        raw = storage.read(access, SHA, local=True)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in {
            "NoSuchKey",
            "NoSuchBucket",
            "404",
        }:
            return None
        raise HTTPException(503, "Local report storage unavailable.") from None
    except BotoCoreError:
        raise HTTPException(503, "Local report storage unavailable.") from None
    ingestion.verify(REPORT["url"], raw)
    return raw


def reviewed(raw):
    try:
        return list(reviewed_rows(raw, REPORT, CHART))
    except InsufficientData:
        raise HTTPException(422, "Local report failed chart verification.") from None


@router.get("")
def status(access: Access):
    return {"available": original(access) is not None, "sha256": SHA}


@router.post("")
def save(
    access: Annotated[Scope, Depends(operations.quota("ingestion"))],
    file: Annotated[UploadFile, File()],
    source: Annotated[str, Form()],
):
    raw = file.file.read(storage.MAX_BYTES + 1)
    if ingestion.verify(source, raw) != SHA or source != REPORT["url"]:
        raise HTTPException(400, "Choose the reviewed FCSC report.")
    reviewed(raw)
    duplicate = original(access) is not None
    if not duplicate:
        try:
            with db(access):
                storage.store(access, SHA, raw, local=True)
        except (ClientError, BotoCoreError):
            raise HTTPException(503, "Could not save the local report.") from None
    return {"duplicate": duplicate, "pages": REPORT["pages"], "sha256": SHA}


@router.get("/{page}")
def preview(page: int, access: Access):
    if not 1 <= page <= REPORT["pages"]:
        raise HTTPException(404, "Page unavailable")
    raw = original(access)
    if raw is None:
        raise HTTPException(404, "Page unavailable")
    with pymupdf.open(stream=raw, filetype="pdf") as pdf:
        image = pdf[page - 1].get_pixmap(dpi=120).tobytes("png")
    return {"page": page, "sha256": SHA, "png": base64.b64encode(image).decode("ascii")}


# Limit automatic answers to reviewed chart labels and a small question vocabulary.
# Unknown places, dates, statistics and compound requests require manual review.
CHART_WORDS = """
a about according all amount amounts and annual are as at average between by
can chart cite compare comparison count counts cover days day did do does during each
fcsc for from give had how in is it list main mean means measured measures me
millimeters millimetres mm monthly more much number of on overview periods per
precipitation quantities quantity rain rainfall rainy record recorded report reported
separately show station stations the they to total totals what were where which
with yearly year was airport airports many value values
"""
VOCAB = frozenset(CHART_WORDS.split())


def choose(question, rows):
    text = re.sub(r"[-\s]+", " ", question.casefold())
    selected = {"station": [], "month": []}
    for key, row in rows.items():
        if row["kind"] == "overview":
            continue
        label = row["label"].removesuffix(" Airport").removesuffix(" Station")
        name = re.sub(r"[-\s]+", " ", label.casefold())
        text, count = re.subn(r"\b" + re.escape(name) + r"\b", " ", text)
        if count:
            selected[row["kind"]].append(key)
    words = set(re.findall(r"\w+", text))
    if words - VOCAB - {str(CHART["year"])}:
        return []
    sites, months = selected.values()
    separate = months and "separately" in words and words & {"annual", "yearly"}
    if sites and (months or "monthly" in words) and not separate:
        return []
    if months and (words & {"day", "days", "rainy", "total", "totals"}):
        return []
    if sites and words & {"mean", "average", "means"} and not months:
        return []
    if (
        months
        and not sites
        and words & {"airport", "station", "airports", "stations", "annual", "yearly"}
    ):
        return []
    if "compare" in words and len(sites) + len(months) < 2:
        return []
    if sites or months:
        return sites + months
    if words & {"measures", "periods", "overview"}:
        return [1]
    if "monthly" in words and words & {"annual", "yearly", "station", "stations"}:
        if (
            "all" in words
            and words & {"annual", "yearly"}
            and words & {"mean", "means"}
        ):
            return [k for k, r in rows.items() if r["kind"] != "overview"]
        return []
    if "monthly" in words and words & {"mean", "means", "average"}:
        return [k for k, r in rows.items() if r["kind"] == "month"]
    if "stations" in words and "monthly" not in words:
        return [k for k, r in rows.items() if r["kind"] == "station"]
    return []


def search(question, access, metrics):
    started = perf_counter()
    metrics.update(
        retrieval_method="local",
        input_tokens=0,
        output_tokens=0,
        citation_status="abstained",
        cited_ids=[],
    )
    try:
        if citations.unsupported(question):
            return citations.INSUFFICIENT, []
        raw = original(access)
        if raw is None:
            metrics["citation_status"] = "empty"
            return citations.INSUFFICIENT, []
        if citations.RAIN.search(question):
            options = citations.chart_rows(reviewed(raw))
            keys = choose(question, options)
            if not keys:
                return citations.INSUFFICIENT, []
            page = CHART["page"]
            evidence = [
                {
                    "id": page,
                    "page": page,
                    "sha": SHA,
                    "source": REPORT["url"],
                    "body": "\n".join(options[k]["text"] for k in keys),
                }
            ]
            claims = [{"id": page, "row": k} for k in keys]
            answer, status, ids = citations.validate(
                json.dumps({"claims": claims}), question, evidence, {page: options}
            )
            metrics.update(citation_status=status, cited_ids=ids)
            return answer, evidence if ids else []

        # Literal page matches are leads, never automatically asserted facts.
        words = set(terms(question)[:32]) - {"uae", "report", "fcsc", "2024"}
        results = []
        if words:
            for page, _, body in ingestion.extract(raw):
                if words <= set(terms(body)):
                    results.append(
                        {
                            "id": page,
                            "page": page,
                            "sha": SHA,
                            "source": REPORT["url"],
                            "body": body,
                        }
                    )
                    if len(results) == 3:
                        break
        return citations.INSUFFICIENT, results
    finally:
        metrics["retrieval_ms"] = elapsed_ms(started)
