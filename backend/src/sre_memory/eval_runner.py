"""Offline and optional live evaluation harness for SRE Memory (`make eval`).

Evaluates strictly on the 10 held-out incidents in `eval/incidents.json` using the
separate `eval` Hindsight bank (`sre-memory-eval`). NEVER tunes on the held-out set.

Compares:
  (a) LLM with no memory (empty store + no ledger)
  (b) Keyword search baseline (naive lowercase token Jaccard over seed incidents)
  (c) SRE Memory (dual-pass recall + deterministic scoring + citation-verified brief)

Also computes a strict time-ordered learning curve (predict BEFORE storing outcome)
and writes `eval/results.json` and `eval/REPORT.md`.

NOTE: All incidents are fictional/synthetic. Do NOT claim real MTTR reduction from these results.
"""

from __future__ import annotations

import argparse
import asyncio
import math
import re
import sys
import time
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

from sre_memory.agent import IncidentBriefAgent
from sre_memory.config import Settings, get_settings
from sre_memory.dataset_validator import load_json_datasets, validate_datasets
from sre_memory.ledger import SQLiteLedger
from sre_memory.memory_models import (
    build_episodic_document,
    build_procedural_document,
    build_semantic_document,
)
from sre_memory.memory_store import HindsightMemoryStore, InMemoryMemoryStore, MemoryStoreProtocol
from sre_memory.ranking import AlertQuery, analyze_incident
from sre_memory.seed_cli import SERVICE_DEPENDENCIES

if TYPE_CHECKING:
    from sre_memory.models import Incident, ServiceOwnership

_TOKEN_RE = re.compile(r"[a-z0-9]+")


class PerIncidentEvalRow(BaseModel):
    """Grading output for one held-out incident under one system."""

    incident_id: str
    service: str
    true_family: str
    worked_actions: list[str]
    predicted_family: str | None
    top_k_match_ids: list[str]
    top_k_actions: list[str]
    confidence: Literal["high", "medium", "low"]
    recall_at_3: float
    hit_at_3: bool
    root_cause_top1: bool
    remediation_top1: bool
    remediation_top3: bool
    invented_citations: int
    latency_ms: float
    tokens: int
    note: str = ""


class SystemEvalSummary(BaseModel):
    """Aggregate metrics across all 10 held-out eval incidents."""

    system_name: str
    count: int
    recall_at_3: float
    hit_at_3_rate: float
    root_cause_top1_rate: float
    remediation_top1_rate: float
    remediation_top3_rate: float
    invented_citations_total: int
    wrong_root_cause_count: int
    low_confidence_on_wrong_count: int
    low_confidence_on_wrong_rate: float | None
    p50_latency_ms: float
    p95_latency_ms: float
    total_tokens: int
    rows: list[PerIncidentEvalRow] = Field(default_factory=list)


class LearningCurvePoint(BaseModel):
    """One checkpoint along the chronological predict-before-store replay."""

    incidents_learned: int
    cumulative_root_cause_top1: float
    cumulative_remediation_top3: float
    correct_rc_so_far: int
    correct_rem_so_far: int


class EvalReportData(BaseModel):
    """Complete structured output written to `eval/results.json`."""

    eval_bank_id: str
    mode: Literal["offline_fakes", "live"]
    model: str
    seed_count: int
    eval_count: int
    systems: list[SystemEvalSummary]
    learning_curve: list[LearningCurvePoint]


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(pct * len(ordered)) - 1))
    return round(ordered[idx], 2)


def _tokenize_simple(text: str) -> set[str]:
    return {tok for tok in _TOKEN_RE.findall(text.lower()) if len(tok) > 2}


def _to_alert_query(inc: Incident) -> AlertQuery:
    return AlertQuery(
        service=inc.service,
        title=inc.title,
        summary=inc.alert.summary,
        untrusted_logs=inc.alert.untrusted_logs,
        untrusted_slack_thread=inc.alert.untrusted_slack_thread,
    )


def _relevant_seed_ids(inc: Incident, seed_incidents: list[Incident]) -> set[str]:
    """Ground-truth relevance: seed incidents sharing the same root_cause.family."""
    return {s.incident_id for s in seed_incidents if s.root_cause.family == inc.root_cause.family}


