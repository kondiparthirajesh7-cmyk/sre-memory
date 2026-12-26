"""Unit tests for the dashboard API routes (fakes only, zero network calls)."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from sre_memory.config import Settings
from sre_memory.dataset_validator import load_json_datasets
from sre_memory.ledger import SQLiteLedger
from sre_memory.main import create_app
from sre_memory.memory_store import InMemoryMemoryStore
from sre_memory.seed_cli import seed_bank


async def _client() -> tuple[TestClient, SQLiteLedger]:
    store = InMemoryMemoryStore(bank_id="sre-memory-dev")
    await seed_bank(store, Path("data"), Path("eval"))
    seed_incidents, _, services = load_json_datasets(Path("data"), Path("eval"))
    ledger = SQLiteLedger(":memory:")
    ledger.rebuild_from_seed(seed_incidents)
    app = create_app(
        settings=Settings(_env_file=None),
        memory_store=store,
        ledger=ledger,
        services=services,
    )
    return TestClient(app), ledger


async def test_demo_alerts_actions_and_incident_lookup() -> None:
    client, ledger = await _client()
    try:
        demos = client.get("/api/demo-alerts")
        assert demos.status_code == 200
        assert len(demos.json()) == 4
        assert demos.json()[0]["alert_id"] == "DEMO-2001"

        actions = client.get("/api/actions")
        assert actions.status_code == 200
        assert "rollback_deploy" in actions.json()

        inc = client.get("/api/incidents/INC-1042")
        assert inc.status_code == 200
        assert inc.json()["service"] == "payments-api"

        missing = client.get("/api/incidents/INC-DOES-NOT-EXIST")
        assert missing.status_code == 404
    finally:
        ledger.close()


async def test_analyze_with_and_without_memory_and_answers() -> None:
    client, ledger = await _client()
    try:
        demo = client.get("/api/demo-alerts").json()[0]
        alert = {
            "service": demo["service"],
            "title": demo["title"],
            "summary": demo["summary"],
            "untrusted_logs": demo["untrusted_logs"],
            "untrusted_slack_thread": demo["untrusted_slack_thread"],
        }

        with_mem = client.post("/api/incidents/analyze", json={"alert": alert, "use_memory": True})
        assert with_mem.status_code == 200
        wm = with_mem.json()
        assert wm["memory_status"] == "ok"
        assert any(m["incident_id"] == "INC-1042" for m in wm["similar_incidents"])
        assert wm["degraded"] is True  # Groq not configured in unit tests -> honest fallback!

        without_mem = client.post(
            "/api/incidents/analyze", json={"alert": alert, "use_memory": False}
        )
        assert without_mem.status_code == 200
        wo = without_mem.json()
        assert wo["memory_status"] == "no_match"
        assert wo["similar_incidents"] == []
        assert wo["ranked_remediation"] == []

        reranked = client.post(
            "/api/incidents/analyze",
            json={
                "alert": alert,
                "use_memory": True,
                "answers": ["Redis pool exhausted waiting=33"],
            },
        )
        assert reranked.status_code == 200
        assert reranked.json()["memory_status"] == "ok"
    finally:
        ledger.close()
