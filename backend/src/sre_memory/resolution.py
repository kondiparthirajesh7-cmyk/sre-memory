"""Resolution workflow: confirmation summary, idempotent ledger save, Hindsight retain/retry,
'what changed' before/after diff, and reflect synthesis summaries.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from sre_memory.ledger import IdempotencyConflictError, SQLiteLedger
from sre_memory.memory_models import (
    MemoryUnavailableError,
    build_episodic_document,
    build_procedural_document,
)
from sre_memory.models import (
    ACTION_CATALOGUE,
    ActionOutcome,
    Alert,
    FailureFamily,
    Incident,
    Postmortem,
    RemediationAction,
    RootCause,
    ServiceName,
    Severity,
    TimelineEvent,
)
from sre_memory.ranking import AlertQuery, AnalysisResult, ConfidenceLevel, analyze_incident

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from sre_memory.memory_store import MemoryStoreProtocol

_INCIDENT_LOCKS: dict[str, asyncio.Lock] = {}
_INCIDENT_LOCK_USERS: dict[str, int] = {}


@asynccontextmanager
async def _incident_lock(incident_id: str) -> AsyncIterator[None]:
    """Serialize resolutions per incident and drop the lock when the last user leaves.

    The map used to grow forever, one lock per incident id, and kept asyncio.Lock objects
    bound to a dead event loop after a test client shut down.
    """
    lock = _INCIDENT_LOCKS.get(incident_id)
    if lock is None:
        lock = asyncio.Lock()
        _INCIDENT_LOCKS[incident_id] = lock
    _INCIDENT_LOCK_USERS[incident_id] = _INCIDENT_LOCK_USERS.get(incident_id, 0) + 1
    try:
        async with lock:
            yield
    finally:
        remaining = _INCIDENT_LOCK_USERS.get(incident_id, 1) - 1
        if remaining > 0:
            _INCIDENT_LOCK_USERS[incident_id] = remaining
        else:
            _INCIDENT_LOCK_USERS.pop(incident_id, None)
            _INCIDENT_LOCKS.pop(incident_id, None)


class ResolutionActionInput(BaseModel):
    """One human-executed (or not tried) action submitted in an incident resolution."""

    model_config = ConfigDict(extra="forbid")

    action_id: str = Field(min_length=1)
    outcome: ActionOutcome
    executed_by: str = Field(min_length=1)
    notes: str = Field(min_length=1)

    @field_validator("action_id")
    @classmethod
    def validate_action_id(cls, value: str) -> str:
        if value not in ACTION_CATALOGUE:
            known = ", ".join(sorted(ACTION_CATALOGUE))
            raise ValueError(f"Unknown action_id '{value}'. Must be one of: {known}")
        return value


class ResolutionRequest(BaseModel):
    """Payload for POST /incidents/{id}/resolution."""

    model_config = ConfigDict(extra="forbid")

    idempotency_key: str = Field(min_length=1, max_length=128)
    confirm: bool = False
    service: ServiceName
    severity: Severity = "SEV2"
    title: str = Field(min_length=1, max_length=300)
    symptom: str = Field(min_length=1, max_length=4000)
    untrusted_logs: list[str] = Field(default_factory=list, max_length=200)
    untrusted_slack_thread: list[str] = Field(default_factory=list, max_length=100)
    root_cause_family: FailureFamily
    root_cause_summary: str = Field(min_length=1, max_length=2000)
    time_to_resolve_minutes: int = Field(gt=0, le=100_800)
    actions: list[ResolutionActionInput] = Field(min_length=1, max_length=20)
    notes: str = Field(min_length=1, max_length=4000)
    resolved_at: datetime | None = None
    comparison_alert: AlertQuery | None = None


class RankedActionSnapshot(BaseModel):
    """Point-in-time snapshot of one action's deterministic metrics for before/after diffs."""

    action_id: str
    rank: int
    raw_count_label: str
    smoothed_success_rate: float
    weighted_score: float
    worked_count: int
    partial_count: int
    failed_count: int
    attempts: int


class ResolutionDiff(BaseModel):
    """'What changed' diff comparing ranking, counts, confidence, and questions before vs after."""

    ranking_before: list[RankedActionSnapshot]
    ranking_after: list[RankedActionSnapshot]
    rank_changes: list[str]
    counts_delta: dict[str, dict[str, int]]
    confidence_before: ConfidenceLevel
    confidence_after: ConfidenceLevel
    questions_before: list[str]
    questions_after: list[str]


class ReflectSummary(BaseModel):
    """Hindsight reflect synthesis explicitly labelled as synthesis, NOT verified counts."""

    question: str
    text: str
    abstained: bool | None = None
    label: Literal["synthesis_not_verified_counts"] = "synthesis_not_verified_counts"
    disclaimer: str = "Synthesis from Hindsight reflect — NOT verified ledger counts."
    degraded: bool = False


