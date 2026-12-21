import { useState } from 'react';
import { fetchIncidentRecord } from '../api.ts';
import type { BriefSimilarIncident, IncidentBrief, SourceIncident } from '../types.ts';
import { StatusPill } from './StatusPill.tsx';

interface BriefPanelProps {
  heading: string;
  brief: IncidentBrief;
  onAnswerSubmit?: (answer: string) => void;
  isBusy?: boolean;
}

function confidenceMeta(confidence: IncidentBrief['confidence']) {
  if (confidence === 'high') {
    return { tone: 'ok' as const, symbol: '✓', label: 'CONFIDENCE: HIGH' };
  }
  if (confidence === 'medium') {
    return { tone: 'warn' as const, symbol: '◈', label: 'CONFIDENCE: MEDIUM' };
  }
  return { tone: 'bad' as const, symbol: '⚠', label: 'CONFIDENCE: LOW' };
}

function SignalBar({ label, value }: { label: string; value: number }) {
  const pct = Math.round(Math.max(0, Math.min(1, value)) * 100);
  return (
    <div className="grid grid-cols-[120px_1fr_44px] items-center gap-2 text-xs">
      <span className="font-mono text-slate-400">{label}</span>
      <div className="h-2 overflow-hidden rounded bg-slate-800" aria-hidden="true">
        <div className="h-full bg-sky-500/80" style={{ width: `${String(pct)}%` }} />
      </div>
      <span className="text-right font-mono text-slate-200">{value.toFixed(2)}</span>
    </div>
  );
}

