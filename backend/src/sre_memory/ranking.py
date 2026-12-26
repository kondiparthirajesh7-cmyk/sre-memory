"""Deterministic incident matching, remediation ranking, and clarifying-question core.

Contains ZERO LLM calls:
1. Dual-pass Hindsight recall (service-filtered + cross-service), merged and deduped.
2. Weighted similarity scoring from Hindsight rank, error signature match, symptom overlap,
   service/dependency match, and recent-deploy flag (weights in `scoring_config.py`).
3. Top-3 matches with per-signal breakdowns and plain English reasons.
4. Remediation ranking via smoothed success rate `(successes + 1) / (attempts + 2)`,
   weighted by similarity, with explicit raw counts (e.g., 'worked 1 of 3').
5. Confidence classification (high | medium | low) from top score, margin between competing
   root causes, and evidence count.
6. Discriminating clarifying questions when confidence is low.
7. Honest 'no similar incident found' when nothing meets relevance floor.
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from sre_memory.models import ACTION_CATALOGUE, FailureFamily, Incident, ServiceName
from sre_memory.scoring_config import (
    DEFAULT_SCORING_CONFIG,
    DEPENDENCY_GROUPS,
    DEPLOY_MARKERS,
    ERROR_SIGNATURE_TERMS,
    SERVICE_DEPENDENCIES,
    STOPWORDS,
    ScoringConfig,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sre_memory.ledger import SQLiteLedger
    from sre_memory.memory_models import RecalledIncidentGroup
    from sre_memory.memory_store import MemoryStoreProtocol
    from sre_memory.models import ActionOutcome

ConfidenceLevel = Literal["high", "medium", "low"]
AnalysisStatus = Literal["matched", "no_match"]

_VERSION_RE = re.compile(r"\bv\d+\.\d+(?:\.\d+)?\b", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[a-z0-9_:-]+")


class AlertQuery(BaseModel):
    """Normalized incoming alert used by the deterministic core (bounded against DoS)."""

    model_config = ConfigDict(extra="forbid")

    service: ServiceName
    title: str = Field(min_length=1, max_length=300)
    summary: str = Field(min_length=1, max_length=4000)
    untrusted_logs: list[str] = Field(default_factory=list, max_length=200)
    untrusted_slack_thread: list[str] = Field(default_factory=list, max_length=100)
    recent_deploy: bool | None = None

    @field_validator("untrusted_logs", "untrusted_slack_thread")
    @classmethod
    def validate_entry_lengths(cls, values: list[str]) -> list[str]:
        for item in values:
            if len(item) > 4000:
                raise ValueError("Each log or Slack entry must be <= 4000 characters.")
        return values


class SignalBreakdown(BaseModel):
    """Per-signal deterministic scores in [0.0, 1.0]."""

    hindsight_rank: float
    error_signature: float
    symptom_overlap: float
    service_or_dependency: float
    recent_deploy: float


class IncidentMatch(BaseModel):
    """One ranked historical incident match with transparent breakdown and reasons."""

    incident_id: str
    title: str
    service: ServiceName
    root_cause_family: FailureFamily
    root_cause_summary: str
    score: float
    signals: SignalBreakdown
    reasons: list[str]


class ActionRecommendation(BaseModel):
    """Deterministically ranked remediation action grounded in exact outcome counts."""

    action_id: str
    description: str
    smoothed_success_rate: float
    weighted_score: float
    worked_count: int
    partial_count: int
    failed_count: int
    not_tried_count: int
    attempts: int
    raw_count_label: str
    supporting_incident_ids: list[str]


class ClarifyingQuestion(BaseModel):
    """Question whose answer separates competing candidate root causes."""

    question_id: str
    question: str
    discriminates_between: list[str]


class AnalysisResult(BaseModel):
    """Output of the deterministic incident-analysis pipeline (zero LLM calls)."""

    status: AnalysisStatus
    message: str
    confidence: ConfidenceLevel
    confidence_reason: str
    top_score: float
    root_cause_margin: float
    evidence_count: int
    memory_query_count: int
    matches: list[IncidentMatch]
    recommendations: list[ActionRecommendation]
    clarifying_questions: list[ClarifyingQuestion]


# Question bank keyed by the pair of root-cause families each question distinguishes.
_QUESTION_BANK: tuple[tuple[str, frozenset[FailureFamily], str], ...] = (
    (
        "q_redis_vs_flag",
        frozenset({"redis_pool_exhaustion", "bad_deploy"}),
        "Are Redis pool metrics saturated (waiting/exhausted), "
        "or is Redis idle with app/flag errors?",
    ),
    (
        "q_redis_vs_db",
        frozenset({"redis_pool_exhaustion", "db_lock_contention"}),
        "Do logs show Redis connection timeouts or Postgres lock waits / blocking PIDs?",
    ),
    (
        "q_bad_deploy_vs_db",
        frozenset({"bad_deploy", "db_lock_contention"}),
        "Is a schema migration or batch job running concurrently with this alert?",
    ),
    (
        "q_queue_vs_db",
        frozenset({"queue_backlog", "db_lock_contention"}),
        "Are workers idle waiting on DB row locks, or processing cleanly behind high queue volume?",
    ),
    (
        "q_queue_vs_bad_deploy",
        frozenset({"queue_backlog", "bad_deploy"}),
        "Is consumer lag concentrated on one stuck partition/offset, "
        "or did it start right after a deploy/config change?",
    ),
    (
        "q_tls_vs_redis",
        frozenset({"expired_certificate", "redis_pool_exhaustion"}),
        "Are requests failing with TLS/x509 certificate verification errors before hitting cache?",
    ),
    (
        "q_tls_vs_bad_deploy",
        frozenset({"expired_certificate", "bad_deploy"}),
        "Did any client/mTLS certificate expire recently, "
        "or did the errors begin right after a deploy?",
    ),
    (
        "q_mem_vs_bad_deploy",
        frozenset({"memory_leak", "bad_deploy"}),
        "Is pod RSS/heap climbing steadily toward OOMKilled (exit code 137) over time?",
    ),
    (
        "q_mem_vs_redis",
        frozenset({"memory_leak", "redis_pool_exhaustion"}),
        "Are pods restarting with exit code 137, or staying up while timing out on Redis?",
    ),
)

_FALLBACK_QUESTIONS: tuple[ClarifyingQuestion, ...] = (
    ClarifyingQuestion(
        question_id="q_recent_change",
        question=(
            "Did this symptom start immediately after a deploy, flag toggle, or config change?"
        ),
        discriminates_between=["bad_deploy", "redis_pool_exhaustion"],
    ),
    ClarifyingQuestion(
        question_id="q_error_class",
        question=(
            "What primary error class appears in service logs (timeouts, DB locks, TLS, or OOM)?"
        ),
        discriminates_between=[
            "redis_pool_exhaustion",
            "db_lock_contention",
            "expired_certificate",
            "memory_leak",
        ],
    ),
)


def _tokenize(text: str) -> set[str]:
    return {tok for tok in _TOKEN_RE.findall(text.lower()) if tok not in STOPWORDS and len(tok) > 1}


def _compile_signature_pattern(term: str) -> re.Pattern[str]:
    """Compile one canonical signature term into a matcher.

    Numeric HTTP codes must match as whole tokens. A raw substring match made "500" hit
    inside "1500 ms", "2500" and "5000ms", so two unrelated incidents that merely shared
    a p99 latency figure looked like an error-signature match.
    """
    escaped = re.escape(term)
    if term.isdigit():
        return re.compile(rf"(?<![\d.]){escaped}(?!\d)(?!\.\d)")
    return re.compile(escaped)


_SIGNATURE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (term, _compile_signature_pattern(term)) for term in ERROR_SIGNATURE_TERMS
)


def _extract_error_signatures(text: str) -> set[str]:
    lowered = text.lower()
    return {term for term, pattern in _SIGNATURE_PATTERNS if pattern.search(lowered)}


def _has_recent_deploy_signal(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in DEPLOY_MARKERS) or bool(_VERSION_RE.search(text))


def _service_dependency_score(
    query_service: str,
    candidate_service: str,
    config: ScoringConfig,
) -> tuple[float, str]:
    if query_service == candidate_service:
        return config.same_service_score, f"same service ({query_service})"
    q_deps = {DEPENDENCY_GROUPS.get(d, d) for d in SERVICE_DEPENDENCIES.get(query_service, ())}
    c_deps = {DEPENDENCY_GROUPS.get(d, d) for d in SERVICE_DEPENDENCIES.get(candidate_service, ())}
    shared = sorted(q_deps & c_deps)
    if not shared:
        return 0.0, "different service with no shared dependency"
    # Graded by how much of the dependency surface is shared. Every service uses Postgres,
    # so one shared infra class must not score the same as a real overlap: a flat value for
    # every cross-service pair made this 0.20-weighted signal a constant.
    overlap = len(shared) / len(q_deps | c_deps)
    return (
        round(config.shared_dependency_score * overlap, 4),
        f"shared dependency class ({', '.join(shared)})",
    )


def _jaccard(left: set[str], right: set[str]) -> float:
    if not left or not right:
        return 0.0
    union = left | right
    return len(left & right) / len(union)


def _format_raw_count_label(worked: int, partial: int, attempts: int) -> str:
    if partial > 0:
        return f"worked {worked} of {attempts} ({partial} partial)"
    return f"worked {worked} of {attempts}"


async def recall_dual_pass(
    store: MemoryStoreProtocol,
    query: AlertQuery,
) -> tuple[dict[str, float], int]:
    """Run service-filtered recall then cross-service recall, merging and deduping by incident.

    Returns `(best_rank_score_by_incident_id, query_count)`.
    """
    recall_text = " ".join([query.service, query.title, query.summary, *query.untrusted_logs[:4]])

    service_groups: list[RecalledIncidentGroup] = await store.recall_incidents(
        query=recall_text,
        tags=[f"service:{query.service}"],
        tags_match="all",
    )
    all_groups: list[RecalledIncidentGroup] = await store.recall_incidents(
        query=recall_text,
        tags=None,
        tags_match="any",
    )

    best_rank_score: dict[str, float] = {}
    for groups in (service_groups, all_groups):
        for rank_idx, group in enumerate(groups):
            rank_score = 1.0 / (rank_idx + 1)
            prev = best_rank_score.get(group.incident_id)
            if prev is None or rank_score > prev:
                best_rank_score[group.incident_id] = rank_score

    return best_rank_score, 2


def score_candidate(
    query: AlertQuery,
    candidate: Incident,
    hindsight_rank_score: float,
    config: ScoringConfig = DEFAULT_SCORING_CONFIG,
) -> IncidentMatch:
    """Compute deterministic per-signal similarity score and plain reasons for one incident."""
    query_symptom_text = f"{query.title} {query.summary}"
    query_log_text = " ".join([query_symptom_text, *query.untrusted_logs])
    cand_symptom_text = f"{candidate.title} {candidate.alert.summary}"
    cand_log_text = " ".join([cand_symptom_text, *candidate.alert.untrusted_logs])

    q_sigs = _extract_error_signatures(query_log_text)
    c_sigs = _extract_error_signatures(cand_log_text)
    sig_score = _jaccard(q_sigs, c_sigs)

    sym_score = _jaccard(_tokenize(query_symptom_text), _tokenize(cand_symptom_text))

    svc_score, svc_reason = _service_dependency_score(query.service, candidate.service, config)

    query_deploy = (
        query.recent_deploy
        if query.recent_deploy is not None
        else _has_recent_deploy_signal(query_log_text)
    )
    cand_deploy = _has_recent_deploy_signal(cand_log_text)
    deploy_score = 1.0 if (query_deploy and cand_deploy) else 0.0

    w = config.weights
    total = (
        w.hindsight_rank * hindsight_rank_score
        + w.error_signature * sig_score
        + w.symptom_overlap * sym_score
        + w.service_or_dependency * svc_score
        + w.recent_deploy * deploy_score
    )

    reasons: list[str] = [
        f"service match: {svc_reason}",
        f"hindsight recall rank signal: {hindsight_rank_score:.2f}",
    ]
    matched_sigs = sorted(q_sigs & c_sigs)
    if matched_sigs:
        reasons.append(f"matching error signatures: {', '.join(matched_sigs[:4])}")
    else:
        reasons.append("no shared error signatures")
    reasons.append(f"symptom overlap: {sym_score:.2f}")
    if deploy_score > 0:
        reasons.append("both incidents followed a recent deploy/config change")

    return IncidentMatch(
        incident_id=candidate.incident_id,
        title=candidate.title,
        service=candidate.service,
        root_cause_family=candidate.root_cause.family,
        root_cause_summary=candidate.root_cause.summary,
        score=round(total, 4),
        signals=SignalBreakdown(
            hindsight_rank=round(hindsight_rank_score, 4),
            error_signature=round(sig_score, 4),
            symptom_overlap=round(sym_score, 4),
            service_or_dependency=round(svc_score, 4),
            recent_deploy=round(deploy_score, 4),
        ),
        reasons=reasons,
    )


def rank_remediations(
    matches: list[IncidentMatch],
    outcome_rows: Sequence[tuple[str, str, ActionOutcome]],
    config: ScoringConfig = DEFAULT_SCORING_CONFIG,
) -> list[ActionRecommendation]:
    """Rank remediation actions using smoothed success rate weighted by similarity."""
    score_by_inc = {m.incident_id: m.score for m in matches}
    worked: dict[str, int] = defaultdict(int)
    partial: dict[str, int] = defaultdict(int)
    failed: dict[str, int] = defaultdict(int)
    not_tried: dict[str, int] = defaultdict(int)
    weighted_successes: dict[str, float] = defaultdict(float)
    weighted_attempts: dict[str, float] = defaultdict(float)
    supporting: dict[str, set[str]] = defaultdict(set)

    for inc_id, action_id, outcome in outcome_rows:
        if inc_id not in score_by_inc:
            continue
        w = score_by_inc[inc_id]
        if outcome == "worked":
            worked[action_id] += 1
            weighted_successes[action_id] += w
            weighted_attempts[action_id] += w
            supporting[action_id].add(inc_id)
        elif outcome == "partial":
            partial[action_id] += 1
            weighted_successes[action_id] += w * config.partial_success_weight
            weighted_attempts[action_id] += w
            supporting[action_id].add(inc_id)
        elif outcome == "failed":
            failed[action_id] += 1
            weighted_attempts[action_id] += w
            supporting[action_id].add(inc_id)
        elif outcome == "not_tried":
            not_tried[action_id] += 1
            supporting[action_id].add(inc_id)

    recommendations: list[ActionRecommendation] = []
    all_action_ids = set(worked) | set(partial) | set(failed) | set(not_tried)
    for action_id in all_action_ids:
        w_cnt = worked[action_id]
        p_cnt = partial[action_id]
        f_cnt = failed[action_id]
        nt_cnt = not_tried[action_id]
        attempts = w_cnt + p_cnt + f_cnt
        # An action that was only ever 'not_tried' has no outcome evidence. It used to be
        # reported with the smoothed 50% rate (0+1)/(0+2), which reads as "half worked".
        if attempts == 0:
            continue
        successes = w_cnt + config.partial_success_weight * p_cnt

        smoothed = (successes + 1.0) / (attempts + 2.0)
        weighted_score = (weighted_successes[action_id] + 1.0) / (
            weighted_attempts[action_id] + 2.0
        )

        recommendations.append(
            ActionRecommendation(
                action_id=action_id,
                description=ACTION_CATALOGUE.get(action_id, action_id),
                smoothed_success_rate=round(smoothed, 4),
                weighted_score=round(weighted_score, 4),
                worked_count=w_cnt,
                partial_count=p_cnt,
                failed_count=f_cnt,
                not_tried_count=nt_cnt,
                attempts=attempts,
                raw_count_label=_format_raw_count_label(w_cnt, p_cnt, attempts),
                supporting_incident_ids=sorted(supporting[action_id]),
            )
        )

    recommendations.sort(
        key=lambda r: (r.weighted_score, r.smoothed_success_rate, -r.failed_count, r.action_id),
        reverse=True,
    )
    return recommendations


def classify_confidence(
    matches: list[IncidentMatch],
    config: ScoringConfig = DEFAULT_SCORING_CONFIG,
) -> tuple[ConfidenceLevel, str, float, float, int]:
    """Classify confidence from top score, root-cause margin, and evidence count."""
    if not matches:
        return "low", "No relevant historical incidents met the similarity floor.", 0.0, 0.0, 0

    top_score = matches[0].score
    evidence_count = len(matches)

    best_by_family: dict[str, float] = {}
    for m in matches:
        prev = best_by_family.get(m.root_cause_family)
        if prev is None or m.score > prev:
            best_by_family[m.root_cause_family] = m.score

    sorted_scores = sorted(best_by_family.values(), reverse=True)
    margin = round(sorted_scores[0] - sorted_scores[1], 4) if len(sorted_scores) >= 2 else top_score

    t = config.confidence
    if (
        top_score >= t.high_top_score
        and margin >= t.high_margin
        and evidence_count >= t.high_min_evidence
    ):
        return (
            "high",
            f"Top score {top_score:.2f} >= {t.high_top_score:.2f}, "
            f"margin {margin:.2f} >= {t.high_margin:.2f}, "
            f"evidence {evidence_count} >= {t.high_min_evidence}.",
            top_score,
            margin,
            evidence_count,
        )

    if (
        top_score >= t.medium_top_score
        and margin >= t.medium_margin
        and evidence_count >= t.medium_min_evidence
    ) or (top_score >= t.medium_single_score and evidence_count == 1):
        return (
            "medium",
            f"Moderate evidence (top score {top_score:.2f}, margin {margin:.2f}, "
            f"evidence {evidence_count}).",
            top_score,
            margin,
            evidence_count,
        )

    return (
        "low",
        f"Low confidence (top score {top_score:.2f}, competing-cause margin {margin:.2f}, "
        f"evidence {evidence_count}).",
        top_score,
        margin,
        evidence_count,
    )


def select_clarifying_questions(matches: list[IncidentMatch]) -> list[ClarifyingQuestion]:
    """Pick deterministic questions that best separate the competing candidate causes."""
    families = {m.root_cause_family for m in matches}
    if len(families) < 2:
        return list(_FALLBACK_QUESTIONS)

    scored: list[tuple[int, ClarifyingQuestion]] = []
    for q_id, pair, text in _QUESTION_BANK:
        overlap = sorted(families & pair)
        if len(overlap) == 2:
            scored.append(
                (
                    2,
                    ClarifyingQuestion(
                        question_id=q_id,
                        question=text,
                        discriminates_between=overlap,
                    ),
                )
            )

    if scored:
        return [q for _, q in scored[:3]]
    return list(_FALLBACK_QUESTIONS)


async def analyze_incident(
    query: AlertQuery,
    store: MemoryStoreProtocol,
    ledger: SQLiteLedger,
    config: ScoringConfig = DEFAULT_SCORING_CONFIG,
) -> AnalysisResult:
    """Run the full deterministic pipeline with zero LLM calls."""
    rank_scores, query_count = await recall_dual_pass(store, query)
    raw_incidents = ledger.get_incidents_by_ids(list(rank_scores))

    scored_matches: list[IncidentMatch] = []
    for inc_id, inc in raw_incidents.items():
        match = score_candidate(query, inc, rank_scores[inc_id], config=config)
        has_content_overlap = (
            match.signals.error_signature >= config.min_content_overlap
            or match.signals.symptom_overlap >= config.min_content_overlap
        )
        if has_content_overlap and match.score >= config.min_relevance_score:
            scored_matches.append(match)

    scored_matches.sort(key=lambda m: (m.score, m.incident_id), reverse=True)

    if not scored_matches:
        return AnalysisResult(
            status="no_match",
            message="no similar incident found",
            confidence="low",
            confidence_reason="No recalled incident met the minimum relevance threshold.",
            top_score=0.0,
            root_cause_margin=0.0,
            evidence_count=0,
            memory_query_count=query_count,
            matches=[],
            recommendations=[],
            clarifying_questions=[],
        )

    top_matches = scored_matches[: config.top_k]
    outcome_rows = ledger.get_outcomes_for_incidents([m.incident_id for m in scored_matches])
    recommendations = rank_remediations(scored_matches, outcome_rows, config=config)
    confidence, reason, top_score, margin, evidence_count = classify_confidence(
        top_matches, config=config
    )
    questions = select_clarifying_questions(top_matches) if confidence == "low" else []

    return AnalysisResult(
        status="matched",
        message=f"Found {len(top_matches)} relevant historical incident(s).",
        confidence=confidence,
        confidence_reason=reason,
        top_score=top_score,
        root_cause_margin=margin,
        evidence_count=evidence_count,
        memory_query_count=query_count,
        matches=top_matches,
        recommendations=recommendations,
        clarifying_questions=questions,
    )