class ResolutionResponse(BaseModel):
    """Response returned by POST /incidents/{id}/resolution."""

    incident_id: str
    status: Literal["confirmation_required", "saved", "idempotent_replay", "corrected"]
    saved: bool
    learn_status: Literal["learned", "pending", "not_saved"]
    learn_label: str
    learn_error: str | None = None
    confirmation_summary: str
    is_correction: bool
    what_changed: ResolutionDiff | None = None
    reflect_summaries: list[ReflectSummary] = Field(default_factory=list)


def _compute_payload_hash(incident_id: str, req: ResolutionRequest) -> str:
    canonical = req.model_dump(mode="json", exclude={"confirm", "comparison_alert"})
    blob = json.dumps({"incident_id": incident_id, **canonical}, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _build_confirmation_summary(
    incident_id: str, req: ResolutionRequest, is_correction: bool
) -> str:
    action_summary = "; ".join(f"{a.action_id}={a.outcome}" for a in req.actions)
    mode = "CORRECTION (will replace existing record)" if is_correction else "NEW RESOLUTION"
    return (
        f"[{mode}] {incident_id} on {req.service} ({req.severity}): "
        f"root_cause={req.root_cause_family} ('{req.root_cause_summary}'), "
        f"time_to_resolve={req.time_to_resolve_minutes}m, "
        f"actions=[{action_summary}], notes='{req.notes}'. "
        "Set confirm=true to save to SQLite and retain in Hindsight."
    )


def _build_incident_from_resolution(incident_id: str, req: ResolutionRequest) -> Incident:
    resolved_at = req.resolved_at or datetime.now(tz=UTC)
    if resolved_at.tzinfo is None or resolved_at.utcoffset() is None:
        resolved_at = resolved_at.replace(tzinfo=UTC)
    started_at = resolved_at - timedelta(minutes=req.time_to_resolve_minutes)
    triggered_at = started_at - timedelta(minutes=1)

    logs = list(req.untrusted_logs) or [f"{triggered_at.isoformat()} INFO summary: {req.symptom}"]
    slack = list(req.untrusted_slack_thread) or [f"Resolution notes: {req.notes}"]

    alert = Alert(
        alert_id=f"ALT-{incident_id}",
        service=req.service,
        severity=req.severity,
        title=req.title,
        summary=req.symptom,
        triggered_at=triggered_at,
        untrusted_logs=logs,
        untrusted_slack_thread=slack,
    )

    actions: list[RemediationAction] = []
    timeline: list[TimelineEvent] = [
        TimelineEvent(
            event_id=f"EVT-{incident_id}-01",
            timestamp=triggered_at,
            actor="alertmanager",
            kind="alert",
            summary=f"Alert fired: {req.title}",
        ),
        TimelineEvent(
            event_id=f"EVT-{incident_id}-02",
            timestamp=started_at,
            actor=req.actions[0].executed_by,
            kind="investigation",
            summary=f"Triage started for {req.service}.",
        ),
    ]

    event_seq = 2  # alert + investigation are already in the timeline
    for idx, act in enumerate(req.actions):
        applied_at = (
            None
            if act.outcome == "not_tried"
            else min(started_at + timedelta(minutes=idx + 1), resolved_at)
        )
        actions.append(
            RemediationAction(
                action_id=act.action_id,
                description=ACTION_CATALOGUE[act.action_id],
                outcome=act.outcome,
                executed_by=act.executed_by,
                notes=act.notes,
                applied_at=applied_at,
            )
        )
        if applied_at is not None:
            event_seq += 1
            timeline.append(
                TimelineEvent(
                    event_id=f"EVT-{incident_id}-{event_seq:02d}",
                    timestamp=applied_at,
                    actor=act.executed_by,
                    kind="mitigation",
                    summary=f"Human executed '{act.action_id}' -> {act.outcome}: {act.notes}",
                )
            )

    event_seq += 1
    timeline.append(
        TimelineEvent(
            event_id=f"EVT-{incident_id}-{event_seq:02d}",
            timestamp=resolved_at,
            actor=req.actions[0].executed_by,
            kind="resolution",
            summary=f"Resolved in {req.time_to_resolve_minutes}m. Notes: {req.notes}",
        )
    )

    postmortem = Postmortem(
        postmortem_id=f"PM-{incident_id}",
        summary=req.root_cause_summary,
        impact=f"{req.service} affected for {req.time_to_resolve_minutes} minutes.",
        detection=f"Alert {alert.alert_id}: {req.symptom}",
        resolution=req.notes,
        follow_ups=["Review remediation outcome recorded via /incidents/{id}/resolution."],
        published_at=resolved_at,
    )

    return Incident(
        incident_id=incident_id,
        title=req.title,
        service=req.service,
        severity=req.severity,
        started_at=started_at,
        resolved_at=resolved_at,
        alert=alert,
        timeline=timeline,
        root_cause=RootCause(
            family=req.root_cause_family,
            summary=req.root_cause_summary,
        ),
        actions=actions,
        postmortem=postmortem,
        # Runtime records must never claim an eval or seed identity: a resolution saved from
        # the demo used to be written with split="seed" under an EVAL-* id.
        split="runtime",
        tags=sorted({req.service, req.root_cause_family, "runtime-resolution"}),
    )


def _snapshot_ranking(analysis: AnalysisResult) -> list[RankedActionSnapshot]:
    return [
        RankedActionSnapshot(
            action_id=rec.action_id,
            rank=idx + 1,
            raw_count_label=rec.raw_count_label,
            smoothed_success_rate=rec.smoothed_success_rate,
            weighted_score=rec.weighted_score,
            worked_count=rec.worked_count,
            partial_count=rec.partial_count,
            failed_count=rec.failed_count,
            attempts=rec.attempts,
        )
        for idx, rec in enumerate(analysis.recommendations)
    ]


def _build_diff(before: AnalysisResult, after: AnalysisResult) -> ResolutionDiff:
    snap_before = _snapshot_ranking(before)
    snap_after = _snapshot_ranking(after)
    before_by_id = {s.action_id: s for s in snap_before}
    after_by_id = {s.action_id: s for s in snap_after}

    rank_changes: list[str] = []
    counts_delta: dict[str, dict[str, int]] = {}
    for action_id in sorted(set(before_by_id) | set(after_by_id)):
        b = before_by_id.get(action_id)
        a = after_by_id.get(action_id)
        w_delta = (a.worked_count if a else 0) - (b.worked_count if b else 0)
        p_delta = (a.partial_count if a else 0) - (b.partial_count if b else 0)
        f_delta = (a.failed_count if a else 0) - (b.failed_count if b else 0)
        att_delta = (a.attempts if a else 0) - (b.attempts if b else 0)
        if any((w_delta, p_delta, f_delta, att_delta)):
            counts_delta[action_id] = {
                "worked": w_delta,
                "partial": p_delta,
                "failed": f_delta,
                "attempts": att_delta,
            }
        b_rank = f"#{b.rank}" if b else "unranked"
        a_rank = f"#{a.rank}" if a else "unranked"
        b_lbl = b.raw_count_label if b else "worked 0 of 0"
        a_lbl = a.raw_count_label if a else "worked 0 of 0"
        if b_rank != a_rank or b_lbl != a_lbl:
            rank_changes.append(f"{action_id}: {b_rank} -> {a_rank} ({b_lbl} -> {a_lbl})")

    return ResolutionDiff(
        ranking_before=snap_before,
        ranking_after=snap_after,
        rank_changes=rank_changes,
        counts_delta=counts_delta,
        confidence_before=before.confidence,
        confidence_after=after.confidence,
        questions_before=[q.question for q in before.clarifying_questions],
        questions_after=[q.question for q in after.clarifying_questions],
    )


async def _retain_incident_and_verify(store: MemoryStoreProtocol, incident: Incident) -> None:
    episodic = build_episodic_document(incident)
    procedural = build_procedural_document(incident)
    query = f"{incident.incident_id} {incident.service} {incident.root_cause.family}"
    await store.retain_and_verify(episodic, verification_query=query)
    await store.retain_and_verify(procedural, verification_query=query)


async def _gather_reflect_summaries(
    store: MemoryStoreProtocol,
    service: ServiceName,
    family: FailureFamily,
) -> list[ReflectSummary]:
    questions = (
        f"What usually fixes {family} on {service}?",
        f"Which runbook step is unreliable for {family} on {service}?",
    )
    summaries: list[ReflectSummary] = []
    for question in questions:
        try:
            ref = await store.reflect(
                query=question,
                tags=[f"service:{service}", f"family:{family}"],
                tags_match="all",
            )
            summaries.append(
                ReflectSummary(
                    question=question,
                    text=ref.text,
                    abstained=ref.abstained,
                    degraded=False,
                )
            )
        except MemoryUnavailableError as exc:
            summaries.append(
                ReflectSummary(
                    question=question,
                    text=f"Reflect synthesis unavailable: {exc}",
                    abstained=True,
                    degraded=True,
                )
            )
    return summaries


async def _safe_analyze(
    alert_query: AlertQuery,
    store: MemoryStoreProtocol,
    ledger: SQLiteLedger,
) -> AnalysisResult | None:
    try:
        return await analyze_incident(alert_query, store, ledger)
    except MemoryUnavailableError:
        return None


async def submit_resolution(
    incident_id: str,
    req: ResolutionRequest,
    store: MemoryStoreProtocol,
    ledger: SQLiteLedger,
) -> ResolutionResponse:
    """Handle confirmation, idempotent save, Hindsight retain, diff, and reflect summaries."""
    async with _incident_lock(incident_id):
        existing_res = ledger.get_resolution(incident_id)
        existing_inc = ledger.get_incident(incident_id)
        is_correction = existing_res is not None or existing_inc is not None
        summary = _build_confirmation_summary(incident_id, req, is_correction=is_correction)

        if not req.confirm:
            return ResolutionResponse(
                incident_id=incident_id,
                status="confirmation_required",
                saved=False,
                learn_status="not_saved",
                learn_label="awaiting confirmation",
                confirmation_summary=summary,
                is_correction=is_correction,
            )

        payload_hash = _compute_payload_hash(incident_id, req)
        if existing_res is not None and existing_res.idempotency_key == req.idempotency_key:
            if existing_res.payload_hash == payload_hash:
                replay_label = (
                    "learned" if existing_res.learn_status == "learned" else "not yet learned"
                )
                return ResolutionResponse(
                    incident_id=incident_id,
                    status="idempotent_replay",
                    saved=True,
                    learn_status=existing_res.learn_status,
                    learn_label=replay_label,
                    learn_error=existing_res.last_learn_error,
                    confirmation_summary=summary,
                    is_correction=False,
                )
            raise IdempotencyConflictError(
                f"Idempotency key '{req.idempotency_key}' was already used with a different "
                f"payload for incident '{incident_id}'. Use a new key for corrections."
            )

        comparison_alert = req.comparison_alert or AlertQuery(
            service=req.service,
            title=req.title,
            summary=req.symptom,
            untrusted_logs=req.untrusted_logs,
            untrusted_slack_thread=req.untrusted_slack_thread,
        )

        before_analysis = await _safe_analyze(comparison_alert, store, ledger)

        incident = _build_incident_from_resolution(incident_id, req)
        now_iso = datetime.now(tz=UTC).isoformat()
        save_status = ledger.save_resolution(
            incident=incident,
            idempotency_key=req.idempotency_key,
            payload_hash=payload_hash,
            updated_at=now_iso,
        )

        learn_status: Literal["learned", "pending"]
        learn_label: str
        learn_error: str | None = None
        try:
            await _retain_incident_and_verify(store, incident)
            ledger.mark_resolution_learned(incident_id, updated_at=datetime.now(tz=UTC).isoformat())
            learn_status = "learned"
            learn_label = "learned"
        except MemoryUnavailableError as exc:
            learn_error = str(exc)
            ledger.mark_resolution_pending(
                incident_id,
                error=learn_error,
                updated_at=datetime.now(tz=UTC).isoformat(),
            )
            learn_status = "pending"
            learn_label = "not yet learned"

        after_analysis = await _safe_analyze(comparison_alert, store, ledger)
        diff = (
            _build_diff(before_analysis, after_analysis)
            if before_analysis is not None and after_analysis is not None
            else None
        )
        reflect_summaries = await _gather_reflect_summaries(
            store,
            service=req.service,
            family=req.root_cause_family,
        )

        return ResolutionResponse(
            incident_id=incident_id,
            status=save_status,
            saved=True,
            learn_status=learn_status,
            learn_label=learn_label,
            learn_error=learn_error,
            confirmation_summary=summary,
            is_correction=(save_status == "corrected"),
            what_changed=diff,
            reflect_summaries=reflect_summaries,
        )


async def retry_pending_resolutions(
    store: MemoryStoreProtocol,
    ledger: SQLiteLedger,
) -> dict[str, str]:
    """Retry Hindsight retain+verify for all pending resolutions. Returns {incident_id: status}."""
    results: dict[str, str] = {}
    for item in ledger.list_pending_resolutions():
        incident = Incident.model_validate_json(item.resolution_json)
        try:
            await _retain_incident_and_verify(store, incident)
            ledger.mark_resolution_learned(
                item.incident_id,
                updated_at=datetime.now(tz=UTC).isoformat(),
            )
            results[item.incident_id] = "learned"
        except MemoryUnavailableError as exc:
            ledger.mark_resolution_pending(
                item.incident_id,
                error=str(exc),
                updated_at=datetime.now(tz=UTC).isoformat(),
            )
            results[item.incident_id] = "not yet learned"
    return results
