"""Unit tests for idempotent seed and reset workflows (fakes only, zero network calls)."""

from __future__ import annotations

from pathlib import Path

import pytest

from sre_memory.memory_models import MemoryUnavailableError, RecalledFact, TagsMatch
from sre_memory.memory_store import InMemoryMemoryStore
from sre_memory.seed_cli import reset_bank, seed_bank


async def test_seed_is_idempotent_and_never_seeds_eval() -> None:
    store = InMemoryMemoryStore(bank_id="sre-memory-dev")

    first = await seed_bank(store, Path("data"), Path("eval"))
    doc_ids_first = await store.list_document_ids()

    second = await seed_bank(store, Path("data"), Path("eval"))
    doc_ids_second = await store.list_document_ids()

    # 4 semantic + 34 episodic + 34 procedural = 72 unique docs
    assert first.services_count == 4
    assert first.incidents_count == 34
    assert first.documents_retained == 72
    assert first.verified_incident_id == "INC-1042"
    assert second.documents_retained == 72
    assert len(doc_ids_first) == 72
    assert doc_ids_first == doc_ids_second
    assert not any(doc_id.startswith("EVAL-") for doc_id in doc_ids_second)


async def test_reset_is_idempotent() -> None:
    store = InMemoryMemoryStore(bank_id="sre-memory-demo")
    await seed_bank(store, Path("data"), Path("eval"))
    assert len(await store.list_document_ids()) == 72

    await reset_bank(store)
    assert await store.list_document_ids() == []

    # Calling reset again on empty bank succeeds cleanly
    await reset_bank(store)
    assert await store.list_document_ids() == []


async def test_seed_fails_loudly_if_sentinel_not_recallable() -> None:
    class EmptyRecallStore(InMemoryMemoryStore):
        async def recall_facts(
            self,
            query: str,
            tags: list[str] | None = None,
            tags_match: TagsMatch = "all",
            max_tokens: int = 4096,
        ) -> list[RecalledFact]:
            del query, tags, tags_match, max_tokens
            return []

    failing = EmptyRecallStore(bank_id="sre-memory-dev")
    with pytest.raises(MemoryUnavailableError, match="not recallable"):
        await seed_bank(failing, Path("data"), Path("eval"))
