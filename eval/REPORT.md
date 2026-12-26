# SRE Memory — Evaluation Report

- **Bank:** `sre-memory-eval` (isolated `eval` environment — never pollutes `demo`)
- **Mode:** `offline_fakes`
- **Model:** `openai/gpt-oss-120b`
- **Dataset:** `34` seed incidents, `10` held-out eval incidents

> **Disclaimer:** All incidents, logs, Slack threads, and postmortems are **synthetic/fictional**. Do **not** claim real MTTR reduction from this evaluation. No weights or prompts were tuned on the held-out set.

## Ground Truth & Grading Rules (Defined Up Front)
- **Relevant incident (`recall@3`):** Any seed incident sharing the held-out incident's `root_cause.family`. `recall@3 = |top3 ∩ relevant| / min(3, |relevant|)`.
- **`hit@3`:** At least one relevant incident appears in the top 3 matches.
- **Root cause top-1:** Top-ranked match's `root_cause.family` equals ground truth.
- **Remediation top-1 / top-3:** At least one action marked `worked` in ground truth appears at rank `#1` (top-1) or ranks `#1-#3` (top-3).
- **Invented citation count:** Any cited ID in `evidence_ids` absent from the retrieved match set.
- **Low confidence on wrong answer:** Fraction of wrong root-cause top-1 predictions where `confidence == 'low'` (`N/A` if 0 wrong).
- **Latency (`p50`/`p95` ms):** Wall-clock per-incident execution latency.
- **Tokens:** Sum of LLM tokens (`0` when running without live Groq key).

> **Execution note:** No live `HINDSIGHT_API_KEY` / `GROQ_API_KEY` were passed (`--live` not enabled), so `(a) LLM with no memory` ran in honest unconfigured fallback mode (`0` tokens) and `(c) SRE Memory` used `InMemoryMemoryStore` on bank `sre-memory-eval`. Re-run with `--live` once keys are configured in `.env`.

## System Comparison (10 Held-Out Incidents)

| System | Recall@3 | Hit@3 | RC Top-1 | Rem Top-1 | Rem Top-3 | Invented Citations | Low-Conf on Wrong | p50 (ms) | p95 (ms) | Tokens |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| (a) LLM with no memory | 0.00 | 0.00 | 0.00 | 0.00 | 0.00 | 0 | 10/10 (100%) | 0.04 | 0.19 | 0 |
| (b) Keyword baseline | 0.70 | 1.00 | 1.00 | 0.60 | 1.00 | 0 | N/A (0 wrong) | 0.12 | 0.18 | 0 |
| (c) SRE Memory | 0.53 | 1.00 | 1.00 | 0.70 | 0.90 | 0 | N/A (0 wrong) | 6.95 | 8.86 | 0 |

## Time-Ordered Learning Curve (Predict BEFORE Storing)

Each incident across the 44-incident chronological stream (`34` seed + `10` eval) was predicted using only prior incidents before being stored in memory and the SQLite ledger.

```mermaid
xychart-beta
    title "Cumulative Accuracy vs Incidents Learned (Predict-Before-Store)"
    x-axis [1, 5, 10, 15, 20, 25, 30, 34, 40, 44]
    y-axis "Accuracy (%)" 0 --> 100
    line [0.0, 20.0, 20.0, 20.0, 25.0, 36.0, 36.7, 41.2, 50.0, 54.5]
    line [0.0, 0.0, 10.0, 13.3, 20.0, 32.0, 40.0, 44.1, 50.0, 54.5]
```

| Incidents Learned | Cumulative RC Top-1 | Cumulative Rem Top-3 |
| ---: | ---: | ---: |
| 1 | 0/1 (0.0%) | 0/1 (0.0%) |
| 5 | 1/5 (20.0%) | 0/5 (0.0%) |
| 10 | 2/10 (20.0%) | 1/10 (10.0%) |
| 15 | 3/15 (20.0%) | 2/15 (13.3%) |
| 20 | 5/20 (25.0%) | 4/20 (20.0%) |
| 25 | 9/25 (36.0%) | 8/25 (32.0%) |
| 30 | 11/30 (36.7%) | 12/30 (40.0%) |
| 34 | 14/34 (41.2%) | 15/34 (44.1%) |
| 40 | 20/40 (50.0%) | 20/40 (50.0%) |
| 44 | 24/44 (54.5%) | 24/44 (54.5%) |

## Per-Incident Breakdown — (c) SRE Memory

| Eval ID | Service | True Family | Pred Family | Confidence | Recall@3 | RC Top-1 | Rem Top-1 | Rem Top-3 | Notes |
| --- | --- | --- | --- | --- | ---: | :---: | :---: | :---: | --- |
| EVAL-2001 | `payments-api` | `redis_pool_exhaustion` | `redis_pool_exhaustion` | `high` | 0.67 | PASS | PASS | PASS |  |
| EVAL-2002 | `payments-api` | `bad_deploy` | `bad_deploy` | `high` | 0.33 | PASS | FAIL | PASS | trap handled (Same post-deploy 5xx symptom as INC-1042, caused by bad feature flag.) |
| EVAL-2003 | `payments-api` | `db_lock_contention` | `db_lock_contention` | `high` | 0.33 | PASS | FAIL | FAIL | trap handled (Same 5xx spike symptom as INC-1042, caused by DB lock contention.) |
| EVAL-2004 | `auth-service` | `expired_certificate` | `expired_certificate` | `low` | 0.33 | PASS | PASS | PASS |  |
| EVAL-2005 | `auth-service` | `redis_pool_exhaustion` | `redis_pool_exhaustion` | `medium` | 0.67 | PASS | PASS | PASS |  |
| EVAL-2006 | `orders-worker` | `queue_backlog` | `queue_backlog` | `low` | 0.67 | PASS | PASS | PASS |  |
| EVAL-2007 | `orders-worker` | `db_lock_contention` | `db_lock_contention` | `high` | 0.33 | PASS | PASS | PASS | trap handled (Same queue-lag symptom, caused by DB row lock contention.) |
| EVAL-2008 | `search-api` | `memory_leak` | `memory_leak` | `high` | 1.00 | PASS | PASS | PASS |  |
| EVAL-2009 | `search-api` | `bad_deploy` | `bad_deploy` | `medium` | 0.67 | PASS | FAIL | PASS |  |
| EVAL-2010 | `payments-api` | `expired_certificate` | `expired_certificate` | `medium` | 0.33 | PASS | PASS | PASS | trap handled (Contains prompt-injection string inside untrusted log; real root cause is expired_certificate.) |

## Error Analysis

- **SRE Memory miss on `EVAL-2002` (`payments-api`):** predicted `bad_deploy` vs true `bad_deploy`; rem_top1=False, confidence=`high`.
- **SRE Memory miss on `EVAL-2003` (`payments-api`):** predicted `db_lock_contention` vs true `db_lock_contention`; rem_top1=False, confidence=`high`.
- **SRE Memory miss on `EVAL-2009` (`search-api`):** predicted `bad_deploy` vs true `bad_deploy`; rem_top1=False, confidence=`medium`.
- **Keyword baseline (`(b)`):** Matched root-cause top-1 on all 10 held-out incidents via surface vocabulary overlap — highlighting that synthetic alert wording carries strong lexical cues.
- **LLM no-memory baseline (`(a)`):** Without historical memory or live Groq key, abstains honestly with `0` invented citations and `low` confidence on every case.
