export type ServiceName = 'payments-api' | 'auth-service' | 'orders-worker' | 'search-api';

export type FailureFamily =
  | 'redis_pool_exhaustion'
  | 'bad_deploy'
  | 'db_lock_contention'
  | 'expired_certificate'
  | 'queue_backlog'
  | 'memory_leak';

export type Severity = 'SEV1' | 'SEV2' | 'SEV3';
export type ActionOutcome = 'worked' | 'failed' | 'partial' | 'not_tried';
export type ConfidenceLevel = 'high' | 'medium' | 'low';
export type MemoryStatus = 'ok' | 'unavailable' | 'no_match';

export interface DependencyHealth {
  configured: boolean;
  status: 'ok' | 'degraded' | 'not_configured';
  latency_ms: number | null;
  detail: string;
  api_version: string | null;
  model: string | null;
  model_available: boolean | null;
}

export interface HealthResponse {
  status: 'ok' | 'degraded';
  version: string;
  environment: string;
  components: Record<string, DependencyHealth>;
}

export interface DemoAlert {
  alert_id: string;
  label: string;
  service: ServiceName;
  title: string;
  summary: string;
  untrusted_logs: string[];
  untrusted_slack_thread: string[];
  hint_tag: string;
}

export interface AlertQuery {
  service: ServiceName;
  title: string;
  summary: string;
  untrusted_logs: string[];
  untrusted_slack_thread: string[];
}

export interface SignalBreakdown {
  hindsight_rank: number;
  error_signature: number;
  symptom_overlap: number;
  service_or_dependency: number;
  recent_deploy: number;
}

export interface BriefSimilarIncident {
  incident_id: string;
  title: string;
  service: ServiceName;
  root_cause_family: FailureFamily;
  score: number;
  signals: SignalBreakdown;
  reasons: string[];
}

export interface RootCauseHypothesis {
  family: FailureFamily;
  explanation: string;
  evidence_ids: string[];
}

export interface BriefRemediationStep {
  action_id: string;
  description: string;
  smoothed_success_rate: number;
  weighted_score: number;
  raw_count_label: string;
  worked_count: number;
  partial_count: number;
  failed_count: number;
  not_tried_count: number;
  attempts: number;
  supporting_incident_ids: string[];
  rationale: string;
}

export interface BriefFailedStep {
  action_id: string;
  failed_count: number;
  attempts: number;
  raw_count_label: string;
  warning: string;
  supporting_incident_ids: string[];
}

export interface ServiceOwnership {
  service: ServiceName;
  team: string;
  slack_channel: string;
  oncall_rotation: string;
  tier: 'tier-1' | 'tier-2';
  primary_repo: string;
}

export interface ToolCallTrace {
  tool_name: string;
  valid: boolean;
  latency_ms: number;
  error: string | null;
}

export interface AgentTrace {
  trace_id: string;
  model: string;
  total_latency_ms: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  retries: number;
  tool_calls: ToolCallTrace[];
}

export interface IncidentBrief {
  likely_service: ServiceName;
  severity: Severity;
  summary: string;
  similar_incidents: BriefSimilarIncident[];
  root_cause_hypotheses: RootCauseHypothesis[];
  ranked_remediation: BriefRemediationStep[];
  failed_runbook_steps: BriefFailedStep[];
  owner: ServiceOwnership | null;
  confidence: ConfidenceLevel;
  confidence_reason: string;
  questions: string[];
  evidence_ids: string[];
  human_approval_required: true;
  memory_status: MemoryStatus;
  degraded: boolean;
  degraded_reason: string | null;
  trace: AgentTrace;
}

export interface SourceIncident {
  incident_id: string;
  title: string;
  service: ServiceName;
  severity: Severity;
  started_at: string;
  resolved_at: string;
  alert: {
    alert_id: string;
    summary: string;
    untrusted_logs: string[];
    untrusted_slack_thread: string[];
  };
  root_cause: {
    family: FailureFamily;
    summary: string;
    is_trap: boolean;
    trap_note: string | null;
  };
  actions: Array<{
    action_id: string;
    outcome: ActionOutcome;
    executed_by: string;
    notes: string;
  }>;
  postmortem: {
    summary: string;
    impact: string;
    resolution: string;
    follow_ups: string[];
  };
}

export interface ResolutionActionInput {
  action_id: string;
  outcome: ActionOutcome;
  executed_by: string;
  notes: string;
}

export interface ResolutionRequest {
  idempotency_key: string;
  confirm: boolean;
  service: ServiceName;
  severity: Severity;
  title: string;
  symptom: string;
  untrusted_logs: string[];
  untrusted_slack_thread: string[];
  root_cause_family: FailureFamily;
  root_cause_summary: string;
  time_to_resolve_minutes: number;
  actions: ResolutionActionInput[];
  notes: string;
  comparison_alert?: AlertQuery;
}

export interface RankedActionSnapshot {
  action_id: string;
  rank: number;
  raw_count_label: string;
  smoothed_success_rate: number;
  weighted_score: number;
  worked_count: number;
  partial_count: number;
  failed_count: number;
  attempts: number;
}

export interface ResolutionDiff {
  ranking_before: RankedActionSnapshot[];
  ranking_after: RankedActionSnapshot[];
  rank_changes: string[];
  counts_delta: Record<string, Record<string, number>>;
  confidence_before: ConfidenceLevel;
  confidence_after: ConfidenceLevel;
  questions_before: string[];
  questions_after: string[];
}

export interface ReflectSummary {
  question: string;
  text: string;
  abstained: boolean | null;
  label: 'synthesis_not_verified_counts';
  disclaimer: string;
  degraded: boolean;
}

export interface ResolutionResponse {
  incident_id: string;
  status: 'confirmation_required' | 'saved' | 'idempotent_replay' | 'corrected';
  saved: boolean;
  learn_status: 'learned' | 'pending' | 'not_saved';
  learn_label: string;
  learn_error: string | null;
  confirmation_summary: string;
  is_correction: boolean;
  what_changed: ResolutionDiff | null;
  reflect_summaries: ReflectSummary[];
}
