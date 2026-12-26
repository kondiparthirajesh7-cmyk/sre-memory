# SRE Memory

An incident-response assistant for on-call engineers. It remembers past incidents in **Hindsight**, recommends fixes ranked strictly by **deterministic code** (never LLM output), asks clarifying questions when uncertain, enforces **human-only remediation**, and learns from every verified outcome.

---

## The Problem
At 2 a.m., on-call engineers often repeat failed troubleshooting steps (like restarting pods when a deploy caused Redis connection-pool exhaustion) because past incidents, Slack threads, and postmortems are scattered and hard to search under pressure. Naive LLM chatbots invent confidence percentages, mix up similar symptoms with different root causes, or blindly trust malicious/noisy log lines.

## 30-Second Demo GIF
> *Not recorded yet:* Playwright Chromium is not installed on this machine (`npx playwright install chromium`), so no GIF binary was fabricated or committed. Follow [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md) to run or record the 60-second walkthrough locally.

---

## Architecture

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for full details, failure modes, API contracts, and ADRs.

```mermaid
sequenceDiagram
    actor Human as On-Call Engineer
    participant UI as React Console
    participant API as FastAPI Backend
    participant Ledger as SQLite Ledger
    participant Mem as Hindsight Memory
    participant Rank as Deterministic Ranker
    participant LLM as Groq (openai/gpt-oss-120b)

    Human->>UI: Alert + untrusted logs / Slack
    UI->>API: POST /api/incidents/analyze
    API->>Mem: Dual-pass arecall (service + cross-service)
    API->>Ledger: Fetch raw records & exact outcome counts
    API->>Rank: Score similarity, smoothed rate, confidence
    API->>LLM: Phase A tools (no JSON schema) -> Phase B strict JSON prose
    Note over LLM: Untrusted input wrapped in <untrusted_data>.<br/>Citations verified against retrieved evidence.
    API-->>UI: Urgency-ordered IncidentBrief
    Human->>UI: Approve & perform fix manually, then record outcome
    UI->>API: POST /incidents/{id}/resolution (confirm=false -> confirm=true)
    API->>Ledger: Atomic save/replace (no double counting)
    API->>Mem: aretain + verify (or keep pending 'not yet learned')
    API-->>UI: 'What changed' diff + synthesis reflect summaries
```

---

## Evaluation Results (Synthetic Held-Out Set)

Full report: [eval/REPORT.md](eval/REPORT.md) · Raw JSON: [eval/results.json](eval/results.json)

> **Disclaimer:** All incidents are fictional/synthetic. Do **not** claim real MTTR reduction from this evaluation. Run in `offline_fakes` mode (no live Hindsight/Groq keys configured yet) on isolated bank `sre-memory-eval`. No parameters were tuned on the held-out set.

| System | Recall@3 | Hit@3 | RC Top-1 | Rem Top-1 | Rem Top-3 | Invented Citations | Low-Conf on Wrong | p50 (ms) | p95 (ms) | Tokens |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| (a) LLM with no memory | 0.00 | 0.00 | 0.00 | 0.00 | 0.00 | 0 | 10/10 (100%) | 0.04 | 0.19 | 0 |
| (b) Keyword baseline | 0.70 | 1.00 | 1.00 | 0.60 | 1.00 | 0 | N/A (0 wrong) | 0.12 | 0.18 | 0 |
| (c) SRE Memory | 0.53 | 1.00 | 1.00 | 0.70 | 0.90 | 0 | N/A (0 wrong) | 6.95 | 8.86 | 0 |

**Predict-before-store learning curve (44 chronological incidents):** RC Top-1 rose from `0.0%` (1 learned) → `41.2%` (34 learned) → `54.5%` (44 learned); Rem Top-3 rose from `0.0%` → `44.1%` → `54.5%`.

---

## Design Trade-Offs
- **Why Hindsight (Cloud default, swappable via `HINDSIGHT_BASE_URL`):** Semantic, temporal, and graph memory layer with environment-isolated banks (`dev`, `demo`, `eval`), `document_id` upserts (`<id>:<kind>`), and tag-based filtering. SQLite stays minimal and rebuildable.
- **Why Deterministic Ranking:** Similarity scores, exact raw counts (`worked 1 of 3`), smoothed rates `(successes + 1) / (attempts + 2)`, and confidence tiers are reproducible Python math — immune to LLM drift or prompt injection.
- **Why Two-Phase Groq Calls:** Groq does not combine tool calling with strict Structured Outputs in one request, so Phase A uses allow-listed read-only tools and Phase B emits strict JSON explanations merged onto immutable Step 4 numbers.
- **Why Human Approval Only:** SRE Memory never executes remediation. Production changes stay strictly human-approved and human-executed.

---

## Quickstart

### Local Development (Python `3.13.7` + Node)
```bash
cp .env.example .env   # Fill in HINDSIGHT_API_KEY and GROQ_API_KEY for live mode
make setup
make test
make eval              # Offline eval by default; pass --live for real APIs
make seed              # Seeds current APP_ENV bank (dev | demo | eval)
```

On Windows PowerShell (without `make`):
```powershell
.\.venv\Scripts\uvicorn.exe sre_memory.main:app --app-dir backend/src --reload --port 8000
cd frontend; npm run dev
```

### Docker Compose
```bash
cp .env.example .env
docker compose up --build
# Frontend: http://localhost:8080  |  Backend: http://localhost:8000/health
```

### Public Demo Safety Controls
- Per-IP sliding-window rate limit (`RATE_LIMIT_REQUESTS_PER_MINUTE=30`, returns `429` + `Retry-After`; `/health` exempt).
- Safe reset endpoint (`POST /api/demo/reset`) is **disabled by default** and requires **all three**: `DEMO_RESET_ENABLED=true`, `APP_ENV=demo`, and matching `X-Demo-Reset-Token` header verified with `secrets.compare_digest`.
- Security headers set on every response (`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`).

---

## Known Limitations
- **Offline tests & eval only so far:** No live Hindsight Cloud or Groq API keys are configured in this workspace, so live integration and `--live` eval have not been executed yet.
- **Playwright Chromium not downloaded locally:** `frontend/tests/dashboard.spec.ts` passes ESLint and TypeScript checks, but running it requires `npx playwright install chromium`.
- **No 30-second GIF recorded yet:** Blocked on installing Playwright Chromium / browser tooling.
- **Remediation aggregation quirk (untuned):** As documented in [eval/REPORT.md](eval/REPORT.md), `rank_remediations` mixes outcomes from lower-ranked cross-family matches, causing Rem Top-1 misses on `EVAL-2002`, `EVAL-2003`, and `EVAL-2009` even when RC Top-1 was correct.
- **In-process rate limiter & incident lock:** Suitable for a single-container demo; multi-replica deployments need shared Redis rate limiting and distributed locks.
- **Environment notes:** `make`, `pre-commit`, and Docker were checked separately (Windows host lacks `make` and `pre-commit`); `fastapi.testclient` emits a `StarletteDeprecationWarning` for `httpx` vs `httpx2`.
