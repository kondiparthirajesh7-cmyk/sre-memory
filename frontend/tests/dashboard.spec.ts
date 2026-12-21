import { expect, test } from '@playwright/test';

const MOCK_HEALTH = {
  status: 'degraded',
  version: '0.1.0',
  environment: 'dev',
  components: {
    hindsight: {
      configured: true,
      status: 'ok',
      latency_ms: 15,
      detail: 'Connected',
      api_version: '1.3.3',
      model: null,
      model_available: null,
    },
    groq: {
      configured: false,
      status: 'not_configured',
      latency_ms: null,
      detail: 'GROQ_API_KEY missing',
      api_version: null,
      model: 'openai/gpt-oss-120b',
      model_available: null,
    },
  },
};

const MOCK_DEMOS = [
  {
    alert_id: 'EVAL-2001',
    label: 'Redis 5xx post-deploy',
    service: 'payments-api',
    title: 'Post-deploy 5xx spike with Redis pool timeouts',
    summary: 'payments-api 5xx jumped to 24% after deploy v4.19.0 with Redis pool exhaustion.',
    untrusted_logs: ['ERROR redis.pool: TimeoutError pool exhausted 256/256 waiting=33'],
    untrusted_slack_thread: ['@maya: pool saturated right after deploy'],
    hint_tag: 'matches INC-1042',
  },
];

const MOCK_SOURCE_INC_1042 = {
  incident_id: 'INC-1042',
  title: '5xx spike after deploy v4.18.0 (Redis pool exhaustion)',
  service: 'payments-api',
  severity: 'SEV1',
  started_at: '2026-12-07T13:02:00Z',
  resolved_at: '2026-12-07T13:30:00Z',
  alert: {
    alert_id: 'ALT-INC-1042',
    summary: 'payments-api 5xx spiked after v4.18.0',
    untrusted_logs: ['ERROR redis.pool: ConnectionPool exhausted max_connections=128 waiting=41'],
    untrusted_slack_thread: ['@maya: restart failed'],
  },
  root_cause: {
    family: 'redis_pool_exhaustion',
    summary: 'Retry loop in v4.18.0 exhausted Redis connection pool.',
    is_trap: false,
    trap_note: null,
  },
  actions: [
    {
      action_id: 'rollback_deploy',
      outcome: 'worked',
      executed_by: 'oncall-maya',
      notes: 'Rolled back cleanly.',
    },
  ],
  postmortem: {
    summary: 'Retry loop exhausted Redis pool.',
    impact: '29% failure rate for 33m.',
    resolution: 'Rolled back v4.18.0 and raised Redis pool.',
    follow_ups: ['Block nested retries'],
  },
};

