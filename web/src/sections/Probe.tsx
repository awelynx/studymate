import { own } from "../lib/lookup";
import { useEffect, useLayoutEffect, useState, useSyncExternalStore } from "react";
import { api } from "../api/client";
import type { ProbeInput, ProbeOptions } from "../api/types";
import { describe, useStore } from "../store";
import { ErrorLine, Loading } from "../components/ui";

// Probes the user put off with 「稍后」; they stay pending on the service and the card shrinks to one line.
let collapsed = new Set<string>();
const listeners = new Set<() => void>();
const collapsedStore = {
  subscribe: (listener: () => void) => {
    listeners.add(listener);
    return () => listeners.delete(listener);
  },
  get: () => collapsed,
  set: (next: Set<string>) => {
    collapsed = next;
    listeners.forEach((listener) => listener());
  },
};

const useCollapsed = () => useSyncExternalStore(collapsedStore.subscribe, collapsedStore.get, collapsedStore.get);

export const PROBE_CARD_ID = "probe-card";

/** Called from the status bar: expands the card and brings it into view. The user asked, so focus moves too. */
export function revealProbe() {
  collapsedStore.set(new Set());
  requestAnimationFrame(() => {
    const card = document.getElementById(PROBE_CARD_ID);
    if (!card) return;
    const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    card.scrollIntoView({ block: "nearest", behavior: reduce ? "auto" : "smooth" });
    card.focus({ preventScroll: true });
  });
}

type Key = "activity" | "energy" | "suitability";
const KEYS: Key[] = ["activity", "energy", "suitability"];

/** Question text from GET /probes/options; a question the service does not describe falls back to its key. */
export function probeQuestions(options: ProbeOptions): { key: Key; title: string }[] {
  return KEYS.map((key) => ({ key, title: options.questions?.find((q) => q.key === key)?.title ?? key }));
}
type Answers = Record<Key, string | null>;
const EMPTY: Answers = { activity: null, energy: null, suitability: null };

export interface ProbeCardViewProps {
  probeId: string;
  pendingCount: number;
  options: ProbeOptions | null;
  optionsLoading: boolean;
  optionsError: string | null;
  answers: Answers;
  busy: boolean;
  error: string | null;
  collapsed: boolean;
  /** Draw the one-time entrance (only right after the probe first appears, not when it is expanded later). */
  entering?: boolean;
  onAnswer: (key: Key, value: string | null) => void;
  onSubmit: () => void;
  onSkipAll: () => void;
  onLater: () => void;
  onExpand: () => void;
}

/**
 * Non-modal probe card. It never takes focus or scrolls the page when it appears: the user may be typing in the
 * chat or another field. A one-time entrance and a lasting accent border make it noticeable instead.
 */
export function ProbeCardView(props: ProbeCardViewProps) {
  const { probeId, options, answers, busy } = props;
  const more = props.pendingCount > 1 ? `（共 ${props.pendingCount} 个）` : "";
  if (props.collapsed) {
    return (
      <section id={PROBE_CARD_ID} tabIndex={-1} className={`probe-card collapsed${props.entering ? " enter" : ""}`} aria-label="探针：提示前自评">
        <span className="probe-title">探针待回答{more}</span>
        <code className="mono muted" title={probeId}>{probeId.slice(0, 8)}</code>
        <span className="spacer" />
        <button type="button" className="button compact" onClick={props.onExpand}>展开</button>
      </section>
    );
  }
  return (
    <section id={PROBE_CARD_ID} tabIndex={-1} className={`probe-card${props.entering ? " enter" : ""}`} aria-label="探针：提示前自评">
      <header className="probe-head">
        <span className="probe-title">探针：提示前自评{more}</span>
        <code className="mono muted" title={probeId}>{probeId.slice(0, 8)}</code>
        <span className="spacer" />
        <button type="button" className="button compact" disabled={busy} onClick={props.onLater}>稍后</button>
      </header>
      {props.optionsLoading && <Loading>读取选项…</Loading>}
      {props.optionsError && <ErrorLine>无法从 /probes/options 读取选项：{props.optionsError}</ErrorLine>}
      {options && probeQuestions(options).map((question, index) => (
        <fieldset key={question.key} className="probe-question">
          <legend>{index + 1}. {question.title}</legend>
          <div className="choice-row">
            {options[question.key].map((code) => (
              <button key={code} type="button" className={`choice${answers[question.key] === code ? " selected" : ""}`}
                aria-pressed={answers[question.key] === code}
                onClick={() => props.onAnswer(question.key, code)}>
                {(options.option_labels ? own(options.option_labels, code) : undefined) ?? code}
              </button>
            ))}
            <button type="button" className={`choice skip${answers[question.key] === null ? " selected" : ""}`}
              aria-pressed={answers[question.key] === null}
              onClick={() => props.onAnswer(question.key, null)}>
              跳过
            </button>
          </div>
        </fieldset>
      ))}
      {props.error && <ErrorLine>{props.error}</ErrorLine>}
      <footer className="probe-actions">
        <span className="spacer" />
        <button type="button" className="button" disabled={busy} onClick={props.onSkipAll}>整次跳过</button>
        <button type="button" className="button primary" disabled={busy || !options} onClick={props.onSubmit}>
          提交{busy && <span className="spinner small" aria-hidden />}
        </button>
      </footer>
    </section>
  );
}

