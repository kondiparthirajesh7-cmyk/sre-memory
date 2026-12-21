# SRE Memory — Architecture

> **Status:** Step 1 (architecture and skeleton only). No incident-response features are implemented yet.

SRE Memory is an incident-response assistant for on-call engineers. It remembers past incidents in Hindsight, recommends fixes ranked strictly by deterministic code, asks clarifying questions when evidence is insufficient, and learns from human-verified outcomes.

---

## Components

| Component | Path | Responsibility |
| --- | --- | --- |
| **Web UI** | `frontend/` | React + Vite + TypeScript + Tailwind console. Displays recalled incidents, deterministic metrics, untrusted-data boundaries, clarifying questions, human-only action checklists, outcome submission, and degraded-mode banners. |
| **API Service** | `backend/src/sre_memory/` | FastAPI + Pydantic v2 service. Orchestrates intake, recall, deterministic ranking, LLM briefing, outcome recording, and `/health` dependency checks. |
| **Memory Layer (Hindsight)** | External (`HINDSIGHT_BASE_URL`) | Central semantic, temporal, and graph memory layer via `hindsight-client==1.3.3`. Defaults to Hindsight Cloud; switchable to self-hosted by changing `HINDSIGHT_BASE_URL` in `.env` with no code changes. |
| **Reasoner (Groq)** | External (`GROQ_MODEL`) | `groq==1.7.0` using `openai/gpt-oss-120b` (env-driven). Synthesizes grounded incident briefs and clarifying questions from recalled evidence. Treats alert text, logs, and Slack threads as untrusted data. Never computes ranking, success rates, or confidence. |
| **Deterministic Engine** | `backend/` *(planned)* | Pure Python module computing similarity scores, exact historical success rates, confidence tiers, and abstention/question triggers. |
| **Raw Record & Outcome Ledger (SQLite)** | `data/` *(planned)* | Holds only raw incident records and the outcome ledger for exact counting. Fully rebuildable from seed files in `data/` and stored outcomes. |
| **Evaluation Harness** | `eval/` *(planned)* | Offline evaluation scripts measuring recall quality, ranking determinism, prompt-injection resistance, and abstention behavior. |
| **Human On-Call Engineer** | External | Reviews evidence, answers clarifying questions, approves and executes every remediation manually, and submits the real outcome. |

---

## Core Flow: Alert → Recall → Brief → Outcome → Retain

```mermaid
sequenceDiagram
    actor Human as On-Call Engineer
    participant UI as Frontend (React)
    participant API as FastAPI Backend
    participant Ledger as SQLite Ledger
    participant Mem as Hindsight Memory
    participant Rank as Deterministic Ranker
    participant LLM as Groq Reasoner

    Human->>UI: Paste alert / logs / Slack thread
    UI->>API: POST /api/incidents (untrusted payload)
    API->>Ledger: Store raw incident record
    API->>Mem: arecall(bank_id, structured query)
    Mem-->>API: Candidate past incidents & facts
    API->>Ledger: Read exact outcome counts per candidate fix
    Ledger-->>API: Exact success / failure / rollback counts
    API->>Rank: Compute ranking, success rates, confidence
    Rank-->>API: Ranked fixes + confidence tier + low-confidence flag
    API->>LLM: Brief request (recalled facts + delimited untrusted input)
    Note over LLM: Untrusted text framed as data only.<br/>No ranking or score generation allowed.
    LLM-->>API: Grounded brief + clarifying questions (if unsure)
    API-->>UI: Brief, ranked fixes, evidence, questions, health flags
    UI-->>Human: Show recommendations & untrusted-data labels

    opt Clarifying questions returned
        Human->>UI: Submit answers
        UI->>API: POST /api/incidents/{id}/answers
        API->>Mem: arecall(bank_id, refined query)
        API->>Rank: Recompute deterministic ranking & confidence
        API->>LLM: Updated grounded brief
        API-->>UI: Refined brief & ranked fixes
    end

    Note over Human: Human approves and executes remediation manually.<br/>SRE Memory never executes remediation.

    Human->>UI: Record actual outcome + notes
    UI->>API: POST /api/incidents/{id}/outcomes
    API->>Ledger: Append immutable outcome ledger entry
    API->>Mem: aretain(bank_id, incident + approved fix + outcome)
    Mem-->>API: Retained confirmation (or degraded error)
    API-->>UI: Recorded outcome + Hindsight sync status
```

