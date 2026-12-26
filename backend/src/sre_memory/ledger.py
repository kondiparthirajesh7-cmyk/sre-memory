"""Rebuildable SQLite raw-record store and exact outcome ledger.

Hindsight remains the central memory layer (search & recall). SQLite stores ONLY:
1. `raw_incidents` — raw incident payloads for display and deterministic feature extraction
2. `outcome_ledger` — exact human-verified action outcomes for deterministic counting
3. `resolutions` — idempotency tracking, correction history, and pending Hindsight retain queue

All tables are rebuildable from `data/incidents.json` plus stored runtime outcomes/resolutions.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel

from sre_memory.models import ActionOutcome, Incident, RemediationAction

if TYPE_CHECKING:
    from collections.abc import Sequence

LearnStatus = Literal["learned", "pending"]


class IdempotencyConflictError(ValueError):
    """Raised when an idempotency_key is reused with a different payload for the same incident."""


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS raw_incidents (
    incident_id TEXT PRIMARY KEY,
    service TEXT NOT NULL,
    family TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    source TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outcome_ledger (
    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id TEXT NOT NULL,
    action_id TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('worked', 'failed', 'partial', 'not_tried')),
    executed_by TEXT NOT NULL,
    notes TEXT NOT NULL,
    applied_at TEXT,
    source TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS resolutions (
    incident_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    resolution_json TEXT NOT NULL,
    learn_status TEXT NOT NULL CHECK (learn_status IN ('learned', 'pending')),
    learn_attempts INTEGER NOT NULL DEFAULT 0,
    last_learn_error TEXT,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_outcome_ledger_incident ON outcome_ledger (incident_id);
CREATE INDEX IF NOT EXISTS idx_outcome_ledger_action ON outcome_ledger (action_id);
CREATE INDEX IF NOT EXISTS idx_resolutions_learn_status ON resolutions (learn_status);
"""


class StoredResolution(BaseModel):
    """Persisted metadata for an engineer-submitted incident resolution."""

    incident_id: str
    idempotency_key: str
    payload_hash: str
    resolution_json: str
    learn_status: LearnStatus
    learn_attempts: int
    last_learn_error: str | None = None
    updated_at: str


