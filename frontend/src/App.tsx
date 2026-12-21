import { useCallback, useEffect, useState } from 'react';
import {
  analyzeAlert,
  fetchActionCatalogue,
  fetchDemoAlerts,
  fetchHealth,
} from './api.ts';
import { BriefPanel } from './components/BriefPanel.tsx';
import { ResolutionForm } from './components/ResolutionForm.tsx';
import { StatusPill } from './components/StatusPill.tsx';
import type {
  AlertQuery,
  DemoAlert,
  HealthResponse,
  IncidentBrief,
  ResolutionResponse,
} from './types.ts';

type ViewMode = 'with_memory' | 'without_memory' | 'side_by_side';

export function App() {
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [healthError, setHealthError] = useState<string | null>(null);
  const [demos, setDemos] = useState<DemoAlert[]>([]);
  const [actionsCatalogue, setActionsCatalogue] = useState<Record<string, string>>({});
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [activeAlert, setActiveAlert] = useState<AlertQuery | null>(null);
  const [viewMode, setViewMode] = useState<ViewMode>('with_memory');
  const [answers, setAnswers] = useState<string[]>([]);

  const [withMemoryBrief, setWithMemoryBrief] = useState<IncidentBrief | null>(null);
  const [withoutMemoryBrief, setWithoutMemoryBrief] = useState<IncidentBrief | null>(null);
  const [loadingBrief, setLoadingBrief] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [lastResolution, setLastResolution] = useState<ResolutionResponse | null>(null);

  useEffect(() => {
    let active = true;
    void fetchHealth()
      .then((resp) => {
        if (active) {
          setHealth(resp);
          setHealthError(null);
        }
      })
      .catch((err: unknown) => {
        if (active) {
          setHealthError(err instanceof Error ? err.message : 'Health check failed.');
        }
      });
    void fetchDemoAlerts()
      .then((items) => {
        if (active) {
          setDemos(items);
        }
      })
      .catch((err: unknown) => {
        if (active) {
          setError(err instanceof Error ? err.message : 'Failed to load demo alerts.');
        }
      });
    void fetchActionCatalogue()
      .then((cat) => {
        if (active) {
          setActionsCatalogue(cat);
        }
      })
      .catch(() => {
        // Resolution form falls back cleanly to minimal default action list if API unreachable.
      });
    return () => {
      active = false;
    };
  }, []);

  const runAnalysis = useCallback(async (alert: AlertQuery, nextAnswers: string[]) => {
    setLoadingBrief(true);
    setError(null);
    try {
      const [withMem, withoutMem] = await Promise.all([
        analyzeAlert(alert, true, nextAnswers),
        analyzeAlert(alert, false, nextAnswers),
      ]);
      setWithMemoryBrief(withMem);
      setWithoutMemoryBrief(withoutMem);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Analysis request failed.');
    } finally {
      setLoadingBrief(false);
    }
  }, []);

  function selectDemo(demo: DemoAlert) {
    const query: AlertQuery = {
      service: demo.service,
      title: demo.title,
      summary: demo.summary,
      untrusted_logs: demo.untrusted_logs,
      untrusted_slack_thread: demo.untrusted_slack_thread,
    };
    setSelectedId(demo.alert_id);
    setActiveAlert(query);
    setAnswers([]);
    setLastResolution(null);
    void runAnalysis(query, []);
  }

  function handleAnswer(answer: string) {
    if (!activeAlert) {
      return;
    }
    const nextAnswers = [...answers, answer];
    setAnswers(nextAnswers);
    void runAnalysis(activeAlert, nextAnswers);
  }

  function renderHealthPill(name: string) {
    const comp = health?.components[name];
    if (!comp) {
      return <StatusPill tone="muted" symbol="○" label={`${name.toUpperCase()}: UNKNOWN`} />;
    }
    if (comp.status === 'ok') {
      return <StatusPill tone="ok" symbol="✓" label={`${name.toUpperCase()}: OK`} />;
    }
    if (comp.status === 'not_configured') {
      return (
        <StatusPill tone="warn" symbol="○" label={`${name.toUpperCase()}: NOT CONFIGURED`} />
      );
    }
    return <StatusPill tone="bad" symbol="⚠" label={`${name.toUpperCase()}: DEGRADED`} />;
  }

  return (
    <div className="min-h-screen bg-[#0b0f14] text-slate-100">
      <header className="border-b border-slate-800 bg-[#0e141c] px-4 py-3">
        <div className="mx-auto flex max-w-[1440px] flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-2.5">
            <h1 className="text-base font-semibold tracking-tight text-white">SRE Memory</h1>
            <StatusPill tone="muted" symbol="⛨" label="HUMAN APPROVAL ONLY" />
            {renderHealthPill('hindsight')}
            {renderHealthPill('groq')}
            {healthError && <StatusPill tone="bad" symbol="✕" label="HEALTH ERROR" />}
          </div>

          <div
            role="group"
            aria-label="Memory comparison mode"
            className="flex flex-wrap items-center gap-1 rounded border border-slate-800 bg-slate-950 p-0.5 text-xs"
          >
            {(
              [
                ['with_memory', 'With memory'],
                ['without_memory', 'Without memory'],
                ['side_by_side', 'Side-by-side'],
              ] as const
            ).map(([mode, label]) => (
              <button
                key={mode}
                type="button"
                aria-pressed={viewMode === mode}
                onClick={() => {
                  setViewMode(mode);
                }}
                className={`rounded px-2.5 py-1 font-medium ${
                  viewMode === mode
                    ? 'bg-sky-900/70 text-sky-100'
                    : 'text-slate-400 hover:text-slate-100'
                }`}
              >
                {label}
              </button>
            ))}
          </div>
        </div>
      </header>

      <div className="mx-auto grid max-w-[1440px] gap-4 px-4 py-4 lg:grid-cols-[280px_1fr]">
        <aside
          aria-label="Alert inbox"
          className="flex flex-col gap-2 rounded-lg border border-slate-800 bg-[#111720] p-3"
        >
          <div className="flex items-center justify-between border-b border-slate-800 pb-2">
            <h2 className="font-mono text-xs font-semibold uppercase tracking-wider text-slate-300">
              Alert inbox
            </h2>
            <span className="font-mono text-[11px] text-slate-500">
              {String(demos.length)} demo
            </span>
          </div>

          {demos.length === 0 ? (
            <p className="py-3 text-xs text-slate-400">
              No demo alerts loaded. Start the backend API or check errors.
            </p>
          ) : (
            <nav className="flex flex-col gap-2" aria-label="One-click demo alerts">
              {demos.map((demo) => {
                const selected = selectedId === demo.alert_id;
                return (
                  <button
                    key={demo.alert_id}
                    type="button"
                    aria-pressed={selected}
                    onClick={() => {
                      selectDemo(demo);
                    }}
                    className={`rounded border p-2.5 text-left transition-colors ${
                      selected
                        ? 'border-sky-500 bg-sky-950/40'
                        : 'border-slate-800 bg-slate-950/60 hover:border-slate-600'
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-mono text-[11px] font-semibold text-sky-300">
                        {demo.alert_id}
                      </span>
                      <span className="font-mono text-[10px] text-slate-400">{demo.service}</span>
                    </div>
                    <p className="mt-1 text-xs font-medium text-white">{demo.label}</p>
                    <p className="mt-0.5 font-mono text-[10px] text-amber-300">
                      [{demo.hint_tag}]
                    </p>
                  </button>
                );
              })}
            </nav>
          )}
        </aside>

        <main className="space-y-4">
          {error && (
            <div
              role="alert"
              className="rounded border border-rose-700 bg-rose-950/40 px-3 py-2 text-xs text-rose-200"
            >
              [ERROR] {error}
            </div>
          )}

          {lastResolution && lastResolution.learn_status === 'pending' && (
            <div
              role="status"
              className="rounded border border-amber-600 bg-amber-950/40 px-3 py-2 text-xs text-amber-100"
            >
              ⚠ [NOT YET LEARNED] {lastResolution.incident_id} is saved in SQLite and queued for
              Hindsight retry.
            </div>
          )}

          {!activeAlert && !loadingBrief && (
            <section className="rounded-lg border border-slate-800 bg-[#111720] p-8 text-center">
              <h2 className="text-sm font-semibold text-white">Select an alert from the inbox</h2>
              <p className="mt-1 text-xs text-slate-400">
                Choose a one-click demo alert on the left to inspect recalled incidents, compare
                with/without memory, answer clarifying questions, and record a resolution.
              </p>
            </section>
          )}

          {loadingBrief && (
            <section
              aria-busy="true"
              aria-live="polite"
              className="rounded-lg border border-slate-800 bg-[#111720] p-6 font-mono text-xs text-slate-300"
            >
              Analyzing alert against Hindsight memory and deterministic ledger…
            </section>
          )}

          {!loadingBrief && activeAlert && (withMemoryBrief || withoutMemoryBrief) && (
            <>
              {viewMode === 'side_by_side' ? (
                <div className="grid gap-4 xl:grid-cols-2">
                  {withoutMemoryBrief && (
                    <BriefPanel
                      heading="Without memory (baseline)"
                      brief={withoutMemoryBrief}
                      isBusy={loadingBrief}
                    />
                  )}
                  {withMemoryBrief && (
                    <BriefPanel
                      heading="With memory (Hindsight + ledger)"
                      brief={withMemoryBrief}
                      onAnswerSubmit={handleAnswer}
                      isBusy={loadingBrief}
                    />
                  )}
                </div>
              ) : viewMode === 'without_memory' && withoutMemoryBrief ? (
                <BriefPanel
                  heading="Without memory (baseline)"
                  brief={withoutMemoryBrief}
                  isBusy={loadingBrief}
                />
              ) : (
                withMemoryBrief && (
                  <BriefPanel
                    heading="With memory (Hindsight + ledger)"
                    brief={withMemoryBrief}
                    onAnswerSubmit={handleAnswer}
                    isBusy={loadingBrief}
                  />
                )
              )}

              <ResolutionForm
                incidentId={selectedId ?? 'INC-NEW'}
                alert={activeAlert}
                actionsCatalogue={actionsCatalogue}
                onResolved={(res) => {
                  setLastResolution(res);
                }}
              />
            </>
          )}
        </main>
      </div>
    </div>
  );
}
