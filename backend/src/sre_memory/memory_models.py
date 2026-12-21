"""Typed models, document ID helpers, narrative builders, and fact grouping for Hindsight."""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from sre_memory.models import Incident, ServiceOwnership

RecordKind = Literal["episodic", "semantic", "procedural"]
TagsMatch = Literal["any", "all", "any_strict", "all_strict", "exact"]


class MemoryUnavailableError(RuntimeError):
    """Raised when Hindsight cannot be reached, fails, or fails retain verification."""


def make_document_id(record_id: str, kind: RecordKind) -> str:
    """Build deterministic document_id (<id>:<kind>) so reseeding upserts in place."""
    return f"{record_id}:{kind}"


def parse_document_id(document_id: str | None) -> tuple[str | None, RecordKind | None]:
    """Extract (record_id, kind) from a document_id produced by `make_document_id`."""
    if not document_id or ":" not in document_id:
        return None, None
    record_id, raw_kind = document_id.rsplit(":", 1)
    if not record_id:
        return None, None
    if raw_kind == "episodic":
        return record_id, "episodic"
    if raw_kind == "semantic":
        return record_id, "semantic"
    if raw_kind == "procedural":
        return record_id, "procedural"
    return None, None


class MemoryDocument(BaseModel):
    """One structured memory document prepared for Hindsight retain/upsert."""

    model_config = ConfigDict(extra="forbid")

    document_id: str = Field(min_length=1)
    record_id: str = Field(min_length=1)
    kind: RecordKind
    content: str = Field(min_length=1)
    context: str = Field(min_length=1)
    timestamp: str | None = None
    tags: list[str] = Field(default_factory=list)
    metadata: dict[str, str] = Field(default_factory=dict)


class RecalledFact(BaseModel):
    """Normalized extracted fact returned from Hindsight recall."""

    model_config = ConfigDict(extra="forbid")

    fact_id: str
    text: str
    document_id: str | None = None
    record_id: str | None = None
    record_kind: RecordKind | None = None
    tags: list[str] = Field(default_factory=list)
    occurred_start: str | None = None
    score: float | None = None


class RecalledIncidentGroup(BaseModel):
    """Extracted Hindsight facts grouped by source incident via document_id."""

    model_config = ConfigDict(extra="forbid")

    incident_id: str
    document_ids: list[str]
    tags: list[str]
    facts: list[RecalledFact]
    best_score: float | None = None


class RetainVerificationResult(BaseModel):
    """Confirmation that retain finished synchronously and is recallable."""

    model_config = ConfigDict(extra="forbid")

    bank_id: str
    document_id: str
    items_count: int
    verified_recallable: bool
    recalled_fact_count: int


class ReflectResult(BaseModel):
    """Normalized synthesis result from Hindsight reflect."""

    model_config = ConfigDict(extra="forbid")

    text: str
    abstained: bool | None = None


def build_episodic_document(incident: Incident) -> MemoryDocument:
    """Build episodic incident narrative with structured facts, real timestamp, and tags."""
    error_lines = [
        line for line in incident.alert.untrusted_logs if "ERROR" in line or "WARN" in line
    ]
    error_signature = "; ".join(error_lines[:3]) if error_lines else incident.alert.summary
    actions_lines = [f"- {a.action_id} ({a.outcome}): {a.notes}" for a in incident.actions]
    outcomes_present = sorted({a.outcome for a in incident.actions})

    factors = ", ".join(incident.root_cause.contributing_factors) or "none noted"
    content = "\n".join(
        [
            f"Incident {incident.incident_id} ({incident.severity}) on service {incident.service}.",
            f"Occurred at {incident.started_at.isoformat()} "
            f"and resolved at {incident.resolved_at.isoformat()}.",
            f"Title: {incident.title}.",
            f"Symptoms: {incident.alert.summary}",
            f"Error signature: {error_signature}",
            f"Confirmed root cause ({incident.root_cause.family}): {incident.root_cause.summary}",
            f"Contributing factors: {factors}.",
            "Actions and outcomes:",
            *actions_lines,
            f"Impact: {incident.postmortem.impact}",
            f"Resolution: {incident.postmortem.resolution}",
            f"Follow-ups: {'; '.join(incident.postmortem.follow_ups)}",
        ]
    )

    tags = sorted(
        {
            f"service:{incident.service}",
            "kind:episodic",
            f"family:{incident.root_cause.family}",
            f"severity:{incident.severity}",
            *(f"outcome:{outcome}" for outcome in outcomes_present),
        }
    )

    return MemoryDocument(
        document_id=make_document_id(incident.incident_id, "episodic"),
        record_id=incident.incident_id,
        kind="episodic",
        content=content,
        context=f"Episodic SRE incident record for {incident.service} ({incident.incident_id})",
        timestamp=incident.started_at.isoformat(),
        tags=tags,
        metadata={
            "incident_id": incident.incident_id,
            "service": incident.service,
            "record_kind": "episodic",
            "split": incident.split,
        },
    )


