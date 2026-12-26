"""Connectivity checks for Hindsight and Groq used exclusively by GET /health.

Verified installed SDK signatures:
- hindsight-client==1.3.3:
  Hindsight(base_url, api_key=..., timeout=..., max_attempts=...)
  await client.aget_version() -> VersionResponse (api_version, features)
  await client.aclose()
- groq==1.7.0:
  AsyncGroq(api_key=..., timeout=..., max_retries=...)
  await client.models.list() -> ModelListResponse (data: list[Model])
  await client.close()

No secrets are ever included in returned detail messages.
"""

from __future__ import annotations

import contextlib
import time
from typing import TYPE_CHECKING, Literal, Protocol

from groq import AsyncGroq
from hindsight_client import Hindsight
from pydantic import BaseModel

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from sre_memory.config import Settings

HealthStatus = Literal["ok", "degraded", "not_configured"]


class DependencyHealth(BaseModel):
    """Health check result for a single external dependency."""

    configured: bool
    status: HealthStatus
    latency_ms: float | None = None
    detail: str
    api_version: str | None = None
    model: str | None = None
    model_available: bool | None = None


class HealthCheckFn(Protocol):
    """Async callable signature for pluggable dependency health probes."""

    def __call__(self, settings: Settings, /) -> Awaitable[DependencyHealth]: ...


def _sanitize_error(exc: Exception, secret: str | None) -> str:
    """Return a concise error summary without leaking credentials."""
    message = str(exc).strip() or exc.__class__.__name__
    if secret:
        message = message.replace(secret, "[REDACTED]")
    if len(message) > 200:
        message = f"{message[:197]}..."
    return f"{exc.__class__.__name__}: {message}"


async def check_hindsight_health(settings: Settings) -> DependencyHealth:
    """Probe Hindsight Cloud or self-hosted server using Hindsight.aget_version()."""
    if not settings.hindsight_configured or settings.hindsight_api_key is None:
        return DependencyHealth(
            configured=False,
            status="not_configured",
            detail="HINDSIGHT_BASE_URL or HINDSIGHT_API_KEY is missing.",
        )

    api_key = settings.hindsight_api_key.get_secret_value()
    client = Hindsight(
        base_url=settings.hindsight_base_url,
        api_key=api_key,
        timeout=settings.healthcheck_timeout_seconds,
        max_attempts=1,
    )
    start = time.perf_counter()
    try:
        version_resp = await client.aget_version()
        latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
        return DependencyHealth(
            configured=True,
            status="ok",
            latency_ms=latency_ms,
            detail="Connected to Hindsight API.",
            api_version=version_resp.api_version,
        )
    except Exception as exc:
        latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
        return DependencyHealth(
            configured=True,
            status="degraded",
            latency_ms=latency_ms,
            detail=_sanitize_error(exc, api_key),
        )
    finally:
        # hindsight-client==1.3.3 omits return annotation on Hindsight.aclose().
        # A failing close must never turn a degraded health report into a 500: the
        # probe already has its answer, so the close error is swallowed.
        with contextlib.suppress(Exception):
            await client.aclose()  # type: ignore[no-untyped-call]


async def check_groq_health(settings: Settings) -> DependencyHealth:
    """Probe Groq API connectivity and configured model availability via models.list()."""
    if not settings.groq_configured or settings.groq_api_key is None:
        return DependencyHealth(
            configured=False,
            status="not_configured",
            detail="GROQ_API_KEY or GROQ_MODEL is missing.",
            model=settings.groq_model or None,
        )

    api_key = settings.groq_api_key.get_secret_value()
    client = AsyncGroq(
        api_key=api_key,
        timeout=settings.healthcheck_timeout_seconds,
        max_retries=0,
    )
    start = time.perf_counter()
    try:
        model_list = await client.models.list()
        latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
        available_ids = {m.id for m in model_list.data}
        model_available = settings.groq_model in available_ids
        if not model_available:
            return DependencyHealth(
                configured=True,
                status="degraded",
                latency_ms=latency_ms,
                detail=(
                    f"Connected to Groq API, but configured model '{settings.groq_model}' "
                    "was not listed."
                ),
                model=settings.groq_model,
                model_available=False,
            )
        return DependencyHealth(
            configured=True,
            status="ok",
            latency_ms=latency_ms,
            detail="Connected to Groq API; configured model is available.",
            model=settings.groq_model,
            model_available=True,
        )
    except Exception as exc:
        latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
        return DependencyHealth(
            configured=True,
            status="degraded",
            latency_ms=latency_ms,
            detail=_sanitize_error(exc, api_key),
            model=settings.groq_model,
        )
    finally:
        # Same rule as the Hindsight probe: a failing close is not a health failure.
        with contextlib.suppress(Exception):
            await client.close()
