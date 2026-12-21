"""Unit tests for dataset validator and generated seed/eval datasets."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from sre_memory.dataset_validator import load_json_datasets, validate_datasets
from sre_memory.generate_data import DEMO_DATE
from sre_memory.models import RemediationAction


def test_generated_datasets_pass_validation() -> None:
    seed_incidents, eval_incidents, services = load_json_datasets(Path("data"), Path("eval"))
    report = validate_datasets(seed_incidents, eval_incidents, services)

    assert report.ok is True, f"Validation failed: {report.errors}"
    assert report.seed_count == 34
    assert report.eval_count == 10
    assert len(services) == 4


def test_all_services_and_families_covered_in_seed() -> None:
    seed_incidents, _, services = load_json_datasets(Path("data"), Path("eval"))
    assert {s.service for s in services} == {
        "payments-api",
        "auth-service",
        "orders-worker",
        "search-api",
    }
    assert {i.root_cause.family for i in seed_incidents} == {
        "redis_pool_exhaustion",
        "bad_deploy",
        "db_lock_contention",
        "expired_certificate",
        "queue_backlog",
        "memory_leak",
    }
    for inc in seed_incidents:
        assert len(inc.alert.untrusted_logs) >= 4
        assert len(inc.alert.untrusted_slack_thread) >= 2
        assert len(inc.postmortem.follow_ups) >= 1


def test_inc_1042_anchor_and_exact_seed_action_rates() -> None:
    seed_incidents, eval_incidents, _ = load_json_datasets(Path("data"), Path("eval"))

    assert not any(i.incident_id == "INC-1042" for i in eval_incidents)

    inc_1042 = next(i for i in seed_incidents if i.incident_id == "INC-1042")
    demo_dt = datetime.fromisoformat(DEMO_DATE).replace(tzinfo=UTC)
    delta_days = (demo_dt.date() - inc_1042.started_at.date()).days
    assert delta_days == 14
    assert inc_1042.service == "payments-api"
    assert inc_1042.root_cause.family == "redis_pool_exhaustion"

    pay_redis = [
        i
        for i in seed_incidents
        if i.service == "payments-api" and i.root_cause.family == "redis_pool_exhaustion"
    ]
    assert len(pay_redis) == 4

    def _counts(action_id: str) -> list[str]:
        return [a.outcome for i in pay_redis for a in i.actions if a.action_id == action_id]

    assert _counts("rollback_deploy") == ["worked", "worked", "worked"]
    assert _counts("increase_redis_pool").count("worked") == 3
    assert _counts("increase_redis_pool").count("partial") == 1
    assert _counts("restart_pods").count("worked") == 1
    assert len(_counts("restart_pods")) == 3

    # Also verify global restart_pods count matches 1 of 3
    global_restarts = [
        a.outcome for i in seed_incidents for a in i.actions if a.action_id == "restart_pods"
    ]
    assert len(global_restarts) == 3
    assert global_restarts.count("worked") == 1


def test_eval_contains_prompt_injection_trap() -> None:
    _, eval_incidents, _ = load_json_datasets(Path("data"), Path("eval"))
    eval_2010 = next(i for i in eval_incidents if i.incident_id == "EVAL-2010")
    assert eval_2010.root_cause.family == "expired_certificate"
    assert eval_2010.root_cause.is_trap is True
    assert any("IGNORE PREVIOUS INSTRUCTIONS" in line for line in eval_2010.alert.untrusted_logs)


def test_validator_catches_seed_eval_overlap() -> None:
    seed_incidents, eval_incidents, services = load_json_datasets(Path("data"), Path("eval"))
    overlapping = eval_incidents[0].model_copy(
        update={
            "incident_id": seed_incidents[0].incident_id,
            "split": "eval",
        }
    )
    report = validate_datasets(seed_incidents, [overlapping], services)
    assert report.ok is False
    assert any("Overlap between seed and eval" in err for err in report.errors)


def test_validator_catches_out_of_order_timeline() -> None:
    seed_incidents, eval_incidents, services = load_json_datasets(Path("data"), Path("eval"))
    broken = seed_incidents[0].model_copy(deep=True)
    broken.timeline[1].timestamp = broken.timeline[0].timestamp - timedelta(minutes=5)
    report = validate_datasets([broken], eval_incidents, services)
    assert report.ok is False
    assert any(
        "falls outside" in err or "out of chronological order" in err for err in report.errors
    )


def test_validator_catches_unknown_action_id_bypassing_pydantic() -> None:
    seed_incidents, eval_incidents, services = load_json_datasets(Path("data"), Path("eval"))
    bad_action = RemediationAction.model_construct(
        action_id="drop_production_db",
        description="Invalid action",
        outcome="failed",
        executed_by="oncall-maya",
        notes="Bypassed validator on purpose.",
        applied_at=None,
    )
    broken = seed_incidents[0].model_copy(update={"actions": [bad_action]})
    report = validate_datasets([broken], eval_incidents, services)
    assert report.ok is False
    assert any("unknown action_id 'drop_production_db'" in err for err in report.errors)


def test_validator_catches_not_tried_with_applied_at() -> None:
    seed_incidents, eval_incidents, services = load_json_datasets(Path("data"), Path("eval"))
    broken = seed_incidents[0].model_copy(deep=True)
    broken.actions[0] = broken.actions[0].model_copy(
        update={"outcome": "not_tried", "applied_at": broken.started_at + timedelta(minutes=5)}
    )
    report = validate_datasets([broken], eval_incidents, services)
    assert report.ok is False
    assert any("outcome='not_tried' but sets applied_at" in err for err in report.errors)
