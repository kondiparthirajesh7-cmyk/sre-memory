"""Unit tests for SRE Memory domain Pydantic v2 models."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from sre_memory.models import (
    ACTION_CATALOGUE,
    Alert,
    Postmortem,
    RemediationAction,
    RootCause,
    ServiceOwnership,
    TimelineEvent,
)


def test_action_catalogue_contains_stable_expected_ids() -> None:
    assert "rollback_deploy" in ACTION_CATALOGUE
    assert "increase_redis_pool" in ACTION_CATALOGUE
    assert "restart_pods" in ACTION_CATALOGUE
    assert len(ACTION_CATALOGUE) == 16


def test_remediation_action_rejects_unknown_action_id() -> None:
    with pytest.raises(ValidationError, match="Unknown action_id"):
        RemediationAction(
            action_id="reboot_entire_datacenter",
            description="Bad unknown action.",
            outcome="failed",
            executed_by="oncall-maya",
            notes="Should fail validation.",
        )


def test_remediation_action_rejects_invalid_outcome() -> None:
    with pytest.raises(ValidationError):
        RemediationAction(
            action_id="restart_pods",
            description="Restart pods.",
            outcome="maybe",
            executed_by="oncall-maya",
            notes="Invalid literal.",
        )


def test_models_forbid_extra_fields() -> None:
    now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    with pytest.raises(ValidationError):
        Alert(
            alert_id="ALT-1",
            service="payments-api",
            severity="SEV1",
            title="Test",
            summary="Test summary",
            triggered_at=now,
            untrusted_logs=["log"],
            untrusted_slack_thread=["msg"],
            unexpected_field="boom",  # type: ignore[call-arg]
        )


def test_core_models_construct_cleanly() -> None:
    now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    evt = TimelineEvent(
        event_id="EVT-1",
        timestamp=now,
        actor="alertmanager",
        kind="alert",
        summary="Alert fired",
    )
    rc = RootCause(family="redis_pool_exhaustion", summary="Pool exhausted")
    pm = Postmortem(
        postmortem_id="PM-1",
        summary="Summary",
        impact="Impact",
        detection="Detection",
        resolution="Resolution",
        follow_ups=["Add pool alert"],
        published_at=now,
    )
    owner = ServiceOwnership(
        service="payments-api",
        team="Team Payments",
        slack_channel="#payments-oncall",
        oncall_rotation="payments-primary",
        tier="tier-1",
        primary_repo="acme/payments-api",
    )
    assert evt.kind == "alert"
    assert rc.family == "redis_pool_exhaustion"
    assert pm.follow_ups == ["Add pool alert"]
    assert owner.tier == "tier-1"