// Probes the page has already shown; a probe is only collapsed on arrival, never re-collapsed later.
const seenProbes = new Map<string, number>();

/**
 * `arriveCollapsed`: the reader is in the decision feed or its detail. A new probe then arrives as the one-line
 * card (accent border and the one-time entrance still draw attention, the status bar still counts it), so the
 * feed keeps its room; the reader opens it when ready. Otherwise it arrives expanded.
 */
export function ProbeCard({ arriveCollapsed = false }: { arriveCollapsed?: boolean }) {
  const { snapshot, probeOptions, notify, refreshState, resolve } = useStore();
  const hidden = useCollapsed();
  const pending = snapshot.value?.pending_probes ?? [];
  const probeId = pending.find((id) => !hidden.has(id)) ?? pending[0] ?? null;
  const [answers, setAnswers] = useState<Answers>(EMPTY);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState<string | null>(null);

  useEffect(() => {
    setAnswers(EMPTY);
    setError(null);
  }, [probeId]);

  // The first render already decides collapsed (see below), so the feed sees one size change, not an expanded
  // frame followed by a collapse; this only records the probe as seen and keeps it collapsed afterwards.
  useLayoutEffect(() => {
    for (const id of pending) {
      if (seenProbes.has(id)) continue;
      seenProbes.set(id, Date.now());
      if (arriveCollapsed) collapsedStore.set(new Set([...collapsedStore.get(), id]));
    }
  });

  useEffect(() => {
    if (!done) return;
    const timer = window.setTimeout(() => setDone(null), 4000);
    return () => window.clearTimeout(timer);
  }, [done]);

  const announce = probeId ? "有新的探针待回答，在「决策和反馈」栏顶部。" : "";
  if (!probeId) {
    return (
      <>
        <div className="sr-only" aria-live="polite">{announce}</div>
        {done && <div className="probe-done small text-ok" role="status">{done}</div>}
      </>
    );
  }

  const submit = async (payload: ProbeInput) => {
    setBusy(true);
    setError(null);
    try {
      const result = await api.answerProbe(probeId, payload);
      resolve("probe");
      const skipped = Object.values(payload).every((value) => value === null);
      setDone(`${skipped ? "已跳过" : "已提交"}探针，记录 ${result.record_id.slice(0, 12)}`);
      await refreshState();
    } catch (err) {
      setError(describe(err));
      notify("probe", err);
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <div className="sr-only" aria-live="polite">{announce}</div>
      <ProbeCardView key={probeId} probeId={probeId} pendingCount={pending.length}
        options={probeOptions.value} optionsLoading={probeOptions.loading} optionsError={probeOptions.error}
        answers={answers} busy={busy} error={error}
        collapsed={hidden.has(probeId) || (!seenProbes.has(probeId) && arriveCollapsed)}
        entering={!seenProbes.has(probeId) || Date.now() - (seenProbes.get(probeId) ?? 0) < 1500}
        onAnswer={(key, value) => setAnswers({ ...answers, [key]: value })}
        onSubmit={() => void submit(answers)} onSkipAll={() => void submit(EMPTY)}
        onLater={() => collapsedStore.set(new Set([...collapsed, probeId]))}
        onExpand={() => collapsedStore.set(new Set([...collapsed].filter((id) => id !== probeId)))} />
    </>
  );
}
