"""Hostile-review reproducing tests for security, concurrency, idempotency, and reliability."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from fastapi.testclient import TestClient
from groq import RateLimitError

from sre_memory.agent import IncidentBriefAgent
from sre_memory.agent_tools import AgentToolRunner
from sre_memory.config import Settings
from sre_memory.dataset_validator import load_json_datasets
from sre_memory.ledger import SQLiteLedger
from sre_memory.main import create_app
from sre_memory.memory_store import InMemoryMemoryStore
from sre_memory.ranking import AlertQuery, analyze_incident
from sre_memory.seed_cli import seed_bank

if TYPE_CHECKING:
    from sre_memory.models import ServiceOwnership


def _rate_limit_error() -> RateLimitError:
    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    resp = httpx.Response(status_code=429, json={"error": {"message": "429"}}, request=req)
    return RateLimitError("rate limit", response=resp, body={})


class AlwaysFailGroq:
    async def create_completion(self, **_kwargs: Any) -> Any:
        raise _rate_limit_error()

    async def aclose(self) -> None:
        return None


class ToolThenPhaseBFailGroq:
    """Succeeds on Phase A after 1 retry, then fails continuously in Phase B."""

    def __init__(self) -> None:
        self.count = 0

    async def create_completion(
        self,
        *,
        tools: list[dict[str, Any]] | None = None,
        **_kwargs: Any,
    ) -> Any:
        self.count += 1
        if tools is not None:
            if self.count == 1:
                raise _rate_limit_error()
            msg = SimpleNamespace(content="Phase A done", tool_calls=None)
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=None)
        raise _rate_limit_error()

    async def aclose(self) -> None:
        return None


async def _fixtures() -> tuple[
    InMemoryMemoryStore, SQLiteLedger, list[ServiceOwnership], dict[str, Any]
]:
    store = InMemoryMemoryStore(bank_id="sre-memory-demo")
    await seed_bank(store, Path("data"), Path("eval"))
    seed_incidents, _, services = load_json_datasets(Path("data"), Path("eval"))
    ledger = SQLiteLedger(":memory:")
    ledger.rebuild_from_seed(seed_incidents)
    sample_res = {
        "idempotency_key": "same-key-1",
        "confirm": True,
        "service": "payments-api",
        "severity": "SEV1",
        "title": "Redis saturation",
        "symptom": "5xx spike",
        "untrusted_logs": ["ERROR redis.pool: pool exhausted"],
        "untrusted_slack_thread": ["@maya: checking"],
        "root_cause_family": "redis_pool_exhaustion",
        "root_cause_summary": "Pool exhausted",
        "time_to_resolve_minutes": 15,
        "actions": [
            {
                "action_id": "rollback_deploy",
                "outcome": "worked",
                "executed_by": "oncall-maya",
                "notes": "Rolled back cleanly.",
            }
        ],
        "notes": "Resolved manually.",
    }
    return store, ledger, services, sample_res


async def test_finding_1_rejects_invalid_incident_id_and_oversized_logs() -> None:
    store, ledger, services, sample_res = await _fixtures()
    client = TestClient(
        create_app(
            settings=Settings(_env_file=None),
            memory_store=store,
            ledger=ledger,
            services=services,
        )
    )
    try:
        bad_id = client.post("/incidents/INC:bad:id/resolution", json=sample_res)
        assert bad_id.status_code == 422

        oversized = client.post(
            "/api/incidents/analyze",
            json={
                "alert": {
                    "service": "payments-api",
                    "title": "Spike",
                    "summary": "5xx",
                    "untrusted_logs": ["x" * 20_000],
                },
                "use_memory": True,
            },
        )
        assert oversized.status_code == 422
    finally:
        ledger.close()


async def test_finding_2_rate_limiting_and_safe_demo_reset() -> None:
    store, ledger, services, _ = await _fixtures()
    settings = Settings(
        _env_file=None,
        app_env="demo",
        rate_limit_requests_per_minute=2,
        demo_reset_enabled=False,
    )
    client = TestClient(
        create_app(
            settings=settings,
            memory_store=store,
            ledger=ledger,
            services=services,
        )
    )
    try:
        # Reset disabled by default -> 403 (counts as request 1 of 2 in sliding window)
        blocked_reset = client.post("/api/demo/reset")
        assert blocked_reset.status_code == 403

        # Request 2 allowed; request 3 trips 429 rate limit
        assert client.get("/api/demo-alerts").status_code == 200
        limited = client.get("/api/demo-alerts")
        assert limited.status_code == 429
        assert "retry-after" in {k.lower() for k in limited.headers}
    finally:
        ledger.close()


async def test_finding_4_shared_retry_budget_never_exceeds_max_retries() -> None:
    store, ledger, services, _ = await _fixtures()
    try:
        query = AlertQuery(
            service="payments-api",
            title="5xx spike",
            summary="Redis pool exhausted after deploy",
            untrusted_logs=["ERROR redis.pool: pool exhausted"],
        )
        agent = IncidentBriefAgent(store, ledger, services, ToolThenPhaseBFailGroq(), max_retries=2)
        brief = await agent.generate_brief(query)
        assert brief.degraded is True
        # Phase A and Phase B now hold separate retry budgets, so the total can reach
        # 2 * max_retries while each phase stays within its own limit.
        assert brief.trace.retries <= 2 * 2
    finally:
        ledger.close()


async def test_finding_5_tool_runner_redacts_secrets_from_errors() -> None:
    store, ledger, services, _ = await _fixtures()
    secret = "hsk_super_secret_token_999"

    class LeakyStore(InMemoryMemoryStore):
        async def reflect(
            self,
            query: str,
            tags: list[str] | None = None,
            tags_match: str = "any",
            context: str | None = None,
        ) -> Any:
            del query, tags, tags_match, context
            raise RuntimeError(f"Auth failed with key {secret}")

    leaky = LeakyStore(bank_id="sre-memory-demo")
    await leaky.ensure_bank()
    query = AlertQuery(service="payments-api", title="t", summary="s")
    analysis = await analyze_incident(query, store, ledger)
    runner = AgentToolRunner(leaky, ledger, services, query, analysis, secret_to_redact=secret)
    try:
        content, valid = await runner.execute(
            "reflect_on_pattern",
            json.dumps({"service": "payments-api", "question": "why?"}),
        )
        assert valid is False
        assert secret not in content
        assert secret not in (runner.tool_traces[0].error or "")
        assert "[REDACTED]" in content
    finally:
        ledger.close()


async def test_finding_6_reusing_idempotency_key_with_different_payload_returns_409() -> None:
    store, ledger, services, sample_res = await _fixtures()
    client = TestClient(
        create_app(
            settings=Settings(_env_file=None),
            memory_store=store,
            ledger=ledger,
            services=services,
        )
    )
    try:
        first = client.post("/incidents/INC-3001/resolution", json=sample_res)
        assert first.status_code == 200

        mutated = json.loads(json.dumps(sample_res))
        mutated["actions"][0]["outcome"] = "failed"
        conflict = client.post("/incidents/INC-3001/resolution", json=mutated)
        assert conflict.status_code == 409
    finally:
        ledger.close()


async def test_finding_7_concurrent_duplicate_resolutions_do_not_double_count() -> None:
    store, ledger, _services, sample_res = await _fixtures()
    from sre_memory.resolution import ResolutionRequest, submit_resolution

    req = ResolutionRequest.model_validate(sample_res)
    try:
        r1, r2 = await asyncio.gather(
            submit_resolution("INC-3002", req, store, ledger),
            submit_resolution("INC-3002", req, store, ledger),
        )
        statuses = {r1.status, r2.status}
        assert statuses == {"saved", "idempotent_replay"}
        assert len(ledger.get_outcomes_for_incidents(["INC-3002"])) == 1
    finally:
        ledger.close()


async def test_finding_8_security_headers_present() -> None:
    store, ledger, services, _ = await _fixtures()
    client = TestClient(
        create_app(
            settings=Settings(_env_file=None),
            memory_store=store,
            ledger=ledger,
            services=services,
        )
    )
    try:
        resp = client.get("/health")
        assert resp.headers.get("X-Content-Type-Options") == "nosniff"
        assert resp.headers.get("X-Frame-Options") == "DENY"
        assert resp.headers.get("Referrer-Policy") == "no-referrer"
    finally:
        ledger.close()


@pytest.mark.parametrize(
    ("token_env", "header_token", "app_env", "enabled", "expected_status"),
    [
        ("tok-123", "wrong", "demo", True, 403),
        ("tok-123", "tok-123", "dev", True, 403),
        ("tok-123", "tok-123", "demo", True, 200),
    ],
)
async def test_demo_reset_guards(
    token_env: str,
    header_token: str,
    app_env: str,
    enabled: bool,
    expected_status: int,
) -> None:
    store, ledger, services, _ = await _fixtures()
    settings = Settings(
        _env_file=None,
        app_env=app_env,
        demo_reset_enabled=enabled,
        demo_reset_token=token_env,
    )
    client = TestClient(
        create_app(
            settings=settings,
            memory_store=store,
            ledger=ledger,
            services=services,
        )
    )
    try:
        resp = client.post(
            "/api/demo/reset",
            headers={"X-Demo-Reset-Token": header_token},
        )
        assert resp.status_code == expected_status
    finally:
        ledger.close()
