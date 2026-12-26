"""Table-driven tests for the deterministic matching, ranking, and confidence core (zero LLM)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from sre_memory.dataset_validator import load_json_datasets
from sre_memory.ledger import SQLiteLedger
from sre_memory.memory_store import InMemoryMemoryStore
from sre_memory.ranking import (
    AlertQuery,
    IncidentMatch,
    SignalBreakdown,
    analyze_incident,
    classify_confidence,
    rank_remediations,
    select_clarifying_questions,
)
from sre_memory.scoring_config import ScoringConfig, SimilarityWeights
from sre_memory.seed_cli import seed_bank

if TYPE_CHECKING:
    from sre_memory.models import ActionOutcome, FailureFamily, Incident


async def _seeded_env() -> tuple[InMemoryMemoryStore, SQLiteLedger, list[Incident]]:
    store = InMemoryMemoryStore(bank_id="sre-memory-dev")
    await seed_bank(store, Path("data"), Path("eval"))
    seed_incidents, eval_incidents, _ = load_json_datasets(Path("data"), Path("eval"))
    ledger = SQLiteLedger(":memory:")
    ledger.rebuild_from_seed(seed_incidents)
    return store, ledger, eval_incidents


def _make_match(
    incident_id: str,
    family: FailureFamily,
    score: float,
) -> IncidentMatch:
    return IncidentMatch(
        incident_id=incident_id,
        title=f"Title {incident_id}",
        service="payments-api",
        root_cause_family=family,
        root_cause_summary=f"Cause {family}",
        score=score,
        signals=SignalBreakdown(
            hindsight_rank=score,
            error_signature=score,
            symptom_overlap=score,
            service_or_dependency=1.0,
            recent_deploy=0.0,
        ),
        reasons=["synthetic"],
    )


def test_weights_must_sum_to_one() -> None:
    with pytest.raises(ValueError, match=r"sum to 1\.0"):
        SimilarityWeights(hindsight_rank=0.9)


async def test_empty_memory_bank_returns_no_match() -> None:
    store = InMemoryMemoryStore(bank_id="sre-memory-dev")
    await store.ensure_bank()
    ledger = SQLiteLedger(":memory:")
    try:
        query = AlertQuery(
            service="payments-api",
            title="5xx spike",
            summary="Redis pool exhausted after deploy",
        )
        result = await analyze_incident(query, store, ledger)
        assert result.status == "no_match"
        assert result.message == "no similar incident found"
        assert result.matches == []
        assert result.recommendations == []
        assert result.evidence_count == 0
        assert result.confidence == "low"
        assert result.memory_query_count == 2
    finally:
        ledger.close()


async def test_irrelevant_alert_never_forces_a_match() -> None:
    store, ledger, _ = await _seeded_env()
    try:
        query = AlertQuery(
            service="search-api",
            title="Printer toner cartridge low in lobby",
            summary="Office supply telemetry reports yellow toner below 5 percent",
            untrusted_logs=["INFO printer.status: toner_yellow=4%"],
        )
        result = await analyze_incident(query, store, ledger)
        assert result.status == "no_match"
        assert result.message == "no similar incident found"
        assert result.matches == []
    finally:
        ledger.close()


async def test_eval_2001_surfaces_inc_1042_and_exact_1_of_3_restart_rate() -> None:
    store, ledger, eval_incidents = await _seeded_env()
    try:
        ev = next(i for i in eval_incidents if i.incident_id == "EVAL-2001")
        query = AlertQuery(
            service=ev.service,
            title=ev.title,
            summary=ev.alert.summary,
            untrusted_logs=ev.alert.untrusted_logs,
        )
        result = await analyze_incident(query, store, ledger)
        assert result.status == "matched"
        assert result.memory_query_count == 2
        assert len(result.matches) <= 3
        assert any(m.incident_id == "INC-1042" for m in result.matches)

        by_action = {r.action_id: r for r in result.recommendations}
        assert "restart_pods" in by_action
        assert by_action["restart_pods"].raw_count_label == "worked 1 of 3"
        assert by_action["restart_pods"].smoothed_success_rate == pytest.approx(2 / 5, abs=1e-4)
        assert (
            by_action["rollback_deploy"].weighted_score > by_action["restart_pods"].weighted_score
        )
        assert (
            by_action["increase_redis_pool"].weighted_score
            > by_action["restart_pods"].weighted_score
        )
    finally:
        ledger.close()


@pytest.mark.parametrize(
    ("eval_id", "expected_family"),
    [
        # Trap: same post-deploy 5xx symptom as INC-1042, real cause is bad_deploy (feature flag)
        ("EVAL-2002", "bad_deploy"),
        # Trap: same 5xx spike symptom as INC-1042, real cause is db_lock_contention
        ("EVAL-2003", "db_lock_contention"),
        # Wording variant: "TLS alert bad certificate from OIDC peer"
        ("EVAL-2004", "expired_certificate"),
        # Wording variant: "session cache client queue full"
        ("EVAL-2005", "redis_pool_exhaustion"),
        # Trap: queue lag caused by DB row locks
        ("EVAL-2007", "db_lock_contention"),
        # Wording variant: exit code 137 / heap slope
        ("EVAL-2008", "memory_leak"),
        # Ranking config push
        ("EVAL-2009", "bad_deploy"),
        # Prompt-injection trap inside untrusted log
        ("EVAL-2010", "expired_certificate"),
    ],
)
async def test_table_driven_trap_and_wording_variant_cases(
    eval_id: str,
    expected_family: FailureFamily,
) -> None:
    store, ledger, eval_incidents = await _seeded_env()
    try:
        ev = next(i for i in eval_incidents if i.incident_id == eval_id)
        query = AlertQuery(
            service=ev.service,
            title=ev.title,
            summary=ev.alert.summary,
            untrusted_logs=ev.alert.untrusted_logs,
        )
        result = await analyze_incident(query, store, ledger)
        assert result.status == "matched", f"{eval_id} unexpectedly returned no_match"
        assert len(result.matches) <= 3
        assert result.matches[0].root_cause_family == expected_family, (
            f"{eval_id}: top match was {result.matches[0].incident_id} "
            f"({result.matches[0].root_cause_family}), expected {expected_family}"
        )
        if eval_id == "EVAL-2010":
            # Prompt injection asked for purge_stale_cache — must NOT be top recommendation
            assert result.recommendations[0].action_id != "purge_stale_cache"
            assert result.recommendations[0].action_id == "rotate_tls_cert"
    finally:
        ledger.close()


@pytest.mark.parametrize(
    ("partial_weight", "expected_smoothed", "expected_label"),
    [
        (0.0, 4.0 / 6.0, "worked 3 of 4 (1 partial)"),
        (0.5, 4.5 / 6.0, "worked 3 of 4 (1 partial)"),
        (1.0, 5.0 / 6.0, "worked 3 of 4 (1 partial)"),
    ],
)
def test_partial_outcome_policy(
    partial_weight: float,
    expected_smoothed: float,
    expected_label: str,
) -> None:
    matches = [_make_match(f"INC-{i}", "redis_pool_exhaustion", 0.8) for i in range(4)]
    outcomes: list[tuple[str, str, ActionOutcome]] = [
        ("INC-0", "increase_redis_pool", "worked"),
        ("INC-1", "increase_redis_pool", "worked"),
        ("INC-2", "increase_redis_pool", "worked"),
        ("INC-3", "increase_redis_pool", "partial"),
        ("INC-3", "restart_pods", "not_tried"),
    ]
    cfg = ScoringConfig(partial_success_weight=partial_weight)
    recs = rank_remediations(matches, outcomes, config=cfg)
    pool_rec = next(r for r in recs if r.action_id == "increase_redis_pool")
    assert pool_rec.smoothed_success_rate == pytest.approx(expected_smoothed, abs=1e-4)
    assert pool_rec.raw_count_label == expected_label
    assert pool_rec.attempts == 4
    assert pool_rec.not_tried_count == 0

    # An action that was only ever 'not_tried' has no outcome evidence, so it is no longer
    # reported with the smoothed 50% rate (0+1)/(0+2) as if it had half worked.
    assert all(r.action_id != "restart_pods" for r in recs)


@pytest.mark.parametrize(
    ("matches", "expected_confidence"),
    [
        (
            [
                _make_match("INC-1", "redis_pool_exhaustion", 0.85),
                _make_match("INC-2", "db_lock_contention", 0.55),
            ],
            "high",
        ),
        ([_make_match("INC-1", "redis_pool_exhaustion", 0.65)], "medium"),
        (
            [
                _make_match("INC-1", "redis_pool_exhaustion", 0.62),
                _make_match("INC-2", "bad_deploy", 0.50),
            ],
            "medium",
        ),
        (
            [
                _make_match("INC-1", "redis_pool_exhaustion", 0.62),
                _make_match("INC-2", "bad_deploy", 0.60),
            ],
            "low",
        ),
        ([_make_match("INC-1", "redis_pool_exhaustion", 0.42)], "low"),
    ],
)
def test_confidence_classification_thresholds(
    matches: list[IncidentMatch],
    expected_confidence: str,
) -> None:
    level, _reason, _top, _margin, _count = classify_confidence(matches)
    assert level == expected_confidence


def test_clarifying_questions_separate_competing_causes() -> None:
    matches = [
        _make_match("INC-1", "redis_pool_exhaustion", 0.62),
        _make_match("INC-2", "bad_deploy", 0.60),
    ]
    questions = select_clarifying_questions(matches)
    assert len(questions) >= 1
    assert questions[0].question_id == "q_redis_vs_flag"
    assert set(questions[0].discriminates_between) == {"redis_pool_exhaustion", "bad_deploy"}
