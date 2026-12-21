"""Unit tests for the evaluation harness, metrics, learning curve, and report generation."""

from __future__ import annotations

from pathlib import Path

from sre_memory.dataset_validator import load_json_datasets
from sre_memory.eval_runner import (
    _eval_keyword_baseline,
    _percentile,
    run_evaluation,
    run_learning_curve,
)


def test_percentile_helper() -> None:
    assert _percentile([], 0.5) == 0.0
    assert _percentile([10.0, 20.0, 30.0, 40.0, 50.0], 0.5) == 30.0
    assert _percentile([10.0, 20.0, 30.0, 40.0, 50.0], 0.95) == 50.0


def test_keyword_baseline_scores_cleanly() -> None:
    seed_incidents, eval_incidents, _ = load_json_datasets(Path("data"), Path("eval"))
    summary = _eval_keyword_baseline(eval_incidents, seed_incidents)
    assert summary.count == 10
    assert summary.invented_citations_total == 0
    assert summary.total_tokens == 0


async def test_learning_curve_predicts_before_storing() -> None:
    seed_incidents, eval_incidents, services = load_json_datasets(Path("data"), Path("eval"))
    points = await run_learning_curve(seed_incidents, eval_incidents, services)

    assert points[0].incidents_learned == 1
    # First incident is predicted on an empty bank -> MUST be 0 correct!
    assert points[0].correct_rc_so_far == 0
    assert points[0].correct_rem_so_far == 0
    assert points[-1].incidents_learned == 44
    # Accuracy strictly improves after learning history
    assert points[-1].cumulative_root_cause_top1 > points[0].cumulative_root_cause_top1


async def test_run_evaluation_uses_eval_bank_and_writes_report(tmp_path: Path) -> None:
    eval_dir = tmp_path / "eval"
    eval_dir.mkdir()
    eval_src = Path("eval/incidents.json").read_text(encoding="utf-8")
    (eval_dir / "incidents.json").write_text(eval_src, encoding="utf-8")

    data = await run_evaluation(data_dir=Path("data"), eval_dir=eval_dir, live=False)
    assert data.eval_bank_id.endswith("-eval")
    assert data.mode == "offline_fakes"
    assert len(data.systems) == 3
    assert (eval_dir / "results.json").exists()

    report_md = (eval_dir / "REPORT.md").read_text(encoding="utf-8")
    assert "xychart-beta" in report_md
    assert "Do **not** claim real MTTR reduction" in report_md
    assert "## Error Analysis" in report_md
    assert "## Ground Truth & Grading Rules" in report_md
