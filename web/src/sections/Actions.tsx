import { own, has } from "../lib/lookup";
import {
  Fragment, useCallback, useEffect, useMemo, useReducer, useRef, useState, type KeyboardEvent, type MouseEvent,
} from "react";
import { api } from "../api/client";
import { useNow, useStore } from "../store";
import { Badge, Empty, Id, JsonView, Loading, Panel, Time } from "../components/ui";
import {
  OUTCOME_LABELS, OUTCOME_TONES, SKIP_REASON, TRIGGER_TARGETS, actionCode, actionName, actionsOf, adaptActionPage,
  adaptTriggerResult, detailLine, errorText, filterActions, formatMs, freezeActions, groupActions, holdNewerActions,
  ATTRIBUTION_READ_MS, CLAIM_READS_MS, claimRecords, claimSummary, isProblem, manualGroupOf, outcomeOf, triggerDeadlineMs, answerKind, groupRecords, newRequestId, triggerBody, triggerErrorOf,
  type ActionCutoff, type ActionRecord, type ClaimKind, type Outcome, type TriggerError, type TriggerResult, type TriggerTarget,
} from "../lib/actions";
import {
  DEFAULT_COOLDOWN_MS, blockNotes, blockReason, canTrigger, cooldownLeftMs, groupReadiness, keyGuarded, lockReducer,
  lockSecondsLeft, lockedState, skipNote, targetReason,
} from "../lib/trigger";
import type { Device, Signal } from "../lib/devices";
import { hrefForDecision, sharedValue, useShared } from "../lib/route";

// ---------------------------------------------------------------------------------------------------------------
// Shared bits (also used by the decision detail; no store access)

/** Result with a shape and a word, never colour alone. A running action shows a small spinner. */
export function OutcomeText({ outcome, error }: { outcome: Outcome | string; error?: string | null }) {
  const known = has(OUTCOME_LABELS, outcome);
  if (!known) return <code className="mono" title="页面不认识的结果，原样显示">{outcome}</code>;
  const label = own(OUTCOME_LABELS, outcome as Outcome);
  const tone = own(OUTCOME_TONES, outcome as Outcome);
  const reason = errorText(error ?? null);
  // A skip says why in place: 「跳过（未初始化）」.
  const skipWhy = outcome === "skipped" && error ? own(SKIP_REASON, error) : undefined;
  return (
    <span className={`outcome tone-${tone}`} title={reason ?? undefined}>
      {outcome === "running" ? <span className="spinner small quiet" aria-hidden /> : <span className={`outcome-mark om-${outcome}`} aria-hidden />}
      {label}{skipWhy && <>（{skipWhy}）</>}
    </span>
  );
}

export function ActionNameCell({ action }: { action: ActionRecord }) {
  return (
    <span className="action-name">
      {actionName(action)} <code className="mono code-soft">{actionCode(action)}</code>
    </span>
  );
}

