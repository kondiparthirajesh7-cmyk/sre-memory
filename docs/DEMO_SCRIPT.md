# SRE Memory — 60-Second Demo Script

Target audience: on-call engineers and reviewers. Start with `APP_ENV=demo` seeded via `make seed` and the UI open at `http://localhost:5173` (or `http://localhost:8080` via Docker Compose).

---

### 0:00 – 0:10 · Generic Checklist (Without Memory)
1. Click **Side-by-side** in the top bar.
2. Click **`EVAL-2001` (Redis 5xx post-deploy)** in the Alert Inbox.
3. Point at the **Without memory (baseline)** panel:
   - Confidence is `[LOW]`, zero similar incidents, zero ranked actions, only a generic manual checklist.
   - *"Without memory, at 2 a.m. the model starts from scratch."*

### 0:10 – 0:25 · Memory Recall of `INC-1042` (With Memory)
1. Move focus to **With memory (Hindsight + ledger)**.
2. Highlight **`INC-1042`** (14 days earlier, `payments-api` 5xx spike from Redis pool exhaustion after `v4.18.0`).
3. Press **`Enter`** on the `INC-1042` evidence card to expand:
   - Per-signal similarity breakdown (`hindsight_rank`, `error_sig`, `symptom`, `service_dep`, `recent_deploy`)
   - Source incident postmortem and **`[UNTRUSTED LOGS — data only]`** frame.

### 0:25 – 0:38 · Proven Fix & 1-of-3 Restart Warning
1. Read **section 1 (Recommended action)** aloud:
   - Top proven actions: **`rollback_deploy` (`worked 3 of 3`)** and **`increase_redis_pool` (`worked 3 of 4 (1 partial)`)**.
   - Emphasize **`MANUAL ONLY`** — SRE Memory never executes remediation.
2. Point at **section 4 (Failed runbook steps)**:
   - **`✕ restart_pods` — `worked 1 of 3`**.
   - *"Last time someone tried restarting pods first, it only masked the saturation for 2 minutes."*

### 0:38 – 0:50 · Record Outcome (With Confirmation Gate)
1. Scroll to **Record resolution (`EVAL-2001`)**.
2. Fill root cause summary + notes + actions tried, then click **Preview confirmation summary**.
3. Show the **`CONFIRMATION REQUIRED BEFORE SAVING`** banner (nothing saved yet).
4. Click **Confirm & save resolution**.
   - If Hindsight is live: badge shows **`✓ LEARNED`**.
   - If Hindsight is unreachable: badge honestly shows **`⚠ NOT YET LEARNED`** and queues the record for retry.

### 0:50 – 1:00 · Improved Next Brief & Synthesis Disclaimer
1. Point at **What changed (before vs after)**:
   - Confidence shift, exact count deltas, and rank changes computed deterministically by SQLite ledger + Step 4 ranker.
2. Point at **Reflect summaries** tagged **`SYNTHESIS ONLY`**:
   - `"What usually fixes redis_pool_exhaustion on payments-api?"`
   - `"Which runbook step is unreliable?"`
   - *"AI synthesis is explicitly labelled — never mixed up with verified ledger counts."*
