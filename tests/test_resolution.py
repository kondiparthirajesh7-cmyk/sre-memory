"""Unit tests for POST /incidents/{id}/resolution, idempotency, corrections, diff, and retry."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from sre_memory.config import Settings
from sre_memory.dataset_validator import load_json_datasets
from sre_memory.ledger import SQLiteLedger
from sre_memory.memory_store import InMemoryMemoryStore
from sre_memory.resolution import retry_pending_resolutions
from sre_memory.seed_cli import seed_bank


async def _setup_client() -> tuple[TestClient, InMemoryMemoryStore, SQLiteLedger]:
    store = InMemoryMemoryStore(bank_id="sre-memory-dev")
    await seed_bank(store, Path("data"), Path("eval"))
    seed_incidents, _, _ = load_json_datasets(Path("data"), Path("eval"))
    ledger = SQLiteLedger(":memory:")
    ledger.rebuild_from_seed(seed_incidents)
    app = _build_app(store, ledger)
    return TestClient(app), store, ledger


def _build_app(store: InMemoryMemoryStore, ledger: SQLiteLedger) -> Any:
    from sre_memory.main import create_app

    return create_app(
        settings=Settings(_env_file=None),
        memory_store=store,
        ledger=ledger,
    )


def _sample_payload(
    *, confirm: bool, key: str = "idem-1", restart_outcome: str = "worked"
) -> dict[str, Any]:
    return {
        "idempotency_key": key,
        "confirm": confirm,
        "service": "payments-api",
        "severity": "SEV1",
        "title": "5xx spike after deploy v4.19.0",
        "symptom": "payments-api 5xx spike with Redis pool exhausted after deploy v4.19.0",
        "untrusted_logs": ["ERROR redis.pool: TimeoutError pool exhausted 256/256"],
        "untrusted_slack_thread": ["@maya: resolved by rolling back and raising pool."],
        "root_cause_family": "redis_pool_exhaustion",
        "root_cause_summary": "Retry loop exhausted Redis pool after deploy.",
        "time_to_resolve_minutes": 24,
        "actions": [
            {
                "action_id": "restart_pods",
                "outcome": restart_outcome,
                "executed_by": "oncall-maya",
                "notes": "Tested pod restart during triage.",
            },
            {
                "action_id": "rollback_deploy",
                "outcome": "worked",
                "executed_by": "oncall-maya",
                "notes": "Rolled back v4.19.0 cleanly.",
            },
        ],
        "notes": "Human approved and executed rollback.",
    }


async def test_resolution_requires_confirmation_before_saving() -> None:
    client, _store, ledger = await _setup_client()
    try:
        resp = client.post(
            "/incidents/INC-2050/resolution",
            json=_sample_payload(confirm=False),
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "confirmation_required"
        assert body["saved"] is False
        assert body["learn_label"] == "awaiting confirmation"
        assert "NEW RESOLUTION" in body["confirmation_summary"]
        assert ledger.get_incident("INC-2050") is None
    finally:
        ledger.close()


async def test_resolution_save_diff_reflect_and_idempotency() -> None:
    client, _store, ledger = await _setup_client()
    try:
        first = client.post(
            "/incidents/INC-2050/resolution",
            json=_sample_payload(confirm=True, key="idem-2050", restart_outcome="failed"),
        )
        assert first.status_code == 200
        body = first.json()
        assert body["status"] == "saved"
        assert body["saved"] is True
        assert body["learn_status"] == "learned"
        assert body["learn_label"] == "learned"

        # 'what changed' diff compares before and after
        diff = body["what_changed"]
        assert diff is not None
        assert diff["counts_delta"]["restart_pods"]["failed"] == 1
        assert diff["counts_delta"]["rollback_deploy"]["worked"] == 1
        assert any("restart_pods" in line for line in diff["rank_changes"])

        # Both reflect summaries are present and explicitly labelled as synthesis
        reflects = body["reflect_summaries"]
        assert len(reflects) == 2
        assert "what usually fixes" in reflects[0]["question"].lower()
        assert "unreliable" in reflects[1]["question"].lower()
        assert all(r["label"] == "synthesis_not_verified_counts" for r in reflects)
        assert all("NOT verified ledger counts" in r["disclaimer"] for r in reflects)

        # Idempotent replay does NOT double count
        replay = client.post(
            "/incidents/INC-2050/resolution",
            json=_sample_payload(confirm=True, key="idem-2050", restart_outcome="failed"),
        )
        assert replay.status_code == 200
        assert replay.json()["status"] == "idempotent_replay"
        assert len(ledger.get_outcomes_for_incidents(["INC-2050"])) == 2
    finally:
        ledger.close()


async def test_correction_replaces_old_record_without_double_counting() -> None:
    client, _store, ledger = await _setup_client()
    try:
        first = client.post(
            "/incidents/INC-2051/resolution",
            json=_sample_payload(confirm=True, key="k1", restart_outcome="failed"),
        )
        assert first.status_code == 200
        assert len(ledger.get_outcomes_for_incidents(["INC-2051"])) == 2

        correction = client.post(
            "/incidents/INC-2051/resolution",
            json=_sample_payload(confirm=True, key="k2", restart_outcome="worked"),
        )
        assert correction.status_code == 200
        corr_body = correction.json()
        assert corr_body["status"] == "corrected"
        assert corr_body["is_correction"] is True

        # Exact same 2 rows, replaced — zero double counting!
        outcomes = ledger.get_outcomes_for_incidents(["INC-2051"])
        assert len(outcomes) == 2
        assert ("INC-2051", "restart_pods", "worked") in outcomes
        assert ("INC-2051", "restart_pods", "failed") not in outcomes

        delta = corr_body["what_changed"]["counts_delta"]["restart_pods"]
        assert delta["worked"] == 1
        assert delta["failed"] == -1
        assert delta["attempts"] == 0
    finally:
        ledger.close()


async def test_hindsight_failure_marks_not_yet_learned_and_retries() -> None:
    client, store, ledger = await _setup_client()
    try:
        store.unavailable_error = "Hindsight 503 outage"
        resp = client.post(
            "/incidents/INC-2052/resolution",
            json=_sample_payload(confirm=True, key="k-pending"),
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["saved"] is True
        assert body["learn_status"] == "pending"
        assert body["learn_label"] == "not yet learned"
        assert len(ledger.list_pending_resolutions()) == 1
        assert all(r["degraded"] is True for r in body["reflect_summaries"])

        # Hindsight recovers -> retry pending queue learns it cleanly
        store.unavailable_error = None
        retry_results = await retry_pending_resolutions(store, ledger)
        assert retry_results == {"INC-2052": "learned"}
        assert ledger.list_pending_resolutions() == []
        stored = ledger.get_resolution("INC-2052")
        assert stored is not None
        assert stored.learn_status == "learned"
    finally:
        ledger.close()


async def test_resolution_rejects_unknown_action_id() -> None:
    client, _store, ledger = await _setup_client()
    try:
        bad = _sample_payload(confirm=True)
        bad["actions"][0]["action_id"] = "magic_fix_prod"
        resp = client.post("/incidents/INC-2053/resolution", json=bad)
        assert resp.status_code == 422
    finally:
        ledger.close()