function makeBrief(useMemory: boolean, answers: string[]) {
  if (!useMemory) {
    return {
      likely_service: 'payments-api',
      severity: 'SEV1',
      summary: 'No similar incident found (memory disabled baseline).',
      similar_incidents: [],
      root_cause_hypotheses: [],
      ranked_remediation: [],
      failed_runbook_steps: [],
      owner: {
        service: 'payments-api',
        team: 'Team Payments',
        slack_channel: '#payments-oncall',
        oncall_rotation: 'payments-primary',
        tier: 'tier-1',
        primary_repo: 'acme/payments-api',
      },
      confidence: 'low',
      confidence_reason: 'No historical memory queried.',
      questions: ['Check deploy history manually.'],
      evidence_ids: [],
      human_approval_required: true,
      memory_status: 'no_match',
      degraded: true,
      degraded_reason: 'Baseline without memory.',
      trace: {
        trace_id: 'trace-no-mem',
        model: 'openai/gpt-oss-120b',
        total_latency_ms: 4.2,
        prompt_tokens: 0,
        completion_tokens: 0,
        total_tokens: 0,
        retries: 0,
        tool_calls: [],
      },
    };
  }
  return {
    likely_service: 'payments-api',
    severity: 'SEV1',
    summary:
      answers.length > 0
        ? `Re-ranked with clarification: ${answers.join('; ')}`
        : 'Matches INC-1042 Redis pool exhaustion after deploy.',
    similar_incidents: [
      {
        incident_id: 'INC-1042',
        title: '5xx spike after deploy v4.18.0 (Redis pool exhaustion)',
        service: 'payments-api',
        root_cause_family: 'redis_pool_exhaustion',
        score: answers.length > 0 ? 0.91 : 0.84,
        signals: {
          hindsight_rank: 1.0,
          error_signature: 0.75,
          symptom_overlap: 0.65,
          service_or_dependency: 1.0,
          recent_deploy: 1.0,
        },
        reasons: ['service match: same service (payments-api)'],
      },
    ],
    root_cause_hypotheses: [
      {
        family: 'redis_pool_exhaustion',
        explanation: 'Retry loop exhausted Redis connection pool.',
        evidence_ids: ['INC-1042'],
      },
    ],
    ranked_remediation: [
      {
        action_id: 'rollback_deploy',
        description: 'Roll back service to previous known-good release.',
        smoothed_success_rate: 0.8,
        weighted_score: 0.78,
        raw_count_label: 'worked 3 of 3',
        worked_count: 3,
        partial_count: 0,
        failed_count: 0,
        not_tried_count: 0,
        attempts: 3,
        supporting_incident_ids: ['INC-1042'],
        rationale: 'Consistent success on post-deploy regressions.',
      },
      {
        action_id: 'restart_pods',
        description: 'Perform a rolling restart of affected service pods.',
        smoothed_success_rate: 0.4,
        weighted_score: 0.41,
        raw_count_label: 'worked 1 of 3',
        worked_count: 1,
        partial_count: 0,
        failed_count: 2,
        not_tried_count: 0,
        attempts: 3,
        supporting_incident_ids: ['INC-1042'],
        rationale: 'Often regressed quickly.',
      },
    ],
    failed_runbook_steps: [
      {
        action_id: 'restart_pods',
        failed_count: 2,
        attempts: 3,
        raw_count_label: 'worked 1 of 3',
        warning: 'Failed 2 of 3 times in payments-api Redis incidents.',
        supporting_incident_ids: ['INC-1042'],
      },
    ],
    owner: {
      service: 'payments-api',
      team: 'Team Payments',
      slack_channel: '#payments-oncall',
      oncall_rotation: 'payments-primary',
      tier: 'tier-1',
      primary_repo: 'acme/payments-api',
    },
    confidence: answers.length > 0 ? 'high' : 'low',
    confidence_reason:
      answers.length > 0
        ? 'High confidence after clarification.'
        : 'Needs confirmation on Redis pool wait queue.',
    questions: ['Are Redis wait queues climbing right now?'],
    evidence_ids: ['INC-1042'],
    human_approval_required: true,
    memory_status: 'ok',
    degraded: false,
    degraded_reason: null,
    trace: {
      trace_id: 'trace-with-mem',
      model: 'openai/gpt-oss-120b',
      total_latency_ms: 19.5,
      prompt_tokens: 120,
      completion_tokens: 60,
      total_tokens: 180,
      retries: 0,
      tool_calls: [],
    },
  };
}

