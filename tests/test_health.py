"""Unit tests for /health connectivity checks (fakes & mocks only — zero network calls)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

from fastapi.testclient import TestClient
from pydantic import SecretStr

from sre_memory.config import Settings
from sre_memory.health import (
    DependencyHealth,
    HealthCheckFn,
    _sanitize_error,
    check_groq_health,
    check_hindsight_health,
)
from sre_memory.main import create_app

if TYPE_CHECKING:
    import pytest


def _ok_checker(name: str) -> HealthCheckFn:
    async def _check(_settings: Settings) -> DependencyHealth:
        if name == "hindsight":
            return DependencyHealth(
                configured=True,
                status="ok",
                latency_ms=10.5,
                detail="Connected to Hindsight API.",
                api_version="1.3.3",
            )
        return DependencyHealth(
            configured=True,
            status="ok",
            latency_ms=12.0,
            detail="Connected to Groq API; configured model is available.",
            model="openai/gpt-oss-120b",
            model_available=True,
        )

    return _check


def _degraded_checker(detail: str) -> HealthCheckFn:
    async def _check(_settings: Settings) -> DependencyHealth:
        return DependencyHealth(
            configured=True,
            status="degraded",
            latency_ms=5.0,
            detail=detail,
        )

    return _check


def test_health_endpoint_ok_when_both_services_ok() -> None:
    app = create_app(
        settings=Settings(_env_file=None),
        hindsight_checker=_ok_checker("hindsight"),
        groq_checker=_ok_checker("groq"),
    )
    client = TestClient(app)

    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["components"]["hindsight"]["status"] == "ok"
    assert body["components"]["hindsight"]["api_version"] == "1.3.3"
    assert body["components"]["groq"]["status"] == "ok"
    assert body["components"]["groq"]["model_available"] is True


def test_health_endpoint_503_when_only_hindsight_degraded() -> None:
    app = create_app(
        settings=Settings(_env_file=None),
        hindsight_checker=_degraded_checker("ConnectionError: unreachable"),
        groq_checker=_ok_checker("groq"),
    )
    client = TestClient(app)

    response = client.get("/health")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "degraded"
    assert body["components"]["hindsight"]["status"] == "degraded"
    assert body["components"]["groq"]["status"] == "ok"


def test_health_endpoint_503_when_unconfigured() -> None:
    app = create_app(settings=Settings(_env_file=None))
    client = TestClient(app)

    response = client.get("/health")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "degraded"
    assert body["components"]["hindsight"]["status"] == "not_configured"
    assert body["components"]["groq"]["status"] == "not_configured"


def test_sanitize_error_redacts_secret() -> None:
    err = RuntimeError("Auth failed for key top-secret-token-123")
    sanitized = _sanitize_error(err, "top-secret-token-123")
    assert "top-secret-token-123" not in sanitized
    assert "[REDACTED]" in sanitized


async def test_check_hindsight_health_unconfigured_skips_network() -> None:
    result = await check_hindsight_health(Settings(_env_file=None))
    assert result.configured is False
    assert result.status == "not_configured"


async def test_check_hindsight_health_ok_and_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    closed = False

    class FakeHindsightClient:
        def __init__(self, **_kwargs: object) -> None:
            pass

        async def aget_version(self) -> SimpleNamespace:
            return SimpleNamespace(api_version="2.0.1")

        async def aclose(self) -> None:
            nonlocal closed
            closed = True

    monkeypatch.setattr("sre_memory.health.Hindsight", FakeHindsightClient)
    cfg = Settings(
        _env_file=None,
        hindsight_api_key=SecretStr("fake-hindsight-key"),
    )
    result = await check_hindsight_health(cfg)
    assert result.status == "ok"
    assert result.api_version == "2.0.1"
    assert result.latency_ms is not None
    assert closed is True


async def test_check_hindsight_health_error_redacts_and_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed = False

    class FailingHindsightClient:
        def __init__(self, **_kwargs: object) -> None:
            pass

        async def aget_version(self) -> SimpleNamespace:
            raise RuntimeError("401 unauthorized fake-secret-xyz")

        async def aclose(self) -> None:
            nonlocal closed
            closed = True

    monkeypatch.setattr("sre_memory.health.Hindsight", FailingHindsightClient)
    cfg = Settings(
        _env_file=None,
        hindsight_api_key=SecretStr("fake-secret-xyz"),
    )
    result = await check_hindsight_health(cfg)
    assert result.status == "degraded"
    assert "fake-secret-xyz" not in result.detail
    assert "[REDACTED]" in result.detail
    assert closed is True


async def test_check_groq_health_ok_and_model_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    closed_count = 0
    returned_ids = ["openai/gpt-oss-120b"]

    class FakeModelsResource:
        def __init__(self, ids: list[str]) -> None:
            self._ids = ids

        async def list(self) -> SimpleNamespace:
            return SimpleNamespace(data=[SimpleNamespace(id=i) for i in self._ids])

    class FakeAsyncGroqClient:
        def __init__(self, **_kwargs: object) -> None:
            self.models = FakeModelsResource(returned_ids)

        async def close(self) -> None:
            nonlocal closed_count
            closed_count += 1

    monkeypatch.setattr("sre_memory.health.AsyncGroq", FakeAsyncGroqClient)
    cfg = Settings(
        _env_file=None,
        groq_api_key=SecretStr("fake-groq-key"),
        groq_model="openai/gpt-oss-120b",
    )

    ok_res = await check_groq_health(cfg)
    assert ok_res.status == "ok"
    assert ok_res.model_available is True

    returned_ids = ["some-other-model"]
    missing_res = await check_groq_health(cfg)
    assert missing_res.status == "degraded"
    assert missing_res.model_available is False
    assert closed_count == 2
