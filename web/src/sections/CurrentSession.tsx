import { useState } from "react";
import { useStore } from "../store";
import { SESSION_ACTIONS, useSessionActions } from "./sessionActions";
import { Badge, Empty, ErrorLine, Id, KeyValues, Loading } from "../components/ui";
import { PHASE_LABELS, STATE_LABELS, label } from "../lib/labels";
import { duration } from "../lib/time";

// Keys shown in the summary row; everything else in state goes to the short-term memory grid.
const MEMORY_ORDER = [
  "state", "state_since_ms", "continuous_ms", "since_rest_ms", "last_rest_ms", "goal_ms", "habitual_ms", "load",
  "state_proportions", "suggestions_emitted", "shadow_suggestions", "suggestions_for_mode", "last_suggestion_ms",
  "rejections", "last_rejected_ms",
];

export function CurrentSession() {
  const { snapshot } = useStore();
  const [goal, setGoal] = useState("");
  const [note, setNote] = useState("");
  const { busy, result, run } = useSessionActions();
  const snap = snapshot.value;

  if (snapshot.loading && !snap) return <Loading />;
  if (!snap) return <ErrorLine>读取状态失败：{snapshot.error}</ErrorLine>;

  const phase = snap.phase;
  const state = snap.state;
  const start = async () => {
    if (await run("start", "开始", { goal, note })) {
      setGoal("");
      setNote("");
    }
  };

  const goalMs = typeof state.goal_ms === "number" ? state.goal_ms : null;
  const continuous = typeof state.continuous_ms === "number" ? state.continuous_ms : null;
  return (
    <div className="current-session">
      <div className="session-controls">
        {!snap.session_id ? (
          <form className="start-form" onSubmit={(event) => { event.preventDefault(); void start(); }}>
            <label>目标分钟
              <input type="number" min="0" step="any" inputMode="decimal" value={goal} placeholder="可省略"
                onChange={(e) => setGoal(e.target.value)} />
            </label>
            <label className="grow">小目标
              <input type="text" value={note} placeholder="可省略，一行" maxLength={200} onChange={(e) => setNote(e.target.value)} />
            </label>
            <button type="submit" className="button primary" disabled={busy !== null}>
              开始{busy === "start" && <span className="spinner small" aria-hidden />}
            </button>
          </form>
        ) : (
          <div className="button-row">
            {SESSION_ACTIONS.map(({ action, text, enabled }) => (
              <button key={action} type="button" className="button" disabled={!enabled(phase) || busy !== null}
                onClick={() => void run(action, text)}>
                {text}{busy === action && <span className="spinner small" aria-hidden />}
              </button>
            ))}
          </div>
        )}
        {result && <div className={`small ${result.ok ? "text-ok" : "text-bad"}`} role="status">{result.text}</div>}
      </div>
      {!snap.session_id ? <Empty>没有进行中的会话。</Empty> : (
        <>
          <div className="session-summary">
            <div><span className="muted">会话</span> <Id value={snap.session_id} keep={14} /></div>
            <div><span className="muted">阶段</span> <Badge tone={phase === "active" ? "ok" : "warn"}>{label(PHASE_LABELS, phase)}</Badge></div>
            <div><span className="muted">目标</span> <span className="num">{goalMs !== null ? duration(goalMs) : "未设定"}</span></div>
            <div className="session-note"><span className="muted">小目标</span>{" "}
              {snap.note ? <span className="session-note-text" title={snap.note}>{snap.note}</span> : <span className="muted">—</span>}</div>
            <div><span className="muted">连续学习</span> <span className="num">{duration(continuous)}</span>
              {goalMs !== null && continuous !== null && <span className="muted num"> / {Math.round((continuous / goalMs) * 100)}%</span>}</div>
            <div><span className="muted">状态</span> {typeof state.state === "string" ? label(STATE_LABELS, state.state) : "—"}</div>
            <div><span className="muted">画像版本</span> <Id value={snap.profile_version} keep={10} /></div>
            <div><span className="muted">待答探针</span> <span className="num">{snap.pending_probes.length}</span></div>
          </div>
          <h3 className="subhead">短期记忆</h3>
          <KeyValues data={Object.fromEntries(MEMORY_ORDER.filter((k) => k in state).map((k) => [k, state[k]]))} />
          <details className="more">
            <summary>其余状态字段</summary>
            <KeyValues data={Object.fromEntries(Object.entries(state).filter(([k]) => !MEMORY_ORDER.includes(k)))} />
          </details>
        </>
      )}
    </div>
  );
}
