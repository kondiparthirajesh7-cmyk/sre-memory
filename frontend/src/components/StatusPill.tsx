export type PillTone = 'ok' | 'warn' | 'bad' | 'info' | 'muted';

interface StatusPillProps {
  tone: PillTone;
  symbol: string;
  label: string;
}

const TONE_CLASSES: Record<PillTone, string> = {
  ok: 'border-emerald-700/80 bg-emerald-950/60 text-emerald-200',
  warn: 'border-amber-600/80 bg-amber-950/60 text-amber-200',
  bad: 'border-rose-700/80 bg-rose-950/60 text-rose-200',
  info: 'border-sky-700/80 bg-sky-950/60 text-sky-200',
  muted: 'border-slate-700 bg-slate-900 text-slate-300',
};

/**
 * Accessible status badge that always pairs symbol + uppercase text with colour
 * so meaning is never conveyed by colour alone.
 */
export function StatusPill({ tone, symbol, label }: StatusPillProps) {
  return (
    <span
      className={`inline-flex items-center gap-1 rounded border px-1.5 py-0.5 font-mono text-[11px] font-semibold tracking-wide ${TONE_CLASSES[tone]}`}
    >
      <span aria-hidden="true">{symbol}</span>
      <span>{label}</span>
    </span>
  );
}
