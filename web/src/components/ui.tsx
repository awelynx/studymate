import { useState, type KeyboardEvent, type ReactNode } from "react";
import { duration, fullTime, shortTime, ago } from "../lib/time";
import { DEMO_RECORD_TITLE, DEMO_TEXT } from "../lib/demo";

export function Time({ ms, now, relative }: { ms: number | null | undefined; now?: number; relative?: boolean }) {
  if (ms === null || ms === undefined) return <span className="muted">—</span>;
  const text = relative && now !== undefined ? ago(ms, now) : shortTime(ms, now);
  return <time className="num" dateTime={new Date(ms).toISOString()} title={fullTime(ms)}>{text}</time>;
}

export function Badge({ tone = "neutral", children, title }: { tone?: string; children: ReactNode; title?: string }) {
  return <span className={`badge badge-${tone}`} title={title}>{children}</span>;
}

export function SimBadge({ title = "数据来自模拟器" }: { title?: string }) {
  return <Badge tone="sim" title={title}>模拟</Badge>;
}

/** Same weight as 「模拟」 in its own colour: the current picture comes from a replayed file (state.perception.replay). */
export function ReplayBadge({ title = "当前画面来自文件回放" }: { title?: string }) {
  return <Badge tone="replay" title={title}>回放</Badge>;
}

/** Ran with the demo configuration (`config_profile: "demo"`): a quiet ink colour, unlike the warnings and data marks. */
export function DemoBadge({ title = DEMO_RECORD_TITLE }: { title?: string }) {
  return <Badge tone="demo" title={title}>{DEMO_TEXT}</Badge>;
}

/** Two sliders, drawn at the badge's text size; marks the demo configuration in the status bar. */
export function TuneIcon({ size = 12 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 12 12" fill="none" stroke="currentColor" strokeWidth="1.3" strokeLinecap="round" aria-hidden>
      <path d="M1.5 3.5h9M1.5 8.5h9" />
      <circle cx="4" cy="3.5" r="1.4" fill="var(--demo-soft)" />
      <circle cx="8" cy="8.5" r="1.4" fill="var(--demo-soft)" />
    </svg>
  );
}

export const REPLAY_DATA_TITLE = "本段含回放数据：本段会话的累计输入里混入过回放，不代表这一条的画面来自回放";

/** contains_replay_data: the session's accumulated input included replayed data at some point. Same colour. */
export function ReplayDataBadge() {
  return <Badge tone="replay" title={REPLAY_DATA_TITLE}>含回放</Badge>;
}