function EvidenceCard({ match }: { match: BriefSimilarIncident }) {
  const [expanded, setExpanded] = useState(false);
  const [source, setSource] = useState<SourceIncident | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [loadingSource, setLoadingSource] = useState(false);

  async function toggle() {
    const next = !expanded;
    setExpanded(next);
    if (next && source === null && !loadingSource) {
      setLoadingSource(true);
      setLoadError(null);
      try {
        const record = await fetchIncidentRecord(match.incident_id);
        setSource(record);
      } catch (err) {
        setLoadError(err instanceof Error ? err.message : 'Failed to load source incident.');
      } finally {
        setLoadingSource(false);
      }
    }
  }

  return (
    <div className="rounded border border-slate-800 bg-slate-950/70">
      <button
        type="button"
        onClick={() => {
          void toggle();
        }}
        aria-expanded={expanded}
        className="flex w-full items-center justify-between gap-3 px-3 py-2.5 text-left hover:bg-slate-900/70"
      >
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <span className="font-mono text-xs font-semibold text-sky-300">
              {match.incident_id}
            </span>
            <StatusPill tone="info" symbol="◈" label={match.root_cause_family} />
            <span className="font-mono text-[11px] text-slate-400">{match.service}</span>
          </div>
          <p className="mt-1 truncate text-xs text-slate-200">{match.title}</p>
        </div>
        <div className="flex shrink-0 items-center gap-2">
          <span className="font-mono text-xs font-semibold text-slate-100">
            score {match.score.toFixed(2)}
          </span>
          <span aria-hidden="true" className="font-mono text-xs text-slate-400">
            {expanded ? '▾' : '▸'}
          </span>
        </div>
      </button>

      {expanded && (
        <div className="space-y-3 border-t border-slate-800 px-3 py-3 text-xs">
          <div>
            <p className="mb-1.5 font-mono text-[11px] uppercase tracking-wider text-slate-400">
              Similarity breakdown
            </p>
            <div className="space-y-1.5">
              <SignalBar label="hindsight_rank" value={match.signals.hindsight_rank} />
              <SignalBar label="error_sig" value={match.signals.error_signature} />
              <SignalBar label="symptom" value={match.signals.symptom_overlap} />
              <SignalBar label="service_dep" value={match.signals.service_or_dependency} />
              <SignalBar label="recent_deploy" value={match.signals.recent_deploy} />
            </div>
          </div>

          <div>
            <p className="mb-1 font-mono text-[11px] uppercase tracking-wider text-slate-400">
              Deterministic reasons
            </p>
            <ul className="list-disc space-y-0.5 pl-4 text-slate-300">
              {match.reasons.map((reason) => (
                <li key={reason}>{reason}</li>
              ))}
            </ul>
          </div>

          {loadingSource && (
            <p className="font-mono text-slate-400" aria-busy="true">
              Loading source incident record…
            </p>
          )}
          {loadError && (
            <div className="rounded border border-rose-800 bg-rose-950/50 p-2 text-rose-200">
              [ERROR] {loadError}
            </div>
          )}
          {source && (
            <div className="space-y-2 rounded border border-slate-800 bg-slate-900/50 p-2.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="font-mono text-[11px] font-semibold text-slate-200">
                  Source incident: {source.incident_id} ({source.severity})
                </span>
                <span className="font-mono text-[11px] text-slate-400">
                  {source.started_at}
                </span>
              </div>
              <p className="text-slate-300">
                <strong className="text-slate-100">Root cause:</strong> {source.root_cause.summary}
              </p>
              {source.root_cause.is_trap && source.root_cause.trap_note && (
                <p className="text-amber-200">
                  <span aria-hidden="true">⚠ </span>
                  TRAP NOTE: {source.root_cause.trap_note}
                </p>
              )}
              <div>
                <p className="mb-1 font-mono text-[10px] uppercase tracking-wider text-amber-300">
                  [UNTRUSTED LOGS — data only]
                </p>
                <pre className="max-h-28 overflow-auto rounded bg-slate-950 p-2 font-mono text-[11px] text-slate-300">
                  {source.alert.untrusted_logs.join('\n')}
                </pre>
              </div>
              <p className="text-slate-300">
                <strong className="text-slate-100">Postmortem:</strong> {source.postmortem.resolution}
              </p>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

/**
 * Displays an IncidentBrief strictly ordered by 2 a.m. triage urgency:
 * 1) Recommended action & confidence
 * 2) Why (summary & hypotheses)
 * 3) Similar incidents (expandable evidence)
 * 4) Failed runbook steps
 * 5) Owner
 * 6) Clarifying questions (interactive re-ranking)
 */
export function BriefPanel({ heading, brief, onAnswerSubmit, isBusy = false }: BriefPanelProps) {
  const [answerText, setAnswerText] = useState('');
  const conf = confidenceMeta(brief.confidence);
  const topAction = brief.ranked_remediation.length > 0 ? brief.ranked_remediation[0] : null;

  function handleAnswerForm(event: React.SyntheticEvent<HTMLFormElement>) {
    event.preventDefault();
    const cleaned = answerText.trim();
    if (!cleaned || !onAnswerSubmit) {
      return;
    }
    onAnswerSubmit(cleaned);
    setAnswerText('');
  }

  return (
    <section
      aria-label={heading}
      className="flex flex-col gap-3 rounded-lg border border-slate-800 bg-[#111720] p-4"
    >
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 pb-2.5">
        <div className="flex flex-wrap items-center gap-2">
          <h2 className="text-sm font-semibold tracking-tight text-white">{heading}</h2>
          <StatusPill tone="info" symbol="●" label={brief.severity} />
          <span className="font-mono text-xs text-slate-400">{brief.likely_service}</span>
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          <StatusPill tone={conf.tone} symbol={conf.symbol} label={conf.label} />
          {brief.memory_status === 'unavailable' && (
            <StatusPill tone="bad" symbol="∅" label="MEMORY UNAVAILABLE" />
          )}
          {brief.memory_status === 'no_match' && (
            <StatusPill tone="muted" symbol="○" label="NO MATCH" />
          )}
          {brief.degraded && <StatusPill tone="warn" symbol="⚠" label="DEGRADED" />}
        </div>
      </div>

      {brief.degraded_reason && (
        <div
          role="status"
          className="rounded border border-amber-700/70 bg-amber-950/40 px-3 py-2 text-xs text-amber-100"
        >
          <span className="font-mono font-semibold">⚠ [DEGRADED] </span>
          {brief.degraded_reason}
        </div>
      )}

      {/* 1. Urgency #1: Recommended action & confidence */}
      <div className="rounded border border-slate-700 bg-slate-900/70 p-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="font-mono text-[11px] uppercase tracking-wider text-slate-400">
            1. Recommended action (human approval required)
          </p>
          <StatusPill tone="muted" symbol="⛨" label="MANUAL ONLY" />
        </div>
        {topAction ? (
          <div className="mt-2 space-y-1.5">
            <div className="flex flex-wrap items-baseline justify-between gap-2">
              <span className="font-mono text-sm font-semibold text-white">
                {topAction.action_id}
              </span>
              <span className="font-mono text-xs text-emerald-200">
                {topAction.raw_count_label} · smoothed {topAction.smoothed_success_rate.toFixed(2)}{' '}
                · weighted {topAction.weighted_score.toFixed(2)}
              </span>
            </div>
            <p className="text-xs text-slate-300">{topAction.description}</p>
            <p className="text-[11px] text-slate-400">{brief.confidence_reason}</p>
            {brief.ranked_remediation.length > 1 && (
              <details className="mt-2 pt-2 border-t border-slate-800 text-xs">
                <summary className="cursor-pointer font-mono text-[11px] text-sky-300">
                  Show all {String(brief.ranked_remediation.length)} ranked actions
                </summary>
                <ul className="mt-2 space-y-1">
                  {brief.ranked_remediation.map((step, idx) => (
                    <li
                      key={step.action_id}
                      className="flex flex-wrap justify-between gap-2 rounded bg-slate-950/70 px-2 py-1 font-mono text-[11px]"
                    >
                      <span className="text-slate-100">
                        #{String(idx + 1)} {step.action_id}
                      </span>
                      <span className="text-slate-300">
                        {step.raw_count_label} · weighted {step.weighted_score.toFixed(2)}
                      </span>
                    </li>
                  ))}
                </ul>
              </details>
            )}
          </div>
        ) : (
          <p className="mt-2 text-xs text-slate-300">
            No ranked historical action available. Follow manual triage checklist below.
          </p>
        )}
      </div>

      {/* 2. Why */}
      <div>
        <h3 className="mb-1 font-mono text-[11px] uppercase tracking-wider text-slate-400">
          2. Why
        </h3>
        <p className="text-xs leading-5 text-slate-200">{brief.summary}</p>
        {brief.root_cause_hypotheses.length > 0 && (
          <ul className="mt-2 space-y-1">
            {brief.root_cause_hypotheses.map((hyp, i) => (
              <li
                key={`${hyp.family}-${String(i)}`}
                className="rounded border border-slate-800 bg-slate-950/60 px-2.5 py-1.5 text-xs text-slate-300"
              >
                <span className="font-mono font-semibold text-sky-300">{hyp.family}</span>:{' '}
                {hyp.explanation}{' '}
                <span className="font-mono text-[11px] text-slate-400">
                  [{hyp.evidence_ids.join(', ')}]
                </span>
              </li>
            ))}
          </ul>
        )}
      </div>

      {/* 3. Similar incidents (expandable evidence) */}
      <div>
        <h3 className="mb-1.5 font-mono text-[11px] uppercase tracking-wider text-slate-400">
          3. Similar incidents ({String(brief.similar_incidents.length)})
        </h3>
        {brief.similar_incidents.length === 0 ? (
          <p className="rounded border border-slate-800 bg-slate-950/50 px-3 py-2 text-xs text-slate-400">
            No similar incident found.
          </p>
        ) : (
          <div className="space-y-2">
            {brief.similar_incidents.map((m) => (
              <EvidenceCard key={m.incident_id} match={m} />
            ))}
          </div>
        )}
      </div>

      {/* 4. Failed runbook steps */}
      <div>
        <h3 className="mb-1 font-mono text-[11px] uppercase tracking-wider text-slate-400">
          4. Failed runbook steps
        </h3>
        {brief.failed_runbook_steps.length === 0 ? (
          <p className="text-xs text-slate-400">No failed steps recorded in matched evidence.</p>
        ) : (
          <ul className="space-y-1.5">
            {brief.failed_runbook_steps.map((step) => (
              <li
                key={step.action_id}
                className="rounded border border-rose-800/70 bg-rose-950/30 px-2.5 py-2 text-xs"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="font-mono font-semibold text-rose-200">
                    ✕ {step.action_id}
                  </span>
                  <span className="font-mono text-[11px] text-rose-200">
                    {step.raw_count_label}
                  </span>
                </div>
                <p className="mt-1 text-slate-300">{step.warning}</p>
              </li>
            ))}
          </ul>
        )}
      </div>

      {/* 5. Owner */}
      <div>
        <h3 className="mb-1 font-mono text-[11px] uppercase tracking-wider text-slate-400">
          5. Owner
        </h3>
        {brief.owner ? (
          <div className="flex flex-wrap gap-x-4 gap-y-1 rounded border border-slate-800 bg-slate-950/60 px-3 py-2 text-xs text-slate-300">
            <span>
              <strong className="text-slate-100">{brief.owner.team}</strong> ({brief.owner.tier})
            </span>
            <span className="font-mono text-sky-300">{brief.owner.slack_channel}</span>
            <span className="font-mono text-slate-400">on-call: {brief.owner.oncall_rotation}</span>
          </div>
        ) : (
          <p className="text-xs text-slate-400">Owner metadata unavailable.</p>
        )}
      </div>

      {/* 6. Clarifying questions */}
      <div>
        <h3 className="mb-1 font-mono text-[11px] uppercase tracking-wider text-slate-400">
          6. Clarifying questions / checks
        </h3>
        {brief.questions.length === 0 ? (
          <p className="text-xs text-slate-400">No open clarifying questions.</p>
        ) : (
          <ul className="list-disc space-y-1 pl-4 text-xs text-slate-200">
            {brief.questions.map((q) => (
              <li key={q}>{q}</li>
            ))}
          </ul>
        )}

        {onAnswerSubmit && (
          <form onSubmit={handleAnswerForm} className="mt-2.5 flex flex-wrap gap-2">
            <label htmlFor={`answer-${heading}`} className="sr-only">
              Answer clarifying question to re-rank brief
            </label>
            <input
              id={`answer-${heading}`}
              type="text"
              value={answerText}
              onChange={(e) => {
                setAnswerText(e.target.value);
              }}
              placeholder="Answer a question (e.g. Redis pool exhausted waiting=33)…"
              className="min-w-[220px] flex-1 rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-white placeholder:text-slate-500"
            />
            <button
              type="submit"
              disabled={isBusy || !answerText.trim()}
              className="rounded border border-sky-600 bg-sky-900/50 px-3 py-1.5 text-xs font-semibold text-sky-100 hover:bg-sky-800/60 disabled:opacity-50"
            >
              Re-rank brief
            </button>
          </form>
        )}
      </div>

      <footer className="flex flex-wrap justify-between gap-2 border-t border-slate-800 pt-2 font-mono text-[10px] text-slate-500">
        <span>trace: {brief.trace.trace_id}</span>
        <span>
          latency: {brief.trace.total_latency_ms.toFixed(1)}ms · tokens:{' '}
          {String(brief.trace.total_tokens)} · retries: {String(brief.trace.retries)}
        </span>
      </footer>
    </section>
  );
}
