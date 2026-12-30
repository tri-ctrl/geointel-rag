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


# The SDK may report the same insufficient_quota type for different hard limits.
# Never forward arbitrary provider messages or unrecognized codes to users.
QUOTA_ERRORS = {
    "credit_balance_exhausted": "Check the paying organization's API credit balance.",
    "organization_spend_limit_exceeded": "Check the API organization's spending limit.",
    "project_spend_limit_exceeded": "Check the API project's spending limit.",
    "api_key_spend_limit_exceeded": "Check the project API key's spending limit.",
    "organization_usage_limit_exceeded": "Check the organization's API usage limit.",
}


def offline():
    return os.getenv("GEOINTEL_OFFLINE", "true") != "false"


def require_online():
    if offline():
        raise HTTPException(503, "Offline mode. External processing is disabled.")


def client():
    require_online()
    if not os.getenv("OPENAI_API_KEY", "").strip():
        raise HTTPException(503, "Development OpenAI API key is not configured")
    if os.getenv("FCSC_PROVIDER_ALLOWED") != "true":
        raise HTTPException(503, "External processing of FCSC text is disabled")
    return OpenAI(timeout=45, max_retries=0)


def provider_error(exc):
    """Keep upstream response bodies and account details out of the API."""
    if isinstance(exc, RateLimitError):
        code = getattr(exc, "code", None)
        if isinstance(code, str) and code in QUOTA_ERRORS:
            return HTTPException(429, f"OpenAI ({code}). {QUOTA_ERRORS[code]}")
        if (
            code == "insufficient_quota"
            or getattr(exc, "type", None) == "insufficient_quota"
        ):
            return HTTPException(
                429,
                "OpenAI API quota unavailable. Check project billing and limits before retrying.",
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
