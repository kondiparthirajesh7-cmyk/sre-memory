"""Unit tests for MemoryStore, narrative formatting, grouping, retries, and fake."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr

from sre_memory.config import Settings
from sre_memory.dataset_validator import load_json_datasets
from sre_memory.memory_models import (
    MemoryUnavailableError,
    RecalledFact,
    build_episodic_document,
    build_procedural_document,
    build_semantic_document,
    group_facts_by_incident,
    make_document_id,
    parse_document_id,
)
from sre_memory.memory_store import HindsightMemoryStore, InMemoryMemoryStore, MemoryStoreProtocol


def test_env_bank_isolation() -> None:
    dev = Settings(_env_file=None, app_env="dev")
    demo = Settings(_env_file=None, app_env="demo")
    eval_cfg = Settings(_env_file=None, app_env="eval")

    assert dev.effective_bank_id == "sre-memory-dev"
    assert demo.effective_bank_id == "sre-memory-demo"
    assert eval_cfg.effective_bank_id == "sre-memory-eval"
    assert len({dev.effective_bank_id, demo.effective_bank_id, eval_cfg.effective_bank_id}) == 3


def test_document_id_helpers() -> None:
    doc_id = make_document_id("INC-1042", "episodic")
    assert doc_id == "INC-1042:episodic"
    assert parse_document_id(doc_id) == ("INC-1042", "episodic")
    assert parse_document_id("payments-api:semantic") == ("payments-api", "semantic")
    assert parse_document_id("bad-id") == (None, None)


def test_narrative_builders_contain_facts_tags_and_timestamps() -> None:
    seed_incidents, _, services = load_json_datasets(Path("data"), Path("eval"))
    inc_1042 = next(i for i in seed_incidents if i.incident_id == "INC-1042")
    payments = next(s for s in services if s.service == "payments-api")

    episodic = build_episodic_document(inc_1042)
    assert episodic.document_id == "INC-1042:episodic"
    assert episodic.timestamp == inc_1042.started_at.isoformat()
    assert "service:payments-api" in episodic.tags
    assert "kind:episodic" in episodic.tags
    assert "outcome:worked" in episodic.tags
    assert "outcome:failed" in episodic.tags
    assert "Symptoms:" in episodic.content
    assert "Error signature:" in episodic.content
    assert "rollback_deploy" in episodic.content

    procedural = build_procedural_document(inc_1042)
    assert procedural.document_id == "INC-1042:procedural"
    assert procedural.timestamp == inc_1042.resolved_at.isoformat()
    assert "kind:procedural" in procedural.tags
    assert "action:restart_pods" in procedural.tags

    semantic = build_semantic_document(payments, ["redis-cache"])
    assert semantic.document_id == "payments-api:semantic"
    assert semantic.timestamp == "unset"
    assert "kind:semantic" in semantic.tags
    assert "redis-cache" in semantic.content


def test_group_facts_by_incident_excludes_semantic() -> None:
    facts = [
        RecalledFact(
            fact_id="1",
            text="Redis pool hit 128/128",
            document_id="INC-1042:episodic",
            tags=["service:payments-api", "kind:episodic"],
            score=0.9,
        ),
        RecalledFact(
            fact_id="2",
            text="rollback_deploy worked",
            document_id="INC-1042:procedural",
            tags=["service:payments-api", "kind:procedural", "outcome:worked"],
            score=0.8,
        ),
        RecalledFact(
            fact_id="3",
            text="Team Payments owns payments-api",
            document_id="payments-api:semantic",
            tags=["service:payments-api", "kind:semantic"],
            score=0.99,
        ),
        RecalledFact(
            fact_id="4",
            text="Pool saturated in v4.11.0",
            document_id="INC-1011:episodic",
            tags=["service:payments-api", "kind:episodic"],
            score=0.6,
        ),
    ]
    groups = group_facts_by_incident(facts)
    assert [g.incident_id for g in groups] == ["INC-1042", "INC-1011"]
    assert groups[0].document_ids == ["INC-1042:episodic", "INC-1042:procedural"]
    assert len(groups[0].facts) == 2
    assert groups[0].best_score == 0.9


async def test_in_memory_store_upsert_tag_filter_and_verify() -> None:
    store: MemoryStoreProtocol = InMemoryMemoryStore(bank_id="sre-memory-dev")
    await store.ensure_bank()

    seed_incidents, _, _ = load_json_datasets(Path("data"), Path("eval"))
    inc_1042 = next(i for i in seed_incidents if i.incident_id == "INC-1042")
    doc = build_episodic_document(inc_1042)

    await store.retain_documents([doc, doc])
    assert await store.list_document_ids() == ["INC-1042:episodic"]

    res = await store.retain_and_verify(doc, verification_query="INC-1042 Redis pool")
    assert res.verified_recallable is True
    assert res.recalled_fact_count >= 1

    groups = await store.recall_incidents(
        query="Redis pool",
        tags=["service:payments-api", "kind:episodic", "outcome:failed"],
        tags_match="all",
    )
    assert [g.incident_id for g in groups] == ["INC-1042"]

    none = await store.recall_incidents(
        query="Redis pool",
        tags=["service:search-api"],
        tags_match="all",
    )
    assert none == []

    # Verification failure raises MemoryUnavailableError
    fake_store = InMemoryMemoryStore(bank_id="sre-memory-dev")
    fake_store.hide_on_verify.add(doc.document_id)
    with pytest.raises(MemoryUnavailableError, match="could not be verified"):
        await fake_store.retain_and_verify(doc, verification_query="INC-1042")


async def test_hindsight_adapter_retries_and_redacts_secret() -> None:
    calls = 0

    class FlakyClient:
        async def acreate_bank(self, **_kwargs: Any) -> SimpleNamespace:
            nonlocal calls
            calls += 1
            if calls < 2:
                raise RuntimeError("transient timeout")
            return SimpleNamespace(bank_id="sre-memory-dev")

        async def adelete_bank(self, **_kwargs: Any) -> None:
            raise RuntimeError("HTTP (404) not found")

        async def aclose(self) -> None:
            return None

    store = HindsightMemoryStore(
        base_url="https://api.hindsight.ai",
        api_key="super-secret-hsk",
        bank_id="sre-memory-dev",
        timeout_seconds=1.0,
        max_retries=2,
        retry_backoff_seconds=0.0,
        client=FlakyClient(),
    )
    await store.ensure_bank()
    assert calls == 2

    # Idempotent reset ignores 404 on delete
    await store.reset_bank()
    assert calls == 3

    class AlwaysFailClient:
        async def arecall(self, **_kwargs: Any) -> SimpleNamespace:
            raise RuntimeError("401 bad key super-secret-hsk")

        async def aclose(self) -> None:
            return None

    failing_store = HindsightMemoryStore(
        base_url="https://api.hindsight.ai",
        api_key="super-secret-hsk",
        bank_id="sre-memory-dev",
        timeout_seconds=1.0,
        max_retries=1,
        retry_backoff_seconds=0.0,
        client=AlwaysFailClient(),
    )
    with pytest.raises(MemoryUnavailableError) as exc_info:
        await failing_store.recall_facts("Redis pool")
    assert "super-secret-hsk" not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)


async def test_hindsight_adapter_timeout_raises_memory_unavailable() -> None:
    class HangingClient:
        async def arecall(self, **_kwargs: Any) -> SimpleNamespace:
            await asyncio.sleep(2.0)
            return SimpleNamespace(results=[])

        async def aclose(self) -> None:
            return None

    store = HindsightMemoryStore(
        base_url="https://api.hindsight.ai",
        api_key="fake-key",
        bank_id="sre-memory-dev",
        timeout_seconds=0.05,
        max_retries=0,
        retry_backoff_seconds=0.0,
        client=HangingClient(),
    )
    with pytest.raises(MemoryUnavailableError, match="TimeoutError"):
        await store.recall_facts("anything")


def test_from_settings_requires_credentials() -> None:
    with pytest.raises(MemoryUnavailableError, match="not configured"):
        HindsightMemoryStore.from_settings(Settings(_env_file=None))

    store = HindsightMemoryStore.from_settings(
        Settings(
            _env_file=None,
            app_env="eval",
            hindsight_api_key=SecretStr("placeholder-key"),
        )
    )
    assert store.bank_id == "sre-memory-eval"