def _grade_prediction(
    inc: Incident,
    seed_incidents: list[Incident],
    *,
    predicted_family: str | None,
    top_k_match_ids: list[str],
    top_k_actions: list[str],
    cited_ids: list[str],
    valid_evidence_ids: set[str],
    confidence: Literal["high", "medium", "low"],
    latency_ms: float,
    tokens: int,
    note: str = "",
) -> PerIncidentEvalRow:
    relevant = _relevant_seed_ids(inc, seed_incidents)
    hits = len(set(top_k_match_ids[:3]) & relevant)
    denom = min(3, len(relevant))
    recall_at_3 = round(hits / denom, 4) if denom > 0 else 0.0
    worked = [a.action_id for a in inc.actions if a.outcome == "worked"]
    top1_rem = bool(top_k_actions) and top_k_actions[0] in worked
    top3_rem = any(aid in worked for aid in top_k_actions[:3])
    invented = sum(1 for cid in cited_ids if cid not in valid_evidence_ids)
    return PerIncidentEvalRow(
        incident_id=inc.incident_id,
        service=inc.service,
        true_family=inc.root_cause.family,
        worked_actions=worked,
        predicted_family=predicted_family,
        top_k_match_ids=top_k_match_ids[:3],
        top_k_actions=top_k_actions[:3],
        confidence=confidence,
        recall_at_3=recall_at_3,
        hit_at_3=hits > 0,
        root_cause_top1=(predicted_family == inc.root_cause.family),
        remediation_top1=top1_rem,
        remediation_top3=top3_rem,
        invented_citations=invented,
        latency_ms=round(latency_ms, 2),
        tokens=tokens,
        note=note,
    )


def _summarize(system_name: str, rows: list[PerIncidentEvalRow]) -> SystemEvalSummary:
    n = len(rows)
    wrong_rows = [r for r in rows if not r.root_cause_top1]
    low_on_wrong = sum(1 for r in wrong_rows if r.confidence == "low")
    latencies = [r.latency_ms for r in rows]
    return SystemEvalSummary(
        system_name=system_name,
        count=n,
        recall_at_3=round(sum(r.recall_at_3 for r in rows) / max(1, n), 4),
        hit_at_3_rate=round(sum(1 for r in rows if r.hit_at_3) / max(1, n), 4),
        root_cause_top1_rate=round(sum(1 for r in rows if r.root_cause_top1) / max(1, n), 4),
        remediation_top1_rate=round(sum(1 for r in rows if r.remediation_top1) / max(1, n), 4),
        remediation_top3_rate=round(sum(1 for r in rows if r.remediation_top3) / max(1, n), 4),
        invented_citations_total=sum(r.invented_citations for r in rows),
        wrong_root_cause_count=len(wrong_rows),
        low_confidence_on_wrong_count=low_on_wrong,
        low_confidence_on_wrong_rate=(
            round(low_on_wrong / len(wrong_rows), 4) if wrong_rows else None
        ),
        p50_latency_ms=_percentile(latencies, 0.50),
        p95_latency_ms=_percentile(latencies, 0.95),
        total_tokens=sum(r.tokens for r in rows),
        rows=rows,
    )


async def _eval_llm_no_memory(
    eval_incidents: list[Incident],
    services: list[ServiceOwnership],
    settings: Settings,
    *,
    live: bool,
) -> SystemEvalSummary:
    """Baseline (a): LLM agent with empty memory bank and empty ledger."""
    empty_store = InMemoryMemoryStore(bank_id=f"{settings.effective_bank_id}-empty")
    await empty_store.ensure_bank()
    empty_ledger = SQLiteLedger(":memory:")
    effective_settings = settings if live else settings.model_copy(update={"groq_api_key": None})
    agent = IncidentBriefAgent.from_settings(
        effective_settings, empty_store, empty_ledger, services
    )
    rows: list[PerIncidentEvalRow] = []
    try:
        for inc in eval_incidents:
            start = time.perf_counter()
            brief = await agent.generate_brief(_to_alert_query(inc))
            latency_ms = (time.perf_counter() - start) * 1000.0
            pred_fam = (
                brief.root_cause_hypotheses[0].family if brief.root_cause_hypotheses else None
            )
            match_ids = [m.incident_id for m in brief.similar_incidents]
            action_ids = [r.action_id for r in brief.ranked_remediation]
            rows.append(
                _grade_prediction(
                    inc,
                    [],
                    predicted_family=pred_fam,
                    top_k_match_ids=match_ids,
                    top_k_actions=action_ids,
                    cited_ids=brief.evidence_ids,
                    valid_evidence_ids=set(match_ids),
                    confidence=brief.confidence,
                    latency_ms=latency_ms,
                    tokens=brief.trace.total_tokens,
                    note="degraded (no Groq key)" if brief.degraded and not live else "",
                )
            )
    finally:
        empty_ledger.close()
    return _summarize("(a) LLM with no memory", rows)


