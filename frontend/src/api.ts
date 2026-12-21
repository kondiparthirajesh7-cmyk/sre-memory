import type {
  AlertQuery,
  DemoAlert,
  HealthResponse,
  IncidentBrief,
  ResolutionRequest,
  ResolutionResponse,
  SourceIncident,
} from './types.ts';

async function parseError(response: Response): Promise<string> {
  try {
    const text = await response.text();
    return text.trim() ? `HTTP ${String(response.status)}: ${text}` : `HTTP ${String(response.status)}`;
  } catch {
    return `HTTP ${String(response.status)}`;
  }
}

export async function fetchHealth(): Promise<HealthResponse> {
  const response = await fetch('/health');
  // /health intentionally returns 503 when degraded or unconfigured — still valid JSON!
  if (response.status === 200 || response.status === 503) {
    return (await response.json()) as HealthResponse;
  }
  throw new Error(await parseError(response));
}

export async function fetchDemoAlerts(): Promise<DemoAlert[]> {
  const response = await fetch('/api/demo-alerts');
  if (!response.ok) {
    throw new Error(await parseError(response));
  }
  return (await response.json()) as DemoAlert[];
}

export async function fetchActionCatalogue(): Promise<Record<string, string>> {
  const response = await fetch('/api/actions');
  if (!response.ok) {
    throw new Error(await parseError(response));
  }
  return (await response.json()) as Record<string, string>;
}

export async function fetchIncidentRecord(incidentId: string): Promise<SourceIncident> {
  const response = await fetch(`/api/incidents/${encodeURIComponent(incidentId)}`);
  if (!response.ok) {
    throw new Error(await parseError(response));
  }
  return (await response.json()) as SourceIncident;
}

export async function analyzeAlert(
  alert: AlertQuery,
  useMemory: boolean,
  answers: string[] = [],
): Promise<IncidentBrief> {
  const response = await fetch('/api/incidents/analyze', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ alert, use_memory: useMemory, answers }),
  });
  if (!response.ok) {
    throw new Error(await parseError(response));
  }
  return (await response.json()) as IncidentBrief;
}

export async function submitResolution(
  incidentId: string,
  payload: ResolutionRequest,
): Promise<ResolutionResponse> {
  const response = await fetch(`/incidents/${encodeURIComponent(incidentId)}/resolution`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(await parseError(response));
  }
  return (await response.json()) as ResolutionResponse;
}