/** Actions of one decision, for its detail. */
export function DecisionActions({ actions, now = Date.now() }: { actions: ActionRecord[]; now?: number }) {
  return (
    <table className="table action-mini">
      <thead><tr><th>动作</th><th>内容</th><th>结果</th><th>耗时</th><th>时间</th></tr></thead>
      <tbody>
        {actions.map((action) => {
          const outcome = outcomeOf(action, now);
          const reason = errorText(action.error);
          return (
            <tr key={action.id}>
              <td className="nowrap"><ActionNameCell action={action} /></td>
              <td className="pre-line">{action.detail ?? <span className="muted">—</span>}</td>
              <td>
                <OutcomeText outcome={outcome} error={action.error} />
                {reason && isProblem(outcome) && <div className="small text-bad action-reason">{reason}</div>}
              </td>
              <td className="nowrap num">{formatMs(action.durationMs)}</td>
              <td className="nowrap"><Time ms={action.tsMs} /></td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}

// ---------------------------------------------------------------------------------------------------------------
// Action log

const logFilter = sharedValue({ problemsOnly: false });

export function ActionLog() {
  const { actions, loadMoreActions } = useStore();
  const now = useNow(1000);
  const [filter, setFilter] = useShared(logFilter);
  const [open, setOpen] = useState<Set<string>>(() => new Set());
  const [atTop, setAtTop] = useState(true);
  const [hover, setHover] = useState(false);
  const [focusWithin, setFocusWithin] = useState(false);
  const [cutoff, setCutoff] = useState<ActionCutoff | null>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  const all = useMemo(() => actionsOf(actions.state), [actions.state]);
  const filtered = filterActions(all, filter, now);
  const { shown, held } = holdNewerActions(filtered, cutoff);
  const groups = groupActions(shown);
  const problems = filterActions(all, { problemsOnly: true }, now).length;

  // Same as the decision feed: while the reader is in the list, new actions are counted instead of inserted.
  const reading = !atTop || hover || focusWithin || open.size > 0;
  const shownRef = useRef(shown);
  shownRef.current = shown;
  useEffect(() => {
    if (reading) setCutoff((current) => current ?? freezeActions(shownRef.current));
    else setCutoff(null);
  }, [reading]);
  // A filter change shows what the filter selects, frozen again from there.
  useEffect(() => { setCutoff((current) => (current ? freezeActions(filterActions(actionsOf(actions.state), filter, Date.now())) : null)); },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [filter.problemsOnly]);

  const showNew = () => {
    setOpen(new Set());
    setCutoff(reading ? freezeActions(filtered) : null);
    scrollRef.current?.scrollTo({ top: 0 });
  };
  const toggle = (id: string) => setOpen((current) => {
    const next = new Set(current);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    return next;
  });
  const onKey = (event: KeyboardEvent<HTMLTableRowElement>, id: string) => {
    if (event.target !== event.currentTarget) return;
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      toggle(id);
    }
  };

  let body;
  if (!actions.loaded) {
    if (actions.phase === "loading") body = <Loading>读取动作记录…</Loading>;
    else if (actions.phase === "missing") {
      body = (
        <div className="devices-empty" role="status">
          <strong>服务还没有提供动作接口</strong>
          <span>GET <code className="mono">/dashboard/actions</code> 返回 404。这一页打开时每 30 秒检查一次，接口加上后自动显示。</span>
        </div>
      );
    } else {
      body = (
        <div className="devices-empty bad" role="alert">
          <strong>{actions.phase === "unavailable" ? "动作接口暂时不可用" : "读取动作记录失败"}</strong>
          <span className="mono-soft">{actions.error}</span>
          <span className="muted">这一页打开时每 5 秒重试一次。</span>
        </div>
      );
    }
  } else if (all.length === 0) {
    body = <Empty>还没有动作记录。决策实际输出提醒，或下面手动触发后，这里会出现屏幕、舵机、扬声器的每一次动作。</Empty>;
  } else {
    body = (
      <div className="action-scroll" ref={scrollRef}
        onScroll={(e) => setAtTop(e.currentTarget.scrollTop < 4)}
        onPointerEnter={() => setHover(true)} onPointerLeave={() => setHover(false)}
        onFocus={() => setFocusWithin(true)}
        onBlur={(e) => { if (!e.currentTarget.contains(e.relatedTarget as Node)) setFocusWithin(false); }}>
        <table className="table action-table">
          <colgroup>
            <col className="c-time" /><col className="c-trigger" /><col className="c-action" /><col className="c-detail" />
            <col className="c-result" /><col className="c-duration" /><col className="c-decision" />
          </colgroup>
          <thead>
            <tr><th>时间</th><th>触发</th><th>动作</th><th>内容</th><th>结果</th><th>耗时</th><th>决策</th></tr>
          </thead>
          {groups.length === 0 && (
            <tbody><tr><td colSpan={7} className="muted">{filter.problemsOnly ? "没有失败、超时或未收到结果的动作。" : "没有动作。"}</td></tr></tbody>
          )}
          {groups.map((group) => {
            const span = group.items.length + group.items.filter((a) => open.has(a.id)).length;
            const grouped = group.items.length > 1;
            return (
              <tbody key={group.key} className={`action-group${grouped ? " grouped" : ""}`}>
                {group.items.map((action, index) => {
                  const outcome = outcomeOf(action, now);
                  // Every row opens (click or Enter): full content, the error if any, and the raw record.
                  const expandable = true;
                  const expanded = open.has(action.id);
                  return (
                    <Fragment key={action.id}>
                      <tr id={`action-${action.id}`} className={`action-row out-${outcome}${expandable ? " clickable" : ""}${expanded ? " selected" : ""}`}
                        tabIndex={expandable ? 0 : undefined} aria-expanded={expandable ? expanded : undefined}
                        title={expanded ? "收起" : "展开完整内容和原始 JSON"}
                        onClick={expandable ? () => { if (!window.getSelection()?.toString()) toggle(action.id); } : undefined}
                        onKeyDown={expandable ? (event) => onKey(event, action.id) : undefined}>
                        <td className="nowrap">
                          <span className="caret" aria-hidden>{expandable ? (expanded ? "▾" : "▸") : ""}</span>
                          <Time ms={action.tsMs} now={now} />
                        </td>
                        {index === 0 && (
                          <td rowSpan={span} className="group-cell">
                            <TriggerMark trigger={group.trigger} />
                            {grouped && <div className="small muted group-size">同组 <span className="num">{group.items.length}</span> 个</div>}
                          </td>
                        )}
                        <td className="clip-cell"><ActionNameCell action={action} /></td>
                        <td className="clip-cell" title={action.detail ?? undefined}>{detailLine(action.detail) ?? <span className="muted">—</span>}</td>
                        <td className="nowrap"><OutcomeText outcome={outcome} error={action.error} /></td>
                        <td className="nowrap num">{formatMs(action.durationMs)}</td>
                        {index === 0 && (
                          <td rowSpan={span} className="group-cell">
                            {group.decisionId ? (
                              <a href={hrefForDecision(group.decisionId)} title={`在监控页打开决策 ${group.decisionId}`}>打开决策</a>
                            ) : <span className="muted">—</span>}
                          </td>
                        )}
                      </tr>
                      {expanded && (
                        <tr className="action-raw">
                          <td />
                          <td colSpan={4}>
                            {action.detail && (
                              <div className="action-detail-full"><span className="muted">内容：</span><span className="pre-line">{action.detail}</span></div>
                            )}
                            <div className="action-error">
                              {action.error ? (
                                <>
                                  <span className="muted">错误：</span><code className="mono text-bad">{action.error}</code>
                                  {errorText(action.error) !== action.error && <span> {errorText(action.error)}</span>}
                                </>
                              ) : outcome === "no_result" ? (
                                <span>已下发，超过等待时间仍没有收到结束事件。</span>
                              ) : isProblem(outcome) ? <span className="muted">服务没有给出错误原文。</span> : null}
                            </div>
                            <JsonView value={action.raw} />
                          </td>
                        </tr>
                      )}
                    </Fragment>
                  );
                })}
              </tbody>
            );
          })}
        </table>
      </div>
    );
  }

  return (
    <Panel title="动作记录" id="actions" className="actions-panel"
      actions={<>
        {held > 0 && <button type="button" className="new-entries" onClick={showNew}>有 {held} 条新记录</button>}
        {actions.loaded && <label className="check">
          <input type="checkbox" checked={filter.problemsOnly} onChange={(e) => setFilter({ problemsOnly: e.target.checked })} />
          只看失败<span className="num muted">（{problems}）</span>
        </label>}
      </>}>
      {actions.loaded && actions.phase !== "ready" && (
        <div className="devices-banner small" role="status">
          {actions.phase === "missing" ? "动作接口返回 404" : `最近一次读取动作记录失败：${actions.error}`}，下面是之前读到的记录。
        </div>
      )}
      {body}
      {actions.loaded && all.length > 0 && (
        <div className="small muted table-foot">
          显示 <span className="num">{shown.length}</span> / <span className="num">{all.length}</span> 条。点一行或按 Enter 展开完整内容、错误原文和原始 JSON。
          {actions.nextCursor && (
            <button type="button" className="link-button" disabled={actions.loadingMore} onClick={() => void loadMoreActions()}>
              {actions.loadingMore ? "读取中…" : "加载更早的记录"}
            </button>
          )}
        </div>
      )}
    </Panel>
  );
}

function TriggerMark({ trigger }: { trigger: string | null }) {
  if (trigger === "manual") return <Badge tone="manual" title="在设备页手动触发">手动</Badge>;
  if (trigger === "decision") return <span>决策</span>;
  if (!trigger) return <span className="muted">—</span>;
  return <code className="mono" title="页面不认识的触发方式，原样显示">{trigger}</code>;
}

// ---------------------------------------------------------------------------------------------------------------
// Manual trigger (for filming)

/** A cooldown shorter than this is not announced (it would only flash). */
const COOLDOWN_SHOWN_FROM_MS = 300;

/** Runs a request with the panel's own deadline; on expiry it is aborted and rejects like a lost answer. */
export function withDeadline<T>(ms: number, run: (signal: AbortSignal) => Promise<T>): Promise<T> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), ms);
  return run(controller.signal).finally(() => clearTimeout(timer));
}

/**
 * The actions shown in this request's result line: none while it is in flight (only 「正在触发…」; other callers'
 * actions belong to the log), afterwards the request's own records in their newest version.
 */
export function resultRecords(inFlight: boolean, records: ActionRecord[] | null, entries: Record<string, ActionRecord>): ActionRecord[] {
  if (inFlight || !records) return [];
  return records.map((record) => entries[record.id] ?? record);
}

/**
 * One click. Its result line is not fixed at any moment: it is derived on every render from the action log,
 * filtered by `requestId`, plus the actions of its 200 answer. A later click replaces it.
 */
interface TriggerOutcome {
  target: TriggerTarget;
  requestId: string;
  /** When the request was sent. */
  since: number;
  at: number;
  /** answered (200), refused (explicit pre-dispatch code) or unknown (no answer, 5xx, deadline). */
  kind: ClaimKind;
  /** The 200 answer's actions; merged with the claimed records by action_id. */
  responseRecords: ActionRecord[];
  /** The error's explanation when the request failed. */
  errorText: string | null;
  code: string | null;
  groupId: string | null;
}

export function ManualTrigger({ main, signals, devicesLoaded, devicesPhase, devicesUpdatedAt }: {
  main: Device | undefined; signals: Signal[]; devicesLoaded: boolean; devicesPhase: string; devicesUpdatedAt: number | null;
}) {
  const { actions, addActions, config, connection } = useStore();
  const [lock, dispatch] = useReducer(lockReducer, undefined, lockedState);
  const [result, setResult] = useState<TriggerOutcome | null>(null);
  const resultRef = useRef<TriggerOutcome | null>(null);
  const [running, setRunning] = useState<{ target: TriggerTarget; since: number } | null>(null);
  const now = useNow(250);
  const inFlight = useRef(false);
  const focusedAt = useRef<Record<string, number>>({});
  const actionsRef = useRef(actions);
  actionsRef.current = actions;
  const { plan, fromService } = manualGroupOf(config.value);
  const planRef = useRef(plan);
  planRef.current = plan;
  const blockInput = {
    actionsPhase: actions.phase, devicesLoaded, devicesPhase, main, signals, streamOpen: connection.status === "open", devicesUpdatedAt, now,
  };
  const reason = blockReason(blockInput);
  const notes = blockNotes(blockInput);
  const blocked = reason !== null;
  const readiness = groupReadiness(plan, signals);
  const willSkip = skipNote(readiness);

  useEffect(() => { dispatch({ type: "tick", now }); }, [now]);
  // Locked again when the board goes away while unlocked, and as soon as the page is hidden.
  useEffect(() => { if (blocked) dispatch({ type: "lock" }); }, [blocked]);
  useEffect(() => {
    const onVisibility = () => { if (document.visibilityState === "hidden") dispatch({ type: "lock" }); };
    document.addEventListener("visibilitychange", onVisibility);
    return () => document.removeEventListener("visibilitychange", onVisibility);
  }, []);

  // After an unknown answer the log is read a few times (CLAIM_READS_MS) so records the stream missed are claimed
  // too; a later click or leaving the page ends it.
  const claimTimers = useRef<number[]>([]);
  const stopClaimReads = () => { claimTimers.current.forEach((timer) => clearTimeout(timer)); claimTimers.current = []; };
  useEffect(() => stopClaimReads, []);
  const startClaimReads = useCallback((requestId: string) => {
    stopClaimReads();
    claimTimers.current = CLAIM_READS_MS.map((delay) => window.setTimeout(() => {
      if (resultRef.current?.requestId !== requestId) return;
      void withDeadline(ATTRIBUTION_READ_MS, (signal) => api.actions({ limit: 50 }, signal))
        .then((raw) => addActions(adaptActionPage(raw).actions), () => undefined);
    }, delay));
  }, [addActions]);

  const fire = useCallback(async (target: TriggerTarget) => {
    const started = Date.now();
    if (inFlight.current || !canTrigger(lock, started)) return;
    inFlight.current = true;
    stopClaimReads();
    const requestId = newRequestId();
    dispatch({ type: "start", target, now: started });
    setRunning({ target, since: started });
    let cooldown = 0;
    let finished = false;
    const show = (outcome: TriggerOutcome) => {
      resultRef.current = outcome;
      setResult(outcome);
    };
    // Ends the request: result in place, buttons free, cooldown running. Called once.
    const finish = (outcome: TriggerOutcome) => {
      if (finished) return;
      finished = true;
      show(outcome);
      inFlight.current = false;
      setRunning(null);
      dispatch({ type: "finish", now: Date.now(), cooldownMs: cooldown });
    };
    const base = { target, since: started, requestId, errorText: null as string | null, code: null as string | null, responseRecords: [] as ActionRecord[], groupId: null as string | null };
    // A settled answer: a 200 by its own group, an explicit refusal as 「没有执行」; null when still unknown.
    const settledOutcome = (response: TriggerResult | null, failure: TriggerError | null): TriggerOutcome | null => {
      const kind = answerKind(response, failure);
      if (kind === "answered" && response) return { ...base, at: Date.now(), kind, responseRecords: response.actions, groupId: response.groupId };
      if (kind === "refused" && failure) return { ...base, at: Date.now(), kind, errorText: failure.text, code: failure.code };
      return null;
    };
    const unknown = (failure: TriggerError | null): TriggerOutcome =>
      ({ ...base, at: Date.now(), kind: "unknown", errorText: failure?.text ?? null, code: failure?.code ?? null });
    const plan = target === "all" ? planRef.current : planRef.current.filter((item) => item.target === target);
    const request = api.triggerAction(triggerBody(target, requestId)).then(
      (raw) => ({ response: adaptTriggerResult(raw), failure: null }),
      (error) => ({ response: null, failure: triggerErrorOf(error) }),
    );
    try {
      const deadline = new Promise<"deadline">((resolve) => setTimeout(() => resolve("deadline"), triggerDeadlineMs(target === "all", plan)));
      const settled = await Promise.race([request, deadline]);
      if (settled === "deadline") {
        // The panel's deadline passed: unknown, with cooldown; records with this request_id are claimed as they
        // appear, and an answer that still arrives settles it.
        cooldown = DEFAULT_COOLDOWN_MS;
        finish(unknown(null));
        startClaimReads(requestId);
        void request.then(({ response, failure }) => {
          if (response) addActions(response.actions);
          const late = settledOutcome(response, failure);
          if (late && resultRef.current?.requestId === requestId) show(late);
        });
        return;
      }
      const { response, failure } = settled;
      const known = settledOutcome(response, failure);
      if (known && response) {
        // 200: the answer names the group and its results; the log fills in anything newer for the same ids.
        addActions(response.actions);
        cooldown = response.minIntervalMs ?? DEFAULT_COOLDOWN_MS;
        finish(known);
        void withDeadline(ATTRIBUTION_READ_MS, (signal) => api.actions({ limit: 50 }, signal)).then((raw) => {
          addActions(groupRecords(adaptActionPage(raw).actions, response.groupId!));
        }, () => undefined);
        return;
      }
      if (known && failure) {
        // An explicit pre-dispatch refusal: nothing was sent.
        cooldown = failure.code === "rate_limited" ? failure.retryAfterMs ?? DEFAULT_COOLDOWN_MS : 0;
        finish(known);
        return;
      }
      // Unknown (no answer, 5xx, unreadable body): 「结果不明」 now, cooldown, and keep claiming by request_id.
      cooldown = failure?.retryAfterMs ?? DEFAULT_COOLDOWN_MS;
      finish(unknown(failure));
      startClaimReads(requestId);
    } finally {
      if (!finished) { finish(unknown(null)); startClaimReads(requestId); }
    }
  }, [lock, addActions, startClaimReads]);

  const onClick = (event: MouseEvent<HTMLButtonElement>, target: TriggerTarget) => {
    if (keyGuarded(focusedAt.current[target] ?? null, performance.now(), event.detail)) return;
    void fire(target);
  };

  const seconds = lockSecondsLeft(lock, now);
  const cooling = cooldownLeftMs(lock, now);
  // In flight: only 「正在触发…」 (other callers' actions belong to the log). Afterwards: this request's records.
  // Derived on every render: this click's records in the log (by request_id) merged with its 200 answer.
  const claimed = result ? claimRecords(actions.state.entries, result.requestId, result.responseRecords) : [];
  const live = resultRecords(running !== null, result ? claimed : null, actions.state.entries);
  useEffect(() => {
    if (result?.kind === "refused" && claimed.length) {
      console.warn(`手动触发被拒绝（${result.code}），但出现了带同一 request_id 的动作记录；以记录为准`, result.requestId);
    }
  }, [result?.kind, result?.requestId, result?.code, claimed.length]);
  const resultPlan = result ? (result.target === "all" ? plan : plan.filter((item) => item.target === result.target)) : [];
  const label = (target: TriggerTarget) => TRIGGER_TARGETS.find((t) => t.target === target)?.label ?? target;
  const summary = result && !running
    ? claimSummary({ kind: result.kind, group: result.target === "all", records: live, errorText: result.errorText, plan: resultPlan, since: result.since }, now)
    : null;
  const planText = plan.map((item) => actionName(item)).join("、");

  return (
    <Panel title="手动触发动作（拍摄用）" id="manual-trigger" className={`trigger-panel${lock.unlocked ? " unlocked" : ""}`}>
      <p className="trigger-note">
        按下后<strong>真实的主板会动起来</strong>：屏幕显示文字、舵机举手、扬声器出声。只在拍摄演示时使用；这是本页唯一会改变设备的操作。
      </p>
      <div className="trigger-row">
        <button type="button" role="switch" aria-checked={lock.unlocked} className="lock-switch" disabled={blocked}
          aria-describedby="trigger-lock-state"
          onClick={() => dispatch(lock.unlocked ? { type: "lock" } : { type: "unlock", now: Date.now() })}>
          <span className="lock-track" aria-hidden><span className="lock-thumb" /></span>
          解锁
        </button>
        <span id="trigger-lock-state" className={`lock-state${lock.unlocked ? " open" : ""}`} aria-live="polite">
          {blocked ? "已上锁，不能解锁" : !lock.unlocked ? "已上锁，打开开关后才能触发"
            : lock.running ? "执行中，结束后重新开始计时"
            : <>已解锁，<span className="num">{seconds}</span> 秒无操作后自动上锁</>}
        </span>
      </div>
      {blocked && <div className="trigger-blocked" role="status">{reason}</div>}
      {!blocked && notes.map((note) => <div key={note} className="trigger-note-warn small" role="status">{note}</div>)}
      <div className="trigger-buttons" role="group" aria-label="手动触发">
        {TRIGGER_TARGETS.map(({ target, label: text, hint }) => {
          const why = targetReason(target, signals, plan);
          const disabled = !lock.unlocked || blocked || lock.running !== null || cooling > 0 || why !== null;
          const busy = lock.running === target;
          const title = target === "all" ? `按顺序：${planText}${fromService ? "" : "（服务没有给出整组计划，按默认三项）"}` : hint;
          return (
            <span key={target} className="trigger-item">
              <button type="button" className={`button trigger-button${target === "all" ? " all" : ""}`}
                disabled={disabled} aria-busy={busy || undefined}
                aria-describedby={target === "all" && (why || willSkip) ? "trigger-all-note" : undefined}
                title={why ?? (lock.unlocked ? title : "先打开「解锁」开关")}
                onFocus={() => { focusedAt.current[target] = performance.now(); }}
                onKeyDown={(event) => { if (event.repeat) event.preventDefault(); }}
                onClick={(event) => onClick(event, target)}>
                {busy && <span className="spinner small" aria-hidden />}
                {text}
                {why && target !== "all" && <span className="small muted">（{why.replace(/。$/, "")}）</span>}
              </button>
              {target === "all" && (why || willSkip) && !blocked && (
                <span id="trigger-all-note" className={`small ${why ? "muted" : "trigger-skip"}`}>{why ? why.replace(/。$/, "") : willSkip}</span>
              )}
            </span>
          );
        })}
        <span className="trigger-wait small muted" aria-live="polite">
          {lock.running ? `正在触发${label(lock.running)}…`
            : cooling >= COOLDOWN_SHOWN_FROM_MS && lock.unlocked ? <>冷却中，<span className="num">{(Math.floor(cooling / 100) / 10).toFixed(1)}</span> 秒后可再次触发</> : null}
        </span>
      </div>
      <div className="trigger-result" role="status" aria-live="polite">
        {summary && result && (
          <>
            <span className={`tone-${summary.tone}`}>
              <span className={`outcome-mark om-${summary.tone === "ok" ? "ok" : summary.tone === "bad" ? "failed" : summary.tone === "warn" ? "no_result" : "skipped"}`} aria-hidden />
              {summary.title.startsWith("整组") ? summary.title : `${label(result.target)}：${summary.title}`}
            </span>
            {!summary.executed && result.kind === "refused" && result.code && <code className="mono code-soft">{result.code}</code>}
            <span className="small muted"><Time ms={result.at} now={now} relative /></span>
          </>
        )}
        {live.length > 0 && (
          <span className="trigger-live">
            {live.map((action) => (
              <span key={action.id} className="trigger-chip">
                {actionName(action)} <OutcomeText outcome={outcomeOf(action, now)} error={action.error} />
              </span>
            ))}
          </span>
        )}
        {!running && (result?.groupId ?? live[0]?.groupId) && <span className="small muted">group <Id value={result?.groupId ?? live[0]?.groupId} keep={10} /></span>}
      </div>
    </Panel>
  );
}
