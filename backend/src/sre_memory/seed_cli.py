"""Idempotent CLI for seeding and resetting an environment-isolated Hindsight bank.

Commands:
- `python -m sre_memory.seed_cli seed`   Validate datasets, upsert seed memories, verify recall.
- `python -m sre_memory.seed_cli reset`  Idempotently delete and recreate the current env bank.

Never seeds held-out `eval/` incidents. Fails loudly if Hindsight credentials are missing.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel

from sre_memory.config import get_settings
from sre_memory.dataset_validator import load_json_datasets, validate_datasets
from sre_memory.memory_models import (
    MemoryDocument,
    MemoryUnavailableError,
    build_episodic_document,
    build_procedural_document,
    build_semantic_document,
    make_document_id,
)
from sre_memory.memory_store import HindsightMemoryStore, MemoryStoreProtocol

if TYPE_CHECKING:
    from collections.abc import Sequence

SERVICE_DEPENDENCIES: dict[str, list[str]] = {
    "payments-api": ["redis-cache", "postgres-payments", "card-processor-mtls"],
    "auth-service": ["redis-session-cache", "postgres-auth", "oidc-identity-gateway"],
    "orders-worker": ["kafka-orders", "postgres-orders", "carrier-webhook-api"],
    "search-api": ["redis-facet-cache", "postgres-catalog", "embedder-grpc"],
}


class SeedSummary(BaseModel):
    """Structured result returned after seeding a Hindsight bank."""

    bank_id: str
    services_count: int
    incidents_count: int
    documents_retained: int
    verified_incident_id: str


async def seed_bank(
    store: MemoryStoreProtocol,
    data_dir: Path = Path("data"),
    eval_dir: Path = Path("eval"),
    sentinel_incident_id: str = "INC-1042",
) -> SeedSummary:
    """Validate datasets, upsert semantic/episodic/procedural docs, and verify recall."""
    seed_incidents, eval_incidents, services = load_json_datasets(
        data_dir=data_dir, eval_dir=eval_dir
    )
    report = validate_datasets(seed_incidents, eval_incidents, services)
    if not report.ok:
        raise ValueError(f"Dataset validation failed: {report.errors}")

    documents: list[MemoryDocument] = []
    for svc in services:
        documents.append(build_semantic_document(svc, SERVICE_DEPENDENCIES.get(svc.service)))
    for inc in seed_incidents:
        documents.append(build_episodic_document(inc))
        documents.append(build_procedural_document(inc))

    await store.ensure_bank()
    retained_count = await store.retain_documents(documents)

    sentinel_doc_id = make_document_id(sentinel_incident_id, "episodic")
    sentinel_inc = next((i for i in seed_incidents if i.incident_id == sentinel_incident_id), None)
    if sentinel_inc is None:
        raise ValueError(f"Sentinel incident '{sentinel_incident_id}' not found in seed dataset.")

    facts = await store.recall_facts(
        query=f"{sentinel_inc.incident_id} {sentinel_inc.service} {sentinel_inc.root_cause.family}",
        tags=[f"service:{sentinel_inc.service}", "kind:episodic"],
        tags_match="all",
    )
    if not any(f.document_id == sentinel_doc_id for f in facts):
        raise MemoryUnavailableError(
            f"Seed completed retain, but sentinel '{sentinel_doc_id}' was not recallable."
        )

    return SeedSummary(
        bank_id=store.bank_id,
        services_count=len(services),
        incidents_count=len(seed_incidents),
        documents_retained=retained_count,
        verified_incident_id=sentinel_incident_id,
    )


async def reset_bank(store: MemoryStoreProtocol) -> str:
    """Idempotently delete and recreate the environment bank."""
    await store.reset_bank()
    return store.bank_id


async def _run_command(command: str) -> int:
    settings = get_settings()
    store = HindsightMemoryStore.from_settings(settings)
    try:
        if command == "seed":
            summary = await seed_bank(store)
            print(summary.model_dump_json(indent=2))
            return 0
        if command == "reset":
            bank_id = await reset_bank(store)
            print(f"Reset Hindsight bank '{bank_id}'.")
            return 0
        print(f"Unknown command: {command}", file=sys.stderr)
        return 2
    finally:
        await store.aclose()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Seed or reset SRE Memory Hindsight bank.")
    parser.add_argument("command", choices=("seed", "reset"))
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_run_command(args.command))
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