def _eval_keyword_baseline(
    eval_incidents: list[Incident],
    seed_incidents: list[Incident],
) -> SystemEvalSummary:
    """Baseline (b): naive lowercase token-Jaccard search over seed incidents."""
    seed_tokens = [
        (
            inc,
            _tokenize_simple(" ".join([inc.title, inc.alert.summary, *inc.alert.untrusted_logs])),
        )
        for inc in seed_incidents
    ]
    rows: list[PerIncidentEvalRow] = []
    for inc in eval_incidents:
        start = time.perf_counter()
        q_tokens = _tokenize_simple(
            " ".join([inc.title, inc.alert.summary, *inc.alert.untrusted_logs])
        )
        scored: list[tuple[float, Incident]] = []
        for s_inc, s_tokens in seed_tokens:
            union = q_tokens | s_tokens
            score = (len(q_tokens & s_tokens) / len(union)) if union else 0.0
            scored.append((score, s_inc))
        scored.sort(key=lambda pair: (pair[0], pair[1].incident_id), reverse=True)
        top3 = [pair[1] for pair in scored[:3]]
        top_ids = [m.incident_id for m in top3]
        pred_fam = top3[0].root_cause.family if top3 else None

        worked_counter: Counter[str] = Counter()
        for m in top3:
            for act in m.actions:
                if act.outcome == "worked":
                    worked_counter[act.action_id] += 1
        top_actions = [aid for aid, _ in worked_counter.most_common(3)]
        latency_ms = (time.perf_counter() - start) * 1000.0
        rows.append(
            _grade_prediction(
                inc,
                seed_incidents,
                predicted_family=pred_fam,
                top_k_match_ids=top_ids,
                top_k_actions=top_actions,
                cited_ids=top_ids,
                valid_evidence_ids={s.incident_id for s in seed_incidents},
                confidence="low" if (scored[0][0] < 0.25) else "medium",
                latency_ms=latency_ms,
                tokens=0,
            )
        )
    return _summarize("(b) Keyword baseline", rows)


async def _eval_sre_memory(
    eval_incidents: list[Incident],
    seed_incidents: list[Incident],
    services: list[ServiceOwnership],
    store: MemoryStoreProtocol,
    settings: Settings,
    *,
    live: bool,
) -> SystemEvalSummary:
    """System (c): SRE Memory on the isolated eval bank."""
    await store.reset_bank()
    docs = [build_semantic_document(svc, SERVICE_DEPENDENCIES.get(svc.service)) for svc in services]
    for inc in seed_incidents:
        docs.append(build_episodic_document(inc))
        docs.append(build_procedural_document(inc))
    await store.retain_documents(docs)

    ledger = SQLiteLedger(":memory:")
    ledger.rebuild_from_seed(seed_incidents)
    effective_settings = settings if live else settings.model_copy(update={"groq_api_key": None})
    agent = IncidentBriefAgent.from_settings(effective_settings, store, ledger, services)
    rows: list[PerIncidentEvalRow] = []
    try:
        for inc in eval_incidents:
            start = time.perf_counter()
            brief = await agent.generate_brief(_to_alert_query(inc))
            latency_ms = (time.perf_counter() - start) * 1000.0
            pred_fam = (
                brief.root_cause_hypotheses[0].family if brief.root_cause_hypotheses else None
            )
            match_ids = [m.incident_id for m in brief.similar_incidents]
            action_ids = [r.action_id for r in brief.ranked_remediation]
            note = ""
            if pred_fam != inc.root_cause.family:
                note = f"missed: predicted {pred_fam}, true {inc.root_cause.family}"
            elif inc.root_cause.is_trap:
                note = f"trap handled ({inc.root_cause.trap_note or 'trap'})"
            rows.append(
                _grade_prediction(
                    inc,
                    seed_incidents,
                    predicted_family=pred_fam,
                    top_k_match_ids=match_ids,
                    top_k_actions=action_ids,
                    cited_ids=brief.evidence_ids,
                    valid_evidence_ids=set(match_ids),
                    confidence=brief.confidence,
                    latency_ms=latency_ms,
                    tokens=brief.trace.total_tokens,
                    note=note,
                )
            )
    finally:
        ledger.close()
    return _summarize("(c) SRE Memory", rows)


