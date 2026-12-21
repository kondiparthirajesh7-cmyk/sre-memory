"""Unit tests for the rebuildable SQLite raw-record store and outcome ledger."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from sre_memory.dataset_validator import load_json_datasets
from sre_memory.ledger import SQLiteLedger
from sre_memory.models import RemediationAction


def test_ledger_rebuilds_from_seed_and_preserves_runtime_outcomes() -> None:
    seed_incidents, _, _ = load_json_datasets(Path("data"), Path("eval"))
    ledger = SQLiteLedger(":memory:")
    try:
        ledger.rebuild_from_seed(seed_incidents)
        inc_1042 = ledger.get_incident("INC-1042")
        assert inc_1042 is not None
        assert inc_1042.service == "payments-api"
        assert ledger.get_incident("EVAL-2001") is None

        runtime_action = RemediationAction(
            action_id="rollback_deploy",
            description="Rollback deploy",
            outcome="worked",
            executed_by="oncall-maya",
            notes="Runtime verification entry",
            applied_at=datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
        )
        ledger.append_outcome("INC-1042", runtime_action)
        rows = ledger.get_outcomes_for_incidents(["INC-1042"])
        assert len(rows) == 4
        assert rows[-1] == ("INC-1042", "rollback_deploy", "worked")

        # Full rebuild from seed + runtime outcomes reproduces exact state
        ledger.rebuild_from_seed(seed_incidents, runtime_outcomes=[("INC-1042", runtime_action)])
        rebuilt_rows = ledger.get_outcomes_for_incidents(["INC-1042"])
        assert rebuilt_rows == rows
    finally:
        ledger.close()


def test_ledger_load_seed_file_round_trip() -> None:
    ledger = SQLiteLedger(":memory:")
    try:
        ledger.load_seed_file(Path("data/incidents.json"))
        found = ledger.get_incidents_by_ids(["INC-1001", "INC-1042", "MISSING"])
        assert set(found) == {"INC-1001", "INC-1042"}
    finally:
        ledger.close()