test('full 2 a.m. incident response loop', async ({ page }) => {
  await page.route('**/health', async (route) => {
    await route.fulfill({ status: 503, contentType: 'application/json', body: JSON.stringify(MOCK_HEALTH) });
  });
  await page.route('**/api/demo-alerts', async (route) => {
    await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(MOCK_DEMOS) });
  });
  await page.route('**/api/actions', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        rollback_deploy: 'Roll back service to previous known-good release.',
        restart_pods: 'Perform a rolling restart of affected service pods.',
      }),
    });
  });
  await page.route('**/api/incidents/INC-1042', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(MOCK_SOURCE_INC_1042),
    });
  });
  await page.route('**/api/incidents/analyze', async (route) => {
    const body = route.request().postDataJSON() as { use_memory: boolean; answers: string[] };
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(makeBrief(body.use_memory, body.answers)),
    });
  });
  await page.route('**/incidents/EVAL-2001/resolution', async (route) => {
    const body = route.request().postDataJSON() as { confirm: boolean };
    if (!body.confirm) {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          incident_id: 'EVAL-2001',
          status: 'confirmation_required',
          saved: false,
          learn_status: 'not_saved',
          learn_label: 'awaiting confirmation',
          learn_error: null,
          confirmation_summary: '[NEW RESOLUTION] EVAL-2001 on payments-api (SEV1): rollback_deploy=worked.',
          is_correction: false,
          what_changed: null,
          reflect_summaries: [],
        }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        incident_id: 'EVAL-2001',
        status: 'saved',
        saved: true,
        learn_status: 'pending',
        learn_label: 'not yet learned',
        learn_error: 'Hindsight timeout',
        confirmation_summary: 'Saved.',
        is_correction: false,
        what_changed: {
          ranking_before: [],
          ranking_after: [],
          rank_changes: ['rollback_deploy: #1 -> #1 (worked 3 of 3 -> worked 4 of 4)'],
          counts_delta: { rollback_deploy: { worked: 1, partial: 0, failed: 0, attempts: 1 } },
          confidence_before: 'low',
          confidence_after: 'high',
          questions_before: ['Are Redis wait queues climbing right now?'],
          questions_after: [],
        },
        reflect_summaries: [
          {
            question: 'What usually fixes redis_pool_exhaustion on payments-api?',
            text: 'Rolling back and increasing Redis pool usually resolves it.',
            abstained: false,
            label: 'synthesis_not_verified_counts',
            disclaimer: 'Synthesis from Hindsight reflect — NOT verified ledger counts.',
            degraded: false,
          },
        ],
      }),
    });
  });

  await page.goto('/');
  await expect(page.getByText('HINDSIGHT: OK')).toBeVisible();
  await expect(page.getByText('GROQ: NOT CONFIGURED')).toBeVisible();
  await expect(page.getByText('Select an alert from the inbox')).toBeVisible();

  // Select one-click demo alert
  await page.getByRole('button', { name: /EVAL-2001/i }).click();
  await expect(page.getByText('CONFIDENCE: LOW')).toBeVisible();
  await expect(page.getByText('worked 3 of 3').first()).toBeVisible();
  await expect(page.getByText('worked 1 of 3').first()).toBeVisible();
  await expect(page.getByText('Team Payments')).toBeVisible();

  // Expand evidence card via keyboard
  const evidenceBtn = page.getByRole('button', { name: /INC-1042/i });
  await evidenceBtn.focus();
  await page.keyboard.press('Enter');
  await expect(page.getByText('Similarity breakdown')).toBeVisible();
  await expect(page.getByText(/UNTRUSTED LOGS/i)).toBeVisible();

  // Answer clarifying question -> re-rank
  await page.getByPlaceholder(/Answer a question/i).fill('Redis pool exhausted waiting=33');
  await page.getByRole('button', { name: 'Re-rank brief' }).click();
  await expect(page.getByText('CONFIDENCE: HIGH')).toBeVisible();

  // Side-by-side comparison toggle
  await page.getByRole('button', { name: 'Side-by-side' }).click();
  await expect(page.getByRole('heading', { name: 'Without memory (baseline)' })).toBeVisible();
  await expect(
    page.getByRole('heading', { name: 'With memory (Hindsight + ledger)' }),
  ).toBeVisible();

  // Record resolution: preview -> confirm -> 'NOT YET LEARNED' + diff + synthesis label
  await page.getByLabel('Root cause summary').fill('Retry loop exhausted Redis pool');
  await page.getByLabel('Resolution notes').fill('Human rolled back v4.19.0.');
  await page.getByRole('button', { name: 'Preview confirmation summary' }).click();
  await expect(page.getByText('CONFIRMATION REQUIRED BEFORE SAVING')).toBeVisible();
  await page.getByRole('button', { name: 'Confirm & save resolution' }).click();
  await expect(page.getByText('NOT YET LEARNED').first()).toBeVisible();
  await expect(page.getByText(/worked 3 of 3 -> worked 4 of 4/)).toBeVisible();
  await expect(page.getByText('SYNTHESIS ONLY')).toBeVisible();
});