---

## API Contract

### Implemented in Step 1

#### `GET /health`
Actively probes Hindsight and Groq connectivity independently and reports each service separately. No secrets are ever returned.

- **HTTP Status:** `200 OK` when both Hindsight and Groq report `status: "ok"`; `503 Service Unavailable` when either is `not_configured` or `degraded`.
- **Response (`HealthResponse`):**
```json
{
  "status": "ok | degraded",
  "version": "0.1.0",
  "environment": "development",
  "components": {
    "hindsight": {
      "configured": true,
      "status": "ok | degraded | not_configured",
      "latency_ms": 42.3,
      "detail": "Connected to Hindsight API.",
      "api_version": "x.y.z"
    },
    "groq": {
      "configured": true,
      "status": "ok | degraded | not_configured",
      "latency_ms": 68.1,
      "detail": "Connected to Groq API; configured model is available.",
      "model": "openai/gpt-oss-120b",
      "model_available": true
    }
  }
}
```
Unit tests and CI inject fake probes for both components so they make no network calls and need no real keys.

### Planned Endpoints *(Not Implemented Yet)*

| Method & Path | Purpose | Key Contract Notes |
| --- | --- | --- |
| `POST /api/incidents` | Ingest alert/log/Slack input, store raw record, recall, rank, and brief. | Marks raw inputs as `untrusted`. Returns ranked fixes, deterministic metrics, brief, questions, and degradation flags. |
| `GET /api/incidents` | List recorded incidents from SQLite raw store. | Read-only pagination. |
| `GET /api/incidents/{id}` | Retrieve full incident state, evidence, and recorded outcomes. | Returns explicit `degraded` state if Hindsight recall is unavailable. |
| `POST /api/incidents/{id}/answers` | Submit answers to clarifying questions and re-rank/re-brief. | Re-runs deterministic ranking after refined recall. |
| `POST /api/incidents/{id}/outcomes` | Record a human-verified outcome in SQLite and retain to Hindsight. | Never executes actions. Reports partial failure honestly if SQLite succeeds and Hindsight `aretain` fails. |
| `POST /api/admin/rebuild-ledger` | Rebuild SQLite raw records and outcome ledger from `data/` seed files + stored outcomes. | Verifies Hindsight remains the central memory layer. |

---

## Failure Modes & Degradation Behavior

No failure is silently swallowed, and no degraded dependency ever reports fake success.

| Failure Mode | Detection | API Behavior | UI Behavior |
| --- | --- | --- | --- |
| **Hindsight unreachable / timeout / auth error** | `aget_version()` or `arecall()` / `aretain()` raises exception or times out. | `/health` returns `503` with `hindsight.status = "degraded"` and sanitized error type/message. Incident routes return explicit degradation notice instead of empty results pretending "no history". | Persistent banner showing Hindsight is degraded/unreachable. |
| **Groq unreachable / rate-limited / timeout** | `models.list()` or completion call fails. | `/health` returns `503` with `groq.status = "degraded"`. Planned brief route returns deterministic ranked fixes + raw evidence without LLM prose and flags `brief_degraded: true`. | Banner explaining LLM brief is unavailable while showing deterministic rankings directly. |
| **Configured `GROQ_MODEL` missing from Groq account** | `models.list()` succeeds but model ID is absent. | `/health` returns `503` with `groq.status = "degraded"` and `model_available: false`. | Configuration warning naming the missing model ID. |
| **Missing API keys (`.env` incomplete)** | Settings check before network call. | `/health` returns `503` with `status: "not_configured"` and skips external call. | Shows unconfigured state per service. |
| **Prompt injection in alert / logs / Slack** | Treated as untrusted data by framing and schema separation. | Raw text is never concatenated into system instructions and never enters deterministic scoring. | Renders raw evidence in clearly labeled untrusted-data blocks. |
| **Insufficient or conflicting history** | Deterministic sample-count / confidence threshold check. | Returns low confidence tier and triggers clarifying questions or abstains rather than over-claiming. | Highlights low confidence and exact `successes / attempts` counts. |
| **Partial write (SQLite ok, Hindsight `aretain` fails)** | Exception on `aretain()` after ledger append. | Returns explicit `hindsight_sync: "failed"` status with retry visibility (never reports full success). | Displays unsynced-outcome warning so engineer knows memory is out of sync. |
| **SQLite missing or corrupted** | Schema/integrity error on open. | Fails loudly with error detail; operator runs `make reset` / rebuild from `data/` seed files and stored outcomes. | Displays ledger-unavailable error banner. |