class SQLiteLedger:
    """Minimal rebuildable SQLite store for raw incident records and exact outcome counts."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._db_path = str(db_path)
        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA_SQL)
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def rebuild_from_seed(
        self,
        seed_incidents: Sequence[Incident],
        runtime_outcomes: Sequence[tuple[str, RemediationAction]] = (),
    ) -> None:
        """Wipe and deterministically rebuild raw_incidents, outcome_ledger, and resolutions."""
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM outcome_ledger")
            self._conn.execute("DELETE FROM raw_incidents")
            self._conn.execute("DELETE FROM resolutions")
            for inc in seed_incidents:
                self._conn.execute(
                    """
                    INSERT INTO raw_incidents (incident_id, service, family, payload_json, source)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        inc.incident_id,
                        inc.service,
                        inc.root_cause.family,
                        inc.model_dump_json(),
                        "seed",
                    ),
                )
                for action in inc.actions:
                    self._insert_outcome(inc.incident_id, action, source="seed")

            for incident_id, action in runtime_outcomes:
                self._insert_outcome(incident_id, action, source="runtime")

    def _insert_outcome(self, incident_id: str, action: RemediationAction, source: str) -> None:
        self._conn.execute(
            """
            INSERT INTO outcome_ledger (
                incident_id, action_id, outcome, executed_by, notes, applied_at, source
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                incident_id,
                action.action_id,
                action.outcome,
                action.executed_by,
                action.notes,
                action.applied_at.isoformat() if action.applied_at is not None else None,
                source,
            ),
        )

    def append_outcome(self, incident_id: str, action: RemediationAction) -> None:
        """Append a runtime human-verified outcome entry."""
        with self._lock, self._conn:
            self._insert_outcome(incident_id, action, source="runtime")

    def get_resolution(self, incident_id: str) -> StoredResolution | None:
        """Return persisted resolution tracking row if one exists."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT incident_id, idempotency_key, payload_hash, resolution_json,
                       learn_status, learn_attempts, last_learn_error, updated_at
                FROM resolutions
                WHERE incident_id = ?
                """,
                (incident_id,),
            ).fetchone()
        if row is None:
            return None
        raw_status = str(row["learn_status"])
        learn_status: LearnStatus = "learned" if raw_status == "learned" else "pending"
        return StoredResolution(
            incident_id=str(row["incident_id"]),
            idempotency_key=str(row["idempotency_key"]),
            payload_hash=str(row["payload_hash"]),
            resolution_json=str(row["resolution_json"]),
            learn_status=learn_status,
            learn_attempts=int(row["learn_attempts"]),
            last_learn_error=(
                str(row["last_learn_error"]) if row["last_learn_error"] is not None else None
            ),
            updated_at=str(row["updated_at"]),
        )

    def save_resolution(
        self,
        incident: Incident,
        idempotency_key: str,
        payload_hash: str,
        updated_at: str,
    ) -> Literal["saved", "corrected", "idempotent_replay"]:
        """Atomically save or replace an incident resolution without double counting.

        - Exact replay (same idempotency_key + payload_hash): no-op -> 'idempotent_replay'.
        - Existing incident (seed or prior runtime): replaces the ledger rows for the
          actions in THIS payload and leaves every other action's history alone
          -> 'corrected'. A correction must never erase outcomes it does not mention.
        - Brand-new incident: inserts raw record + outcome rows -> 'saved'.
        """
        with self._lock, self._conn:
            existing_res = self._conn.execute(
                "SELECT idempotency_key, payload_hash FROM resolutions WHERE incident_id = ?",
                (incident.incident_id,),
            ).fetchone()
            if existing_res is not None and str(existing_res["idempotency_key"]) == idempotency_key:
                if str(existing_res["payload_hash"]) == payload_hash:
                    return "idempotent_replay"
                raise IdempotencyConflictError(
                    f"Idempotency key '{idempotency_key}' was already used with a different "
                    f"payload for incident '{incident.incident_id}'. Use a new key for corrections."
                )

            existing_inc = self._conn.execute(
                "SELECT incident_id FROM raw_incidents WHERE incident_id = ?",
                (incident.incident_id,),
            ).fetchone()
            is_correction = existing_res is not None or existing_inc is not None

            # Replace the ledger rows for the actions in this payload only, so a correction
            # never silently deletes outcome history for actions it does not mention.
            submitted_action_ids = sorted({action.action_id for action in incident.actions})
            if submitted_action_ids:
                placeholders = ",".join("?" for _ in submitted_action_ids)
                self._conn.execute(
                    "DELETE FROM outcome_ledger "
                    f"WHERE incident_id = ? AND action_id IN ({placeholders})",
                    (incident.incident_id, *submitted_action_ids),
                )
            self._conn.execute(
                """
                INSERT INTO raw_incidents (incident_id, service, family, payload_json, source)
                VALUES (?, ?, ?, ?, 'runtime')
                ON CONFLICT(incident_id) DO UPDATE SET
                    service = excluded.service,
                    family = excluded.family,
                    payload_json = excluded.payload_json,
                    source = 'runtime'
                """,
                (
                    incident.incident_id,
                    incident.service,
                    incident.root_cause.family,
                    incident.model_dump_json(),
                ),
            )
            for action in incident.actions:
                self._insert_outcome(incident.incident_id, action, source="runtime")

            self._conn.execute(
                """
                INSERT INTO resolutions (
                    incident_id, idempotency_key, payload_hash, resolution_json,
                    learn_status, learn_attempts, last_learn_error, updated_at
                )
                VALUES (?, ?, ?, ?, 'pending', 0, NULL, ?)
                ON CONFLICT(incident_id) DO UPDATE SET
                    idempotency_key = excluded.idempotency_key,
                    payload_hash = excluded.payload_hash,
                    resolution_json = excluded.resolution_json,
                    learn_status = 'pending',
                    learn_attempts = 0,
                    last_learn_error = NULL,
                    updated_at = excluded.updated_at
                """,
                (
                    incident.incident_id,
                    idempotency_key,
                    payload_hash,
                    incident.model_dump_json(),
                    updated_at,
                ),
            )
            return "corrected" if is_correction else "saved"

    def mark_resolution_learned(self, incident_id: str, updated_at: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE resolutions
                SET learn_status = 'learned',
                    learn_attempts = learn_attempts + 1,
                    last_learn_error = NULL,
                    updated_at = ?
                WHERE incident_id = ?
                """,
                (updated_at, incident_id),
            )

    def mark_resolution_pending(self, incident_id: str, error: str, updated_at: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE resolutions
                SET learn_status = 'pending',
                    learn_attempts = learn_attempts + 1,
                    last_learn_error = ?,
                    updated_at = ?
                WHERE incident_id = ?
                """,
                (error, updated_at, incident_id),
            )

    def list_pending_resolutions(self) -> list[StoredResolution]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT incident_id, idempotency_key, payload_hash, resolution_json,
                       learn_status, learn_attempts, last_learn_error, updated_at
                FROM resolutions
                WHERE learn_status = 'pending'
                ORDER BY updated_at ASC
                """
            ).fetchall()
        return [
            StoredResolution(
                incident_id=str(row["incident_id"]),
                idempotency_key=str(row["idempotency_key"]),
                payload_hash=str(row["payload_hash"]),
                resolution_json=str(row["resolution_json"]),
                learn_status="pending",
                learn_attempts=int(row["learn_attempts"]),
                last_learn_error=(
                    str(row["last_learn_error"]) if row["last_learn_error"] is not None else None
                ),
                updated_at=str(row["updated_at"]),
            )
            for row in rows
        ]

    def get_incident(self, incident_id: str) -> Incident | None:
        """Fetch one raw incident record by ID."""
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM raw_incidents WHERE incident_id = ?",
                (incident_id,),
            ).fetchone()
        if row is None:
            return None
        return Incident.model_validate_json(str(row["payload_json"]))

    def get_incidents_by_ids(self, incident_ids: Sequence[str]) -> dict[str, Incident]:
        """Fetch multiple raw incident records by ID."""
        if not incident_ids:
            return {}
        placeholders = ",".join("?" for _ in incident_ids)
        with self._lock:
            rows = self._conn.execute(
                "SELECT incident_id, payload_json FROM raw_incidents "
                f"WHERE incident_id IN ({placeholders})",
                tuple(incident_ids),
            ).fetchall()
        return {
            str(row["incident_id"]): Incident.model_validate_json(str(row["payload_json"]))
            for row in rows
        }

    def get_outcomes_for_incidents(
        self,
        incident_ids: Sequence[str],
    ) -> list[tuple[str, str, ActionOutcome]]:
        """Return exact (incident_id, action_id, outcome) rows for the given incidents."""
        if not incident_ids:
            return []
        placeholders = ",".join("?" for _ in incident_ids)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT incident_id, action_id, outcome
                FROM outcome_ledger
                WHERE incident_id IN ({placeholders})
                ORDER BY entry_id ASC
                """,
                tuple(incident_ids),
            ).fetchall()
        results: list[tuple[str, str, ActionOutcome]] = []
        for row in rows:
            outcome = str(row["outcome"])
            if outcome == "worked":
                results.append((str(row["incident_id"]), str(row["action_id"]), "worked"))
            elif outcome == "failed":
                results.append((str(row["incident_id"]), str(row["action_id"]), "failed"))
            elif outcome == "partial":
                results.append((str(row["incident_id"]), str(row["action_id"]), "partial"))
            elif outcome == "not_tried":
                results.append((str(row["incident_id"]), str(row["action_id"]), "not_tried"))
        return results

    def load_seed_file(self, incidents_path: Path = Path("data/incidents.json")) -> None:
        """Convenience helper to rebuild from a JSON seed file."""
        raw = json.loads(incidents_path.read_text(encoding="utf-8"))
        incidents = [Incident.model_validate(item) for item in raw]
        self.rebuild_from_seed(incidents)