def build_procedural_document(incident: Incident) -> MemoryDocument:
    """Build procedural memory capturing what remediations worked, failed, or partially worked."""
    action_lines = [
        f"- Action {a.action_id} ({a.description}) "
        f"outcome={a.outcome} by {a.executed_by}: {a.notes}"
        for a in incident.actions
    ]
    outcomes_present = sorted({a.outcome for a in incident.actions})
    action_ids = sorted({a.action_id for a in incident.actions})

    content = "\n".join(
        [
            f"Procedural lessons from incident {incident.incident_id} on {incident.service}.",
            f"Failure family: {incident.root_cause.family}.",
            f"Symptoms seen: {incident.alert.summary}",
            f"Root cause: {incident.root_cause.summary}",
            "Remediation playbook outcomes (human-executed):",
            *action_lines,
        ]
    )

    tags = sorted(
        {
            f"service:{incident.service}",
            "kind:procedural",
            f"family:{incident.root_cause.family}",
            *(f"outcome:{outcome}" for outcome in outcomes_present),
            *(f"action:{action_id}" for action_id in action_ids),
        }
    )

    return MemoryDocument(
        document_id=make_document_id(incident.incident_id, "procedural"),
        record_id=incident.incident_id,
        kind="procedural",
        content=content,
        context=f"Procedural remediation outcomes for {incident.service} ({incident.incident_id})",
        timestamp=incident.resolved_at.isoformat(),
        tags=tags,
        metadata={
            "incident_id": incident.incident_id,
            "service": incident.service,
            "record_kind": "procedural",
            "split": incident.split,
        },
    )


def build_semantic_document(
    ownership: ServiceOwnership,
    dependencies: list[str] | None = None,
) -> MemoryDocument:
    """Build semantic memory for service ownership, on-call routing, and dependencies."""
    deps_text = ", ".join(dependencies) if dependencies else "see service catalog"
    content = "\n".join(
        [
            f"Service ownership for {ownership.service}.",
            f"Team: {ownership.team} (tier: {ownership.tier}).",
            f"Slack channel: {ownership.slack_channel}.",
            f"On-call rotation: {ownership.oncall_rotation}.",
            f"Repository: {ownership.primary_repo}.",
            f"Known dependencies: {deps_text}.",
        ]
    )
    tags = sorted({f"service:{ownership.service}", "kind:semantic"})
    return MemoryDocument(
        document_id=make_document_id(ownership.service, "semantic"),
        record_id=ownership.service,
        kind="semantic",
        content=content,
        context=f"Semantic ownership and dependency profile for {ownership.service}",
        timestamp="unset",
        tags=tags,
        metadata={
            "service": ownership.service,
            "record_kind": "semantic",
        },
    )


def group_facts_by_incident(facts: list[RecalledFact]) -> list[RecalledIncidentGroup]:
    """Group extracted Hindsight facts back to source incidents using document_id."""
    grouped: dict[str, list[RecalledFact]] = defaultdict(list)
    for fact in facts:
        record_id, record_kind = parse_document_id(fact.document_id)
        if record_kind == "semantic" or record_id is None:
            continue
        grouped[record_id].append(fact)

    groups: list[RecalledIncidentGroup] = []
    for incident_id, inc_facts in grouped.items():
        doc_ids = sorted({f.document_id for f in inc_facts if f.document_id is not None})
        tags = sorted({tag for f in inc_facts for tag in f.tags})
        scores = [f.score for f in inc_facts if f.score is not None]
        best_score = max(scores) if scores else None
        groups.append(
            RecalledIncidentGroup(
                incident_id=incident_id,
                document_ids=doc_ids,
                tags=tags,
                facts=inc_facts,
                best_score=best_score,
            )
        )

    groups.sort(
        key=lambda g: (
            g.best_score is not None,
            g.best_score if g.best_score is not None else -1.0,
            g.incident_id,
        ),
        reverse=True,
    )
    return groups