export function Panel({
  title, id, actions, children, className = "", overlay,
}: { title: ReactNode; id?: string; actions?: ReactNode; children: ReactNode; className?: string; overlay?: ReactNode }) {
  return (
    <section className={`panel ${className}`} id={id} aria-label={typeof title === "string" ? title : undefined}>
      <header className="panel-head">
        <h2>{title}</h2>
        {actions && <div className="panel-actions">{actions}</div>}
      </header>
      <div className="panel-body">{children}</div>
      {overlay}
    </section>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="empty">{children}</div>;
}

export function Loading({ children = "加载中…" }: { children?: ReactNode }) {
  return <div className="empty loading" role="status"><span className="spinner" aria-hidden />{children}</div>;
}

export function ErrorLine({ children }: { children: ReactNode }) {
  return <div className="error-line" role="alert">{children}</div>;
}

export function Mono({ children, title }: { children: ReactNode; title?: string }) {
  return <code className="mono" title={title}>{children}</code>;
}

/** Shortened identifier with the full value on hover. */
export function Id({ value, keep = 10 }: { value: string | null | undefined; keep?: number }) {
  if (!value) return <span className="muted">—</span>;
  const short = value.length > keep + 2 ? `${value.slice(0, keep)}…` : value;
  return <code className="mono" title={value}>{short}</code>;
}

export function formatValue(value: unknown): ReactNode {
  if (value === null || value === undefined) return <span className="muted">null</span>;
  if (typeof value === "boolean") return <span className={value ? "bool-true" : "bool-false"}>{String(value)}</span>;
  if (typeof value === "number") return <span className="num">{Number.isInteger(value) ? value : String(Number(value.toFixed(4)))}</span>;
  if (typeof value === "string") return <span className="mono-soft">{value}</span>;
  if (typeof value === "object" && !Array.isArray(value)) {
    const entries = Object.entries(value as Record<string, unknown>);
    if (entries.length && entries.every(([, v]) => typeof v === "number")) {
      return (
        <span className="pairs">
          {entries.map(([k, v]) => (
            <span key={k}><span className="mono-soft">{k}</span> <span className="num">{String(Number((v as number).toFixed(3)))}</span></span>
          ))}
        </span>
      );
    }
  }
  return <code className="mono json-inline">{JSON.stringify(value)}</code>;
}

/** Key/value grid; `_ms` timestamp keys get local time and `_ms` durations stay numeric with a readable hint. */
export function KeyValues({ data, order, className = "" }: { data: Record<string, unknown>; order?: string[]; className?: string }) {
  const keys = order ? [...order.filter((k) => k in data), ...Object.keys(data).filter((k) => !order.includes(k))]
    : Object.keys(data);
  return (
    <dl className={`kv ${className}`}>
      {keys.map((key) => (
        <div className="kv-row" key={key}>
          <dt className="mono">{key}</dt>
          <dd>{renderKeyed(key, data[key])}</dd>
        </div>
      ))}
    </dl>
  );
}

const TIMESTAMP_KEYS = /(^|_)(ts|since|last_[a-z_]*|started|ended|created|updated|prompted|answered|cutoff)_ms$|_ts_ms$/;

export function renderKeyed(key: string, value: unknown): ReactNode {
  if (typeof value === "number" && key.endsWith("_ms")) {
    if (TIMESTAMP_KEYS.test(key) && value > 1e11) return <Time ms={value} />;
    return <span className="num" title={`${value} ms`}>{duration(value)}</span>;
  }
  return formatValue(value);
}

export function Bars({ items, min = 0, max = 1, format }: {
  items: { label: ReactNode; key?: string; value: number | null; hint?: string }[];
  min?: number;
  max?: number;
  format?: (value: number) => string;
}) {
  const span = max - min || 1;
  const zero = Math.min(1, Math.max(0, (0 - min) / span));
  return (
    <div className="bars">
      {items.map((item) => {
        const value = item.value;
        const position = value === null ? null : Math.min(1, Math.max(0, (value - min) / span));
        const left = position === null ? 0 : Math.min(position, zero);
        const width = position === null ? 0 : Math.abs(position - zero);
        return (
          <div className="bar-row" key={item.key ?? String(item.label)} title={item.hint}>
            <span className="bar-label">{item.label}</span>
            <span className="bar-track">
              {min < 0 && <span className="bar-zero" style={{ left: `${zero * 100}%` }} />}
              {position !== null && (
                <span className={`bar-fill${value !== null && value < 0 ? " negative" : ""}`}
                  style={{ left: `${left * 100}%`, width: `${Math.max(width * 100, 0.5)}%` }} />
              )}
            </span>
            <span className="bar-value num">{value === null ? "—" : format ? format(value) : value.toFixed(3)}</span>
          </div>
        );
      })}
    </div>
  );
}

export function Collapsible({ summary, children, defaultOpen = false }: {
  summary: ReactNode; children: ReactNode; defaultOpen?: boolean;
}) {
  const [open, setOpen] = useState(defaultOpen);
  return (
    <div className={`collapsible${open ? " open" : ""}`}>
      <button type="button" className="link-button" aria-expanded={open} onClick={() => setOpen(!open)}>
        <span className="caret" aria-hidden>{open ? "▾" : "▸"}</span>{summary}
      </button>
      {open && <div className="collapsible-body">{children}</div>}
    </div>
  );
}

export function JsonView({ value }: { value: unknown }) {
  return <pre className="json">{JSON.stringify(value, null, 2)}</pre>;
}

/**
 * Single-choice segmented control (radiogroup). Only the selected option is in the Tab order; arrow keys, Home and
 * End move to another enabled option and select it, as in a native radio group.
 */
export function Segmented<T extends string>({ value, options, onChange, label }: {
  value: T; options: { value: T; label: string; disabled?: boolean; title?: string }[];
  onChange: (value: T) => void; label: string;
}) {
  const enabled = options.filter((option) => !option.disabled);
  const focusable = enabled.some((option) => option.value === value) ? value : enabled[0]?.value;
  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    const index = enabled.findIndex((option) => option.value === value);
    let next: number | null = null;
    if (event.key === "ArrowRight" || event.key === "ArrowDown") next = (index + 1) % enabled.length;
    else if (event.key === "ArrowLeft" || event.key === "ArrowUp") next = (index - 1 + enabled.length) % enabled.length;
    else if (event.key === "Home") next = 0;
    else if (event.key === "End") next = enabled.length - 1;
    if (next === null || !enabled.length) return;
    event.preventDefault();
    const target = enabled[next].value;
    onChange(target);
    const group = event.currentTarget;
    requestAnimationFrame(() => group.querySelector<HTMLButtonElement>(`[data-value="${CSS.escape(target)}"]`)?.focus());
  };
  return (
    <div className="segmented" role="radiogroup" aria-label={label} onKeyDown={onKeyDown}>
      {options.map((option) => (
        <button key={option.value} type="button" role="radio" aria-checked={value === option.value} data-value={option.value}
          tabIndex={option.value === focusable ? 0 : -1}
          className={value === option.value ? "active" : ""} disabled={option.disabled} title={option.title}
          onClick={() => onChange(option.value)}>
          {option.label}
        </button>
      ))}
    </div>
  );
}
