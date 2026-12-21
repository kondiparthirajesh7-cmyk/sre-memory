"""Validator for seed and eval incident datasets.

Checks:
- Unique IDs (incident_id, alert_id, event_id, postmortem_id)
- Valid timezone-aware chronological timelines
- Known action_ids from ACTION_CATALOGUE
- Known services matching ServiceOwnership records
- Correct split labels ('seed' vs 'eval')
- Zero ID overlap between seed and eval datasets
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from sre_memory.models import ACTION_CATALOGUE, Incident, ServiceOwnership

if TYPE_CHECKING:
    from datetime import datetime


class ValidationReport(BaseModel):
    """Structured result from validating seed and eval datasets."""

    ok: bool
    seed_count: int
    eval_count: int
    errors: list[str] = Field(default_factory=list)


def _is_tz_aware(ts: datetime) -> bool:
    return ts.tzinfo is not None and ts.utcoffset() is not None


def _check_unique(
    seen: dict[str, str],
    value: str,
    owner: str,
    label: str,
    errors: list[str],
) -> None:
    if value in seen:
        errors.append(f"Duplicate {label} '{value}' in {owner} (already used in {seen[value]}).")
    else:
        seen[value] = owner


def validate_datasets(
    seed_incidents: list[Incident],
    eval_incidents: list[Incident],
    services: list[ServiceOwnership],
) -> ValidationReport:
    """Validate seed incidents, eval incidents, and service ownership records."""
    errors: list[str] = []

    known_services = {svc.service for svc in services}
    if len(known_services) != len(services):
        errors.append("Duplicate service entries found in service ownership records.")

    seed_ids: dict[str, set[str]] = {
        "incident_id": set(),
        "alert_id": set(),
        "event_id": set(),
        "postmortem_id": set(),
    }
    eval_ids: dict[str, set[str]] = {
        "incident_id": set(),
        "alert_id": set(),
        "event_id": set(),
        "postmortem_id": set(),
    }

    for expected_split, incidents, bucket in (
        ("seed", seed_incidents, seed_ids),
        ("eval", eval_incidents, eval_ids),
    ):
        seen_incidents: dict[str, str] = {}
        seen_alerts: dict[str, str] = {}
        seen_events: dict[str, str] = {}
        seen_postmortems: dict[str, str] = {}

        for inc in incidents:
            label = f"{expected_split}:{inc.incident_id}"

            if inc.split != expected_split:
                errors.append(
                    f"{label} has split='{inc.split}', expected split='{expected_split}'."
                )

            _check_unique(seen_incidents, inc.incident_id, label, "incident_id", errors)
            _check_unique(seen_alerts, inc.alert.alert_id, label, "alert_id", errors)
            _check_unique(
                seen_postmortems, inc.postmortem.postmortem_id, label, "postmortem_id", errors
            )

            bucket["incident_id"].add(inc.incident_id)
            bucket["alert_id"].add(inc.alert.alert_id)
            bucket["postmortem_id"].add(inc.postmortem.postmortem_id)

            if inc.service not in known_services:
                errors.append(f"{label} references unknown service '{inc.service}'.")
            if inc.alert.service != inc.service:
                errors.append(
                    f"{label} alert.service '{inc.alert.service}' "
                    f"!= incident.service '{inc.service}'."
                )

            # Timezone awareness checks
            for field_name, ts in (
                ("alert.triggered_at", inc.alert.triggered_at),
                ("started_at", inc.started_at),
                ("resolved_at", inc.resolved_at),
                ("postmortem.published_at", inc.postmortem.published_at),
            ):
                if not _is_tz_aware(ts):
                    errors.append(f"{label} timestamp {field_name} must be timezone-aware.")

            # Core ordering
            if inc.alert.triggered_at > inc.started_at:
                errors.append(f"{label} alert.triggered_at is after started_at.")
            if inc.started_at > inc.resolved_at:
                errors.append(f"{label} started_at is after resolved_at.")
            if inc.postmortem.published_at < inc.resolved_at:
                errors.append(f"{label} postmortem.published_at is before resolved_at.")

            # Timeline ordering and uniqueness
            prev_ts: datetime | None = None
            for event in inc.timeline:
                _check_unique(seen_events, event.event_id, label, "event_id", errors)
                bucket["event_id"].add(event.event_id)

                if not _is_tz_aware(event.timestamp):
                    errors.append(f"{label} event '{event.event_id}' timestamp must be tz-aware.")
                    continue

                if event.timestamp < inc.alert.triggered_at or event.timestamp > inc.resolved_at:
                    errors.append(
                        f"{label} event '{event.event_id}' falls outside "
                        "[alert.triggered_at, resolved_at]."
                    )
                if prev_ts is not None and event.timestamp < prev_ts:
                    errors.append(
                        f"{label} timeline is out of chronological order at {event.event_id}."
                    )
                prev_ts = event.timestamp

            # Actions catalogue + timestamp sanity
            for action in inc.actions:
                if action.action_id not in ACTION_CATALOGUE:
                    errors.append(f"{label} references unknown action_id '{action.action_id}'.")
                if action.outcome == "not_tried" and action.applied_at is not None:
                    errors.append(
                        f"{label} action '{action.action_id}' has outcome='not_tried' "
                        "but sets applied_at."
                    )
                if action.applied_at is not None:
                    if not _is_tz_aware(action.applied_at):
                        errors.append(
                            f"{label} action '{action.action_id}' applied_at must be tz-aware."
                        )
                    elif action.applied_at < inc.started_at or action.applied_at > inc.resolved_at:
                        errors.append(
                            f"{label} action '{action.action_id}' applied_at falls outside "
                            "[started_at, resolved_at]."
                        )

    # Zero overlap check between seed and eval
    for id_kind in ("incident_id", "alert_id", "event_id", "postmortem_id"):
        overlap = sorted(seed_ids[id_kind] & eval_ids[id_kind])
        if overlap:
            errors.append(f"Overlap between seed and eval datasets for {id_kind}: {overlap}")

    return ValidationReport(
        ok=len(errors) == 0,
        seed_count=len(seed_incidents),
        eval_count=len(eval_incidents),
        errors=errors,
    )


def load_json_datasets(
    data_dir: Path = Path("data"),
    eval_dir: Path = Path("eval"),
) -> tuple[list[Incident], list[Incident], list[ServiceOwnership]]:
    """Load and parse JSON dataset files using Pydantic models."""
    services_raw = json.loads((data_dir / "services.json").read_text(encoding="utf-8"))
    seed_raw = json.loads((data_dir / "incidents.json").read_text(encoding="utf-8"))
    eval_raw = json.loads((eval_dir / "incidents.json").read_text(encoding="utf-8"))

    services = [ServiceOwnership.model_validate(item) for item in services_raw]
    seed_incidents = [Incident.model_validate(item) for item in seed_raw]
    eval_incidents = [Incident.model_validate(item) for item in eval_raw]
    return seed_incidents, eval_incidents, services


def main() -> int:
    """CLI entry point for validating generated datasets."""
    seed_incidents, eval_incidents, services = load_json_datasets()
    report = validate_datasets(seed_incidents, eval_incidents, services)
    print(report.model_dump_json(indent=2))
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