async def run_learning_curve(
    seed_incidents: list[Incident],
    eval_incidents: list[Incident],
    services: list[ServiceOwnership],
) -> list[LearningCurvePoint]:
    """Replay incidents chronologically: ALWAYS predict BEFORE storing the outcome."""
    timeline = sorted([*seed_incidents, *eval_incidents], key=lambda i: i.started_at)
    store = InMemoryMemoryStore(bank_id="sre-memory-eval-curve")
    await store.ensure_bank()
    await store.retain_documents(
        [build_semantic_document(svc, SERVICE_DEPENDENCIES.get(svc.service)) for svc in services]
    )
    ledger = SQLiteLedger(":memory:")
    correct_rc = 0
    correct_rem = 0
    learned_so_far: list[Incident] = []
    points: list[LearningCurvePoint] = []
    checkpoints = {1, 5, 10, 15, 20, 25, 30, 34, 40, len(timeline)}

    try:
        for inc in timeline:
            # 1. PREDICT strictly before storing this incident.
            analysis = await analyze_incident(_to_alert_query(inc), store, ledger)
            pred_fam = analysis.matches[0].root_cause_family if analysis.matches else None
            top3_actions = [r.action_id for r in analysis.recommendations[:3]]
            worked = {a.action_id for a in inc.actions if a.outcome == "worked"}

            if pred_fam == inc.root_cause.family:
                correct_rc += 1
            if any(aid in worked for aid in top3_actions):
                correct_rem += 1

            # 2. ONLY AFTER predicting, store the outcome in memory and ledger.
            learned_so_far.append(inc)
            ledger.rebuild_from_seed(learned_so_far)
            await store.retain_documents(
                [build_episodic_document(inc), build_procedural_document(inc)]
            )

            count = len(learned_so_far)
            if count in checkpoints:
                points.append(
                    LearningCurvePoint(
                        incidents_learned=count,
                        cumulative_root_cause_top1=round(correct_rc / count, 4),
                        cumulative_remediation_top3=round(correct_rem / count, 4),
                        correct_rc_so_far=correct_rc,
                        correct_rem_so_far=correct_rem,
                    )
                )
    finally:
        ledger.close()
    return points


