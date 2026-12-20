"""Shared, authorization-gated model client and safe errors."""

import os
from time import perf_counter

from fastapi import HTTPException
from openai import (
    APIConnectionError,
    InternalServerError,
    OpenAI,
    OpenAIError,
    RateLimitError,
)


class TransientProviderError(HTTPException):
    """A worker may retry these failures with a bounded backoff."""


def client():
    if not os.getenv("OPENAI_API_KEY", "").strip():
        raise HTTPException(503, "Development OpenAI API key is not configured")
    if os.getenv("FCSC_PROVIDER_ALLOWED") != "true":
        raise HTTPException(503, "External processing of FCSC text is disabled")
    return OpenAI(timeout=45, max_retries=0)


def provider_error(exc):
    """Keep upstream response bodies and account details out of the API."""
    if isinstance(exc, RateLimitError):
        if (
            getattr(exc, "code", None)
            in ("insufficient_quota", "credit_balance_exhausted")
            or getattr(exc, "type", None) == "insufficient_quota"
        ):
            return HTTPException(
                429,
                "OpenAI API quota exhausted. Check project billing before retrying.",
            )
        return TransientProviderError(429, "OpenAI rate limit reached. Retry later.")
    if isinstance(exc, (APIConnectionError, InternalServerError)):
        return TransientProviderError(502, "OpenAI service temporarily unavailable.")
    return HTTPException(
        502, "OpenAI request failed. Check the provider configuration."
    )


def elapsed_ms(start):
    return round((perf_counter() - start) * 1000, 2)


def embed(texts, metrics):
    start = perf_counter()
    try:
        result = client().embeddings.create(
            model=os.getenv("EMBED_MODEL", "text-embedding-3-small"),
            input=texts,
            dimensions=1536,
        )
    except OpenAIError as exc:
        raise provider_error(exc) from None
    metrics.append(
        {
            "ms": elapsed_ms(start),
            "input_tokens": getattr(
                getattr(result, "usage", None), "prompt_tokens", None
            ),
            "model": getattr(result, "model", None),
        }
    )
    items = sorted(result.data, key=lambda item: item.index)
    if len(items) != len(texts) or any(
        item.index != i or len(item.embedding) != 1536 for i, item in enumerate(items)
    ):
        raise HTTPException(502, "Invalid embedding response")
    return [item.embedding for item in items]
