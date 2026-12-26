"""Domain Pydantic v2 models for SRE Memory (Step 2).

All alert logs and Slack threads are modeled explicitly as untrusted data fields
so downstream code never treats them as LLM instructions.
Remediation actions reference a fixed catalogue of stable `action_id` values and
are always human-approved records — never executed automatically.
"""

from __future__ import annotations

from datetime import datetime
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

ServiceName = Literal["payments-api", "auth-service", "orders-worker", "search-api"]

FailureFamily = Literal[
    "redis_pool_exhaustion",
    "bad_deploy",
    "db_lock_contention",
    "expired_certificate",
    "queue_backlog",
    "memory_leak",
]

Severity = Literal["SEV1", "SEV2", "SEV3"]

ActionOutcome = Literal["worked", "failed", "partial", "not_tried"]

TimelineEventKind = Literal["alert", "investigation", "mitigation", "resolution", "comms"]

# "runtime" marks records created by a human resolution at runtime, so they can never be
# mistaken for a seeded or held-out eval incident.
DatasetSplit = Literal["seed", "eval", "runtime"]

SERVICE_NAMES: Final[frozenset[str]] = frozenset(
    {"payments-api", "auth-service", "orders-worker", "search-api"}
)

ACTION_CATALOGUE: Final[dict[str, str]] = {
    "rollback_deploy": "Roll back service to previous known-good release.",
    "increase_redis_pool": "Increase Redis client max connections and pool timeout.",
    "restart_pods": "Perform a rolling restart of affected service pods.",
    "disable_feature_flag": "Disable newly enabled feature flag in flag service.",
    "kill_blocking_txn": "Terminate long-running blocking database transaction.",
    "add_db_index": "Create missing database index concurrently.",
    "throttle_batch_job": "Pause or rate-limit competing batch or migration job.",
    "rotate_tls_cert": "Rotate and deploy replacement TLS/mTLS certificate.",
    "flush_stale_cert_cache": "Reload ingress or sidecar certificate cache after rotation.",
    "scale_workers": "Horizontally scale queue worker replicas.",
    "requeue_poison_messages": "Quarantine poison/malformed messages to DLQ.",
    "purge_stale_cache": "Flush corrupted or stale cache namespace.",
    "raise_memory_limit": "Temporarily raise container memory limit to reduce OOM kills.",
    "fix_connection_leak_hotfix": "Deploy reviewed hotfix closing leaked clients or buffers.",
    "enable_read_replica_routing": "Shift read-heavy queries to database read replica.",
    "revert_config_change": "Revert bad runtime configuration or environment change.",
}


class Alert(BaseModel):
    """Incoming alert payload with untrusted logs and Slack thread."""

    model_config = ConfigDict(extra="forbid")

    alert_id: str = Field(min_length=1)
    service: ServiceName
    severity: Severity
    title: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    triggered_at: datetime
    untrusted_logs: list[str] = Field(min_length=1)
    untrusted_slack_thread: list[str] = Field(min_length=1)


class TimelineEvent(BaseModel):
    """Single chronological event during an incident lifecycle."""

    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(min_length=1)
    timestamp: datetime
    actor: str = Field(min_length=1)
    kind: TimelineEventKind
    summary: str = Field(min_length=1)


class RootCause(BaseModel):
    """Confirmed root cause classification for a historical incident."""

    model_config = ConfigDict(extra="forbid")

    family: FailureFamily
    summary: str = Field(min_length=1)
    contributing_factors: list[str] = Field(default_factory=list)
    is_trap: bool = False
    trap_note: str | None = None


class RemediationAction(BaseModel):
    """Human-performed (or unattempted) remediation step from the fixed catalogue."""

    model_config = ConfigDict(extra="forbid")

    action_id: str = Field(min_length=1)
    description: str = Field(min_length=1)
    outcome: ActionOutcome
    executed_by: str = Field(min_length=1)
    notes: str = Field(min_length=1)
    applied_at: datetime | None = None

    @field_validator("action_id")
    @classmethod
    def validate_known_action_id(cls, value: str) -> str:
        """Reject any action_id not present in ACTION_CATALOGUE."""
        if value not in ACTION_CATALOGUE:
            known = ", ".join(sorted(ACTION_CATALOGUE))
            raise ValueError(f"Unknown action_id '{value}'. Must be one of: {known}")
        return value


class Postmortem(BaseModel):
    """Short fictional postmortem summarizing impact, resolution, and follow-ups."""

    model_config = ConfigDict(extra="forbid")

    postmortem_id: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    impact: str = Field(min_length=1)
    detection: str = Field(min_length=1)
    resolution: str = Field(min_length=1)
    follow_ups: list[str] = Field(min_length=1)
    published_at: datetime


class ServiceOwnership(BaseModel):
    """Ownership metadata for one of the four demo services."""

    model_config = ConfigDict(extra="forbid")

    service: ServiceName
    team: str = Field(min_length=1)
    slack_channel: str = Field(min_length=1)
    oncall_rotation: str = Field(min_length=1)
    tier: Literal["tier-1", "tier-2"]
    primary_repo: str = Field(min_length=1)


class Incident(BaseModel):
    """Complete incident record containing alert, timeline, root cause, actions, and postmortem."""

    model_config = ConfigDict(extra="forbid")

    incident_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    service: ServiceName
    severity: Severity
    started_at: datetime
    resolved_at: datetime
    alert: Alert
    timeline: list[TimelineEvent] = Field(min_length=1)
    root_cause: RootCause
    actions: list[RemediationAction] = Field(min_length=1)
    postmortem: Postmortem
    split: DatasetSplit
    tags: list[str] = Field(default_factory=list)