---

## Decision Records

### ADR-001: Why Hindsight
- **Decision:** Use Hindsight (`hindsight-client==1.3.3`) as the central memory layer, defaulting to Hindsight Cloud via `HINDSIGHT_BASE_URL` and `HINDSIGHT_API_KEY` in `.env`, with SQLite limited to raw records and an exact outcome ledger.
- **Rationale:** Past incidents benefit from semantic, temporal, and graph-based recall rather than brittle keyword matching. Keeping base URL and API key strictly in `.env` allows moving between Hindsight Cloud and a self-hosted Hindsight server without code changes.
- **Trade-offs:** Adds an external network dependency during live recall/retain. Mitigated via explicit degradation reporting in `/health` and API responses, protocol ports (`MemoryStore`), and fakes for unit tests and CI.

### ADR-002: Why Deterministic Ranking
- **Decision:** Compute candidate ranking, historical success rates, and confidence tiers in pure deterministic Python code (`scoring_config.py`, `ranking.py`) — never from LLM output.
- **Similarity weights (sum = `1.0`):** `hindsight_rank` (`0.25`), `error_signature` (`0.25`), `symptom_overlap` (`0.20`), `service_or_dependency` (`0.20`), `recent_deploy` (`0.10`). Relevance floor: `score >= 0.30` and non-zero content overlap (`error_signature > 0` or `symptom_overlap > 0`).
- **Remediation scoring:** Exact raw counts shown (e.g., `worked 1 of 3`). `partial` counts as `0.5` success and `1.0` attempt; `not_tried` is excluded from both. Unweighted smoothed rate `(successes + 1) / (attempts + 2)` and similarity-weighted smoothed score `(weighted_successes + 1) / (weighted_attempts + 2)`.
- **Confidence thresholds:** `high` requires `top_score >= 0.70`, `root_cause_margin >= 0.15`, `evidence_count >= 2`; `medium` requires `(top_score >= 0.50 and margin >= 0.08 and evidence_count >= 2)` or `(top_score >= 0.60 and evidence_count == 1)`; otherwise `low` (triggers discriminating clarifying questions).
- **Rationale:** On-call decisions require reproducible, auditable numbers grounded in exact outcome counts. LLMs can hallucinate percentages, drift across model updates, or be steered by prompt injection inside logs and alerts.
- **Trade-offs:** Less flexible than letting an LLM invent ad-hoc scores. Mitigated by letting Groq explain *why* ranked evidence matters and ask clarifying questions while leaving every number to deterministic code.

### ADR-003: Why Human Approval
- **Decision:** SRE Memory never executes remediation commands or mutates production infrastructure. A human approves and performs every action and records the real outcome.
- **Rationale:** Production incidents carry high blast radius, and both historical memories and untrusted incoming alert/Slack data can be noisy, stale, or adversarial. Keeping execution strictly human-owned ensures accountability and eliminates autonomous failure modes.
- **Trade-offs:** Slower than automated runbooks for trivial incidents. Appropriate for high-stakes on-call triage where safe judgment outweighs automation speed.