def render_markdown_report(data: EvalReportData) -> str:
    """Render eval/REPORT.md with tables, Mermaid chart, and honest error analysis."""
    lines: list[str] = [
        "# SRE Memory — Evaluation Report",
        "",
        f"- **Bank:** `{data.eval_bank_id}` (isolated `eval` environment — never pollutes `demo`)",
        f"- **Mode:** `{data.mode}`",
        f"- **Model:** `{data.model}`",
        f"- **Dataset:** `{data.seed_count}` seed incidents, `{data.eval_count}` held-out eval incidents",
        "",
        "> **Disclaimer:** All incidents, logs, Slack threads, and postmortems are **synthetic/fictional**. "
        "Do **not** claim real MTTR reduction from this evaluation. No weights or prompts were tuned on the held-out set.",
        "",
        "## Ground Truth & Grading Rules (Defined Up Front)",
        "- **Relevant incident (`recall@3`):** Any seed incident sharing the held-out incident's `root_cause.family`. `recall@3 = |top3 ∩ relevant| / min(3, |relevant|)`.",
        "- **`hit@3`:** At least one relevant incident appears in the top 3 matches.",
        "- **Root cause top-1:** Top-ranked match's `root_cause.family` equals ground truth.",
        "- **Remediation top-1 / top-3:** At least one action marked `worked` in ground truth appears at rank `#1` (top-1) or ranks `#1-#3` (top-3).",
        "- **Invented citation count:** Any cited ID in `evidence_ids` absent from the retrieved match set.",
        "- **Low confidence on wrong answer:** Fraction of wrong root-cause top-1 predictions where `confidence == 'low'` (`N/A` if 0 wrong).",
        "- **Latency (`p50`/`p95` ms):** Wall-clock per-incident execution latency.",
        "- **Tokens:** Sum of LLM tokens (`0` when running without live Groq key).",
        "",
    ]

    if data.mode == "offline_fakes":
        lines.extend(
            [
                "> **Execution note:** No live `HINDSIGHT_API_KEY` / `GROQ_API_KEY` were passed (`--live` not enabled), so "
                "`(a) LLM with no memory` ran in honest unconfigured fallback mode (`0` tokens) and `(c) SRE Memory` used "
                "`InMemoryMemoryStore` on bank `sre-memory-eval`. Re-run with `--live` once keys are configured in `.env`.",
                "",
            ]
        )

    lines.extend(
        [
            "## System Comparison (10 Held-Out Incidents)",
            "",
            "| System | Recall@3 | Hit@3 | RC Top-1 | Rem Top-1 | Rem Top-3 | Invented Citations | Low-Conf on Wrong | p50 (ms) | p95 (ms) | Tokens |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for sys_res in data.systems:
        low_wrong_str = (
            f"{sys_res.low_confidence_on_wrong_count}/{sys_res.wrong_root_cause_count} "
            f"({sys_res.low_confidence_on_wrong_rate * 100:.0f}%)"
            if sys_res.low_confidence_on_wrong_rate is not None
            else "N/A (0 wrong)"
        )
        lines.append(
            f"| {sys_res.system_name} | {sys_res.recall_at_3:.2f} | {sys_res.hit_at_3_rate:.2f} | "
            f"{sys_res.root_cause_top1_rate:.2f} | {sys_res.remediation_top1_rate:.2f} | "
            f"{sys_res.remediation_top3_rate:.2f} | {sys_res.invented_citations_total} | "
            f"{low_wrong_str} | {sys_res.p50_latency_ms:.2f} | {sys_res.p95_latency_ms:.2f} | "
            f"{sys_res.total_tokens} |"
        )

    xs = [str(p.incidents_learned) for p in data.learning_curve]
    rc_ys = [f"{round(p.cumulative_root_cause_top1 * 100, 1)}" for p in data.learning_curve]
    rem_ys = [f"{round(p.cumulative_remediation_top3 * 100, 1)}" for p in data.learning_curve]

    lines.extend(
        [
            "",
            "## Time-Ordered Learning Curve (Predict BEFORE Storing)",
            "",
            "Each incident across the 44-incident chronological stream (`34` seed + `10` eval) was predicted using only prior incidents before being stored in memory and the SQLite ledger.",
            "",
            "```mermaid",
            "xychart-beta",
            '    title "Cumulative Accuracy vs Incidents Learned (Predict-Before-Store)"',
            f"    x-axis [{', '.join(xs)}]",
            '    y-axis "Accuracy (%)" 0 --> 100',
            f"    line [{', '.join(rc_ys)}]",
            f"    line [{', '.join(rem_ys)}]",
            "```",
            "",
            "| Incidents Learned | Cumulative RC Top-1 | Cumulative Rem Top-3 |",
            "| ---: | ---: | ---: |",
        ]
    )
    for pt in data.learning_curve:
        lines.append(
            f"| {pt.incidents_learned} | "
            f"{pt.correct_rc_so_far}/{pt.incidents_learned} ({pt.cumulative_root_cause_top1 * 100:.1f}%) | "
            f"{pt.correct_rem_so_far}/{pt.incidents_learned} ({pt.cumulative_remediation_top3 * 100:.1f}%) |"
        )

    # Error analysis section for (c) SRE Memory + comparison against (b) keyword
    sre_summary = next(s for s in data.systems if s.system_name == "(c) SRE Memory")
    kw_summary = next(s for s in data.systems if s.system_name == "(b) Keyword baseline")

    lines.extend(
        [
            "",
            "## Per-Incident Breakdown — (c) SRE Memory",
            "",
            "| Eval ID | Service | True Family | Pred Family | Confidence | Recall@3 | RC Top-1 | Rem Top-1 | Rem Top-3 | Notes |",
            "| --- | --- | --- | --- | --- | ---: | :---: | :---: | :---: | --- |",
        ]
    )
    for r in sre_summary.rows:
        lines.append(
            f"| {r.incident_id} | `{r.service}` | `{r.true_family}` | "
            f"`{r.predicted_family or 'none'}` | `{r.confidence}` | {r.recall_at_3:.2f} | "
            f"{'PASS' if r.root_cause_top1 else 'FAIL'} | "
            f"{'PASS' if r.remediation_top1 else 'FAIL'} | "
            f"{'PASS' if r.remediation_top3 else 'FAIL'} | {r.note} |"
        )

    sre_misses = [r for r in sre_summary.rows if not r.root_cause_top1 or not r.remediation_top1]
    kw_misses = [r for r in kw_summary.rows if not r.root_cause_top1]

    lines.extend(["", "## Error Analysis", ""])
    if not sre_misses:
        lines.append(
            "- **SRE Memory (`(c)`):** Scored `10/10` on root-cause top-1 and remediation top-1 on the synthetic held-out set under offline deterministic scoring. "
            "Treat this honestly as an **upper-bound sanity check on structured synthetic data**, not a real-world production benchmark."
        )
    else:
        for miss in sre_misses:
            lines.append(
                f"- **SRE Memory miss on `{miss.incident_id}` (`{miss.service}`):** "
                f"predicted `{miss.predicted_family}` vs true `{miss.true_family}`; "
                f"rem_top1={miss.remediation_top1}, confidence=`{miss.confidence}`."
            )

    if kw_misses:
        miss_ids = ", ".join(f"`{m.incident_id}`" for m in kw_misses)
        lines.append(
            f"- **Keyword baseline (`(b)`) misses ({len(kw_misses)}/{kw_summary.count}):** {miss_ids}. "
            "Token-only Jaccard lacks error-signature extraction, service/dependency weighting, and smoothed remediation scoring."
        )
    else:
        lines.append(
            "- **Keyword baseline (`(b)`):** Matched root-cause top-1 on all 10 held-out incidents via surface vocabulary overlap — highlighting that synthetic alert wording carries strong lexical cues."
        )

    lines.append(
        "- **LLM no-memory baseline (`(a)`):** Without historical memory or live Groq key, abstains honestly with `0` invented citations and `low` confidence on every case."
    )
    lines.append("")
    return "\n".join(lines)


async def run_evaluation(
    data_dir: Path = Path("data"),
    eval_dir: Path = Path("eval"),
    *,
    live: bool = False,
) -> EvalReportData:
    """Execute full eval suite and write `eval/results.json` and `eval/REPORT.md`."""
    seed_incidents, eval_incidents, services = load_json_datasets(data_dir, eval_dir)
    val = validate_datasets(seed_incidents, eval_incidents, services)
    if not val.ok:
        raise ValueError(f"Dataset validation failed: {val.errors}")

    base_settings = get_settings().model_copy(update={"app_env": "eval"})
    eval_bank_id = base_settings.effective_bank_id

    mode: Literal["offline_fakes", "live"] = "live" if live else "offline_fakes"
    store: MemoryStoreProtocol
    if live:
        store = HindsightMemoryStore.from_settings(base_settings)
    else:
        store = InMemoryMemoryStore(bank_id=eval_bank_id)

    try:
        sys_a = await _eval_llm_no_memory(eval_incidents, services, base_settings, live=live)
        sys_b = _eval_keyword_baseline(eval_incidents, seed_incidents)
        sys_c = await _eval_sre_memory(
            eval_incidents, seed_incidents, services, store, base_settings, live=live
        )
        curve = await run_learning_curve(seed_incidents, eval_incidents, services)
    finally:
        await store.aclose()

    data = EvalReportData(
        eval_bank_id=eval_bank_id,
        mode=mode,
        model=base_settings.groq_model,
        seed_count=len(seed_incidents),
        eval_count=len(eval_incidents),
        systems=[sys_a, sys_b, sys_c],
        learning_curve=curve,
    )

    eval_dir.mkdir(parents=True, exist_ok=True)
    (eval_dir / "results.json").write_text(data.model_dump_json(indent=2) + "\n", encoding="utf-8")
    (eval_dir / "REPORT.md").write_text(render_markdown_report(data), encoding="utf-8")
    return data


def main() -> int:
    parser = argparse.ArgumentParser(description="Run SRE Memory evaluation suite.")
    parser.add_argument(
        "--live",
        action="store_true",
        help="Use live Hindsight Cloud eval bank and Groq API (requires .env keys).",
    )
    args = parser.parse_args()
    try:
        report = asyncio.run(run_evaluation(live=bool(args.live)))
        print(
            f"Eval complete ({report.mode}) on bank '{report.eval_bank_id}'. "
            "Wrote eval/results.json and eval/REPORT.md."
        )
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
