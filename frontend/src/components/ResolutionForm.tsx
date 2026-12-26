import { useState } from 'react';
import { submitResolution } from '../api.ts';
import type {
  ActionOutcome,
  AlertQuery,
  FailureFamily,
  ResolutionActionInput,
  ResolutionResponse,
  Severity,
} from '../types.ts';
import { StatusPill } from './StatusPill.tsx';

interface ResolutionFormProps {
  incidentId: string;
  alert: AlertQuery;
  actionsCatalogue: Record<string, string>;
  onResolved: (res: ResolutionResponse) => void;
}

const FAILURE_FAMILIES: FailureFamily[] = [
  'redis_pool_exhaustion',
  'bad_deploy',
  'db_lock_contention',
  'expired_certificate',
  'queue_backlog',
  'memory_leak',
];

const OUTCOMES: ActionOutcome[] = ['worked', 'failed', 'partial', 'not_tried'];

/**
 * A fresh key per save. Reusing one key with a different payload is a 409, which used to
 * make a correction impossible without reloading the page.
 */
function newIdempotencyKey(incidentId: string): string {
  return `res-${incidentId}-${String(Date.now())}-${Math.random().toString(36).slice(2, 10)}`;
}

export function ResolutionForm({
  incidentId,
  alert,
  actionsCatalogue,
  onResolved,
}: ResolutionFormProps) {
  const actionIds = Object.keys(actionsCatalogue);
  const [rootCauseFamily, setRootCauseFamily] = useState<FailureFamily>('redis_pool_exhaustion');
  const [rootCauseSummary, setRootCauseSummary] = useState('');
  const [severity, setSeverity] = useState<Severity>('SEV1');
  const [timeToResolve, setTimeToResolve] = useState('20');
  const [notes, setNotes] = useState('');
  const [executedBy, setExecutedBy] = useState('oncall-engineer');
  const [actions, setActions] = useState<ResolutionActionInput[]>([
    {
      action_id: actionIds[0] ?? 'rollback_deploy',
      outcome: 'worked',
      executed_by: 'oncall-engineer',
      notes: 'Executed manually after approval.',
    },
  ]);
  const [idempotencyKey, setIdempotencyKey] = useState(() => newIdempotencyKey(incidentId));
  const [preview, setPreview] = useState<ResolutionResponse | null>(null);
  const [result, setResult] = useState<ResolutionResponse | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  function buildPayload(confirm: boolean) {
    return {
      idempotency_key: idempotencyKey,
      confirm,
      service: alert.service,
      severity,
      title: alert.title,
      symptom: alert.summary,
      untrusted_logs: alert.untrusted_logs,
      untrusted_slack_thread: alert.untrusted_slack_thread,
      root_cause_family: rootCauseFamily,
      root_cause_summary: rootCauseSummary.trim(),
      time_to_resolve_minutes: Math.max(1, Number.parseInt(timeToResolve, 10) || 1),
      actions: actions.map((a) => ({ ...a, executed_by: executedBy.trim() || 'oncall-engineer' })),
      notes: notes.trim(),
      comparison_alert: alert,
    };
  }

  async function handlePreview(event: React.SyntheticEvent<HTMLFormElement>) {
    event.preventDefault();
    setSubmitting(true);
    setError(null);
    setResult(null);
    try {
      const resp = await submitResolution(incidentId, buildPayload(false));
      setPreview(resp);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to preview resolution.');
    } finally {
      setSubmitting(false);
    }
  }

  async function handleConfirmSave() {
    setSubmitting(true);
    setError(null);
    try {
      const resp = await submitResolution(incidentId, buildPayload(true));
      setResult(resp);
      setPreview(null);
      // Rotate the key so the next save of this incident is a correction, not a 409.
      setIdempotencyKey(newIdempotencyKey(incidentId));
      onResolved(resp);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to save resolution.');
    } finally {
      setSubmitting(false);
    }
  }

  function updateAction(idx: number, patch: Partial<ResolutionActionInput>) {
    setActions((prev) => prev.map((item, i) => (i === idx ? { ...item, ...patch } : item)));
  }

  function addAction() {
    setActions((prev) => [
      ...prev,
      {
        action_id: actionIds[1] ?? 'increase_redis_pool',
        outcome: 'failed',
        executed_by: executedBy,
        notes: 'Attempted during triage.',
      },
    ]);
  }

  return (
    <section
      aria-label="Record incident resolution"
      className="rounded-lg border border-slate-800 bg-[#111720] p-4"
    >
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 pb-2">
        <h2 className="text-sm font-semibold text-white">Record resolution ({incidentId})</h2>
        <StatusPill tone="muted" symbol="⛨" label="HUMAN-VERIFIED OUTCOME" />
      </div>

      <form
        onSubmit={(e) => {
          void handlePreview(e);
        }}
        className="space-y-3 text-xs"
      >
        <div className="grid gap-3 md:grid-cols-3">
          <div>
            <label htmlFor="res-family" className="mb-1 block font-mono text-[11px] text-slate-400">
              Root cause family
            </label>
            <select
              id="res-family"
              value={rootCauseFamily}
              onChange={(e) => {
                setRootCauseFamily(e.target.value as FailureFamily);
              }}
              className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1.5 text-white"
            >
              {FAILURE_FAMILIES.map((fam) => (
                <option key={fam} value={fam}>
                  {fam}
                </option>
              ))}
            </select>
          </div>
          <div>
            <label htmlFor="res-sev" className="mb-1 block font-mono text-[11px] text-slate-400">
              Severity
            </label>
            <select
              id="res-sev"
              value={severity}
              onChange={(e) => {
                setSeverity(e.target.value as Severity);
              }}
              className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1.5 text-white"
            >
              <option value="SEV1">SEV1</option>
              <option value="SEV2">SEV2</option>
              <option value="SEV3">SEV3</option>
            </select>
          </div>
          <div>
            <label htmlFor="res-ttr" className="mb-1 block font-mono text-[11px] text-slate-400">
              Time to resolve (min)
            </label>
            <input
              id="res-ttr"
              type="number"
              min={1}
              required
              value={timeToResolve}
              onChange={(e) => {
                setTimeToResolve(e.target.value);
              }}
              className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1.5 text-white"
            />
          </div>
        </div>

        <div className="grid gap-3 md:grid-cols-2">
          <div>
            <label htmlFor="res-cause" className="mb-1 block font-mono text-[11px] text-slate-400">
              Root cause summary
            </label>
            <input
              id="res-cause"
              type="text"
              required
              value={rootCauseSummary}
              onChange={(e) => {
                setRootCauseSummary(e.target.value);
              }}
              placeholder="e.g. Deploy retry loop exhausted Redis pool"
              className="w-full rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-white"
            />
          </div>
          <div>
            <label htmlFor="res-actor" className="mb-1 block font-mono text-[11px] text-slate-400">
              Engineer handle
            </label>
            <input
              id="res-actor"
              type="text"
              required
              value={executedBy}
              onChange={(e) => {
                setExecutedBy(e.target.value);
              }}
              className="w-full rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-white"
            />
          </div>
        </div>

        <div className="space-y-2">
          <div className="flex items-center justify-between">
            <span className="font-mono text-[11px] uppercase tracking-wider text-slate-400">
              Actions tried
            </span>
            <button
              type="button"
              onClick={addAction}
              className="rounded border border-slate-700 px-2 py-1 text-[11px] text-sky-300 hover:bg-slate-800"
            >
              + Add action
            </button>
          </div>
          {actions.map((act, idx) => (
            <div
              key={`${String(idx)}-${act.action_id}`}
              className="grid gap-2 rounded border border-slate-800 bg-slate-950/60 p-2 md:grid-cols-[1fr_130px_1fr]"
            >
              <select
                aria-label={`Action ${String(idx + 1)}`}
                value={act.action_id}
                onChange={(e) => {
                  updateAction(idx, { action_id: e.target.value });
                }}
                className="rounded border border-slate-700 bg-slate-900 px-2 py-1 text-white"
              >
                {(actionIds.length > 0 ? actionIds : ['rollback_deploy', 'restart_pods']).map(
                  (id) => (
                    <option key={id} value={id}>
                      {id}
                    </option>
                  ),
                )}
              </select>
              <select
                aria-label={`Outcome ${String(idx + 1)}`}
                value={act.outcome}
                onChange={(e) => {
                  updateAction(idx, { outcome: e.target.value as ActionOutcome });
                }}
                className="rounded border border-slate-700 bg-slate-900 px-2 py-1 text-white"
              >
                {OUTCOMES.map((out) => (
                  <option key={out} value={out}>
                    {out}
                  </option>
                ))}
              </select>
              <input
                aria-label={`Notes for action ${String(idx + 1)}`}
                type="text"
                required
                value={act.notes}
                onChange={(e) => {
                  updateAction(idx, { notes: e.target.value });
                }}
                className="rounded border border-slate-700 bg-slate-900 px-2 py-1 text-white"
              />
            </div>
          ))}
        </div>

        <div>
          <label htmlFor="res-notes" className="mb-1 block font-mono text-[11px] text-slate-400">
            Resolution notes
          </label>
          <textarea
            id="res-notes"
            required
            rows={2}
            value={notes}
            onChange={(e) => {
              setNotes(e.target.value);
            }}
            placeholder="What stabilized the service and what should change next?"
            className="w-full rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-white"
          />
        </div>

        <button
          type="submit"
          disabled={submitting || !rootCauseSummary.trim() || !notes.trim()}
          className="rounded border border-sky-600 bg-sky-900/50 px-3 py-1.5 font-semibold text-sky-100 hover:bg-sky-800/60 disabled:opacity-50"
        >
          Preview confirmation summary
        </button>
      </form>

      {error && (
        <div
          role="alert"
          className="mt-3 rounded border border-rose-700 bg-rose-950/40 px-3 py-2 text-xs text-rose-200"
        >
          [ERROR] {error}
        </div>
      )}

      {preview && (
        <div
          role="region"
          aria-label="Confirmation summary"
          className="mt-3 space-y-2 rounded border border-amber-600/80 bg-amber-950/30 p-3 text-xs"
        >
          <p className="font-mono font-semibold text-amber-200">
            ⚠ CONFIRMATION REQUIRED BEFORE SAVING
          </p>
          <p className="text-slate-200">{preview.confirmation_summary}</p>
          <div className="flex gap-2">
            <button
              type="button"
              disabled={submitting}
              onClick={() => {
                void handleConfirmSave();
              }}
              className="rounded border border-emerald-600 bg-emerald-900/60 px-3 py-1.5 font-semibold text-emerald-100 hover:bg-emerald-800/70"
            >
              Confirm & save resolution
            </button>
            <button
              type="button"
              onClick={() => {
                setPreview(null);
              }}
              className="rounded border border-slate-700 px-3 py-1.5 text-slate-300 hover:bg-slate-800"
            >
              Cancel
            </button>
          </div>
        </div>
      )}

      {result && (
        <div
          aria-live="polite"
          className="mt-4 space-y-3 rounded border border-slate-700 bg-slate-950/80 p-3 text-xs"
        >
          <div className="flex flex-wrap items-center gap-2">
            <StatusPill
              tone={result.learn_status === 'learned' ? 'ok' : 'warn'}
              symbol={result.learn_status === 'learned' ? '✓' : '⚠'}
              label={result.learn_label.toUpperCase()}
            />
            <span className="font-mono text-slate-300">status: {result.status}</span>
          </div>

          {result.learn_error && (
            <p className="text-amber-200">Pending retry reason: {result.learn_error}</p>
          )}

          {result.what_changed && (
            <div className="space-y-2 border-t border-slate-800 pt-2">
              <h3 className="font-mono text-[11px] uppercase tracking-wider text-sky-300">
                What changed (before vs after)
              </h3>
              <p className="font-mono text-slate-200">
                Confidence: {result.what_changed.confidence_before} →{' '}
                {result.what_changed.confidence_after}
              </p>
              {result.what_changed.rank_changes.length > 0 ? (
                <ul className="list-disc space-y-0.5 pl-4 font-mono text-[11px] text-slate-300">
                  {result.what_changed.rank_changes.map((line) => (
                    <li key={line}>{line}</li>
                  ))}
                </ul>
              ) : (
                <p className="text-slate-400">No ranking order or count delta recorded.</p>
              )}
            </div>
          )}

          {result.reflect_summaries.length > 0 && (
            <div className="space-y-2 border-t border-slate-800 pt-2">
              <h3 className="font-mono text-[11px] uppercase tracking-wider text-slate-400">
                Reflect summaries (synthesis — NOT verified counts)
              </h3>
              {result.reflect_summaries.map((ref) => (
                <div
                  key={ref.question}
                  className="rounded border border-slate-800 bg-slate-900/60 p-2"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="font-semibold text-slate-100">{ref.question}</span>
                    <StatusPill
                      tone={ref.degraded ? 'warn' : 'info'}
                      symbol="◈"
                      label="SYNTHESIS ONLY"
                    />
                  </div>
                  <p className="mt-1 text-slate-300">{ref.text}</p>
                  <p className="mt-1 font-mono text-[10px] text-slate-400">{ref.disclaimer}</p>
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </section>
  );
}
