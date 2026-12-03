import { channelsText, omittedSummary, omittedTitle, reasonCode, reasonLabel } from "../lib/outputs";
import { own, has } from "../lib/lookup";
import {
  Fragment, useCallback, useEffect, useMemo, useReducer, useRef, useState, type KeyboardEvent, type MouseEvent,
} from "react";
import { api } from "../api/client";
import { useNow, useStore } from "../store";
import { Badge, Empty, ErrorLine, Id, JsonView, Loading, Panel, Segmented, Time } from "../components/ui";
import {
  OUTCOME_LABELS, OUTCOME_TONES, SKIP_REASON, TRIGGER_TARGETS, actionCode, actionName, actionsOf, adaptActionPage,
  adaptTriggerResult, detailLine, detailText, errorText, filterActions, formatMs, freezeActions, groupActions, holdNewerActions,
  groupRecordsOf, ATTRIBUTION_READ_MS, CLAIM_READS_MS, canRetrySame, claimRecords, clickBody, claimSummary, isProblem, manualGroupOf, outcomeOf, triggerDeadlineMs, answerKind, groupRecords, newRequestId, triggerErrorOf,
  type ActionCutoff, type ActionGroup, type ActionRecord, type ClaimKind, type Outcome, type TriggerError, type TriggerResult, type TriggerTarget,
} from "../lib/actions";
import {
  DEFAULT_COOLDOWN_MS, blockNotes, blockReason, canTrigger, cooldownLeftMs, groupReadiness, keyGuarded, lockReducer,
  lockSecondsLeft, lockedState, skipNote, targetReason,
} from "../lib/trigger";
import type { Device, Signal } from "../lib/devices";
import { hrefForDecision, sharedValue, useShared } from "../lib/route";
import {
  DEFAULT_PARAMS, DISPLAY_HOLD, DISPLAY_LINE_MAX, EXPRESSIONS, EXPRESSION_SECONDS, GESTURE_HOLD, UNCONFIGURED_HINT, VOLUME_PERCENT,
  buttonReason, checkLine, cooldownText, displayable, lineProblem, paramsBody, receiptOf, screenReason,
  type Expression, type ManualParams, type ScreenMode,
} from "../lib/manualControl";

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
              <td className="pre-line">{detailText(action.detail) ?? <span className="muted">—</span>}</td>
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
  // Groups that sent nothing have one group-level entry instead of action rows; they are never a failure.
  const allGroups = useMemo(() => groupRecordsOf(actions.state), [actions.state]);
  const filtered = filterActions(all, filter, now);
  const filteredGroups = filter.problemsOnly ? [] : allGroups;
  const { shown, held: heldActions } = holdNewerActions(filtered, cutoff);
  const { shown: shownGroups, held: heldGroups } = holdNewerActions(filteredGroups, cutoff);
  const held = heldActions + heldGroups;
  const groups = groupActions(shown, shownGroups);
  const problems = filterActions(all, { problemsOnly: true }, now).length;
  const total = all.length + allGroups.length;

  // Same as the decision feed: while the reader is in the list, new actions are counted instead of inserted.
  const reading = !atTop || hover || focusWithin || open.size > 0;
  const shownRef = useRef<{ id: string; tsMs: number }[]>(shown);
  shownRef.current = [...shown, ...shownGroups];
  useEffect(() => {
    if (reading) setCutoff((current) => current ?? freezeActions(shownRef.current));
    else setCutoff(null);
  }, [reading]);
  // A filter change shows what the filter selects, frozen again from there.
  useEffect(() => {
    setCutoff((current) => (current ? freezeActions([
      ...filterActions(actionsOf(actions.state), filter, Date.now()), ...(filter.problemsOnly ? [] : groupRecordsOf(actions.state)),
    ]) : null));
  },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [filter.problemsOnly]);

  const showNew = () => {
    setOpen(new Set());
    setCutoff(reading ? freezeActions([...filtered, ...filteredGroups]) : null);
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
  } else if (total === 0) {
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
            if (!group.items.length && group.suppressed) {
              return <SuppressedGroupRows key={group.key} group={group} now={now} expanded={open.has(group.suppressed.id)}
                onToggle={() => toggle(group.suppressed!.id)} onKey={(event) => onKey(event, group.suppressed!.id)} />;
            }
            const omitted = group.audit?.suppressed ?? [];
            const span = group.items.length + group.items.filter((a) => open.has(a.id)).length + (omitted.length ? 1 : 0);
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
                        <td className="clip-cell" title={detailText(action.detail) ?? undefined}>{detailLine(action.detail) ?? <span className="muted">—</span>}</td>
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
                              <div className="action-detail-full"><span className="muted">内容：</span><span className="pre-line">{detailText(action.detail)}</span></div>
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
                {omitted.length > 0 && (
                  <tr className="action-omitted">
                    <td />
                    <td colSpan={4} className="small" title={omittedTitle(omitted)}>
                      <span className="omitted-text">{omittedSummary(omitted)}</span>
                    </td>
                  </tr>
                )}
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
      {actions.loaded && total > 0 && (
        <div className="small muted table-foot">
          显示 <span className="num">{shown.length + shownGroups.length}</span> / <span className="num">{total}</span> 条。点一行或按 Enter 展开完整内容、错误原文和原始 JSON。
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

/**
 * A group that sent nothing to the board: its group-level entry (status suppressed) stands in for the action rows.
 * One row says what was planned and that none of it went out; the line under it says why, as for other groups.
 */
function SuppressedGroupRows({ group, now, expanded, onToggle, onKey }: {
  group: ActionGroup; now: number; expanded: boolean; onToggle: () => void; onKey: (event: KeyboardEvent<HTMLTableRowElement>) => void;
}) {
  const record = group.suppressed!;
  const audit = group.audit;
  const planned = audit?.planned ?? [];
  const omitted = audit?.suppressed ?? [];
  // Without channel fields (an empty plan) the entry's own reason codes say why.
  const why = omitted.length ? omittedSummary(omitted)
    : record.reasons.length ? `没有下发：${record.reasons.map(reasonLabel).join("；")}` : "没有下发";
  const whyTitle = omitted.length ? omittedTitle(omitted) : record.reasons.map(reasonCode).join("；") || undefined;
  return (
    <tbody className="action-group group-suppressed">
      <tr id={`action-${record.id}`} className={`action-row out-suppressed clickable${expanded ? " selected" : ""}`} tabIndex={0}
        aria-expanded={expanded} title={expanded ? "收起" : "展开原始 JSON"}
        onClick={() => { if (!window.getSelection()?.toString()) onToggle(); }} onKeyDown={onKey}>
        <td className="nowrap">
          <span className="caret" aria-hidden>{expanded ? "▾" : "▸"}</span>
          <Time ms={record.tsMs} now={now} />
        </td>
        <td rowSpan={expanded ? 3 : 2} className="group-cell"><TriggerMark trigger={group.trigger} /></td>
        <td className="clip-cell"><span className="action-name">整组没有下发</span></td>
        <td className="clip-cell" title={planned.length ? `本来要发：${channelsText(planned)}` : "动作组没有配置通道"}>
          {planned.length ? <>本来要发 {channelsText(planned)}</> : <span className="muted">没有通道</span>}
        </td>
        <td className="nowrap">
          <span className="outcome tone-muted"><span className="outcome-mark om-skipped" aria-hidden />省掉</span>
        </td>
        <td className="nowrap num">—</td>
        <td rowSpan={expanded ? 3 : 2} className="group-cell">
          {group.decisionId ? (
            <a href={hrefForDecision(group.decisionId)} title={`在监控页打开决策 ${group.decisionId}`}>打开决策</a>
          ) : <span className="muted">—</span>}
        </td>
      </tr>
      {expanded && (
        <tr className="action-raw">
          <td />
          <td colSpan={4}><JsonView value={record.raw} /></td>
        </tr>
      )}
      <tr className="action-omitted">
        <td />
        <td colSpan={4} className="small" title={whyTitle}>
          <span className="omitted-text">{why}</span>
        </td>
      </tr>
    </tbody>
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
  /** HTTP status of a failed request; null for no HTTP answer (or none yet). */
  status: number | null;
  /** The panel's deadline passed before the answer. */
  deadline: boolean;
  groupId: string | null;
  /** The request's parameters, so 「重试」 sends the same click again. */
  parameters: Record<string, unknown>;
  /** The service's `replayed` flag: this 200 is the first attempt's answer returned again, not a new run. */
  replayed: boolean;
}

/**
 * Retry copy. The service recognises a request_id only while its in-process cache holds it, and does not guarantee
 * de-duplication across a restart: neither line promises that the board will not move again.
 */
export const REPLAYED_TEXT = "这次请求已执行过，显示的是第一次的结果。";
export const RETRY_HINT = "带同一个请求编号重发：服务认出执行过的请求时只返回第一次的结果；服务重启后可能再次执行。";

export function ManualTrigger({ main, signals, devicesLoaded, devicesPhase, devicesUpdatedAt }: {
  main: Device | undefined; signals: Signal[]; devicesLoaded: boolean; devicesPhase: string; devicesUpdatedAt: number | null;
}) {
  const { actions, addActions, config, connection } = useStore();
  const [lock, dispatch] = useReducer(lockReducer, undefined, lockedState);
  const [params, setParams] = useState<ManualParams>(DEFAULT_PARAMS);
  const [result, setResult] = useState<TriggerOutcome | null>(null);
  const resultRef = useRef<TriggerOutcome | null>(null);
  const [running, setRunning] = useState<{ target: TriggerTarget; since: number } | null>(null);
  const now = useNow(250);
  const inFlight = useRef(false);
  const focusedAt = useRef<Record<string, number>>({});
  const receiptNodes = useRef<Partial<Record<TriggerTarget, HTMLDivElement | null>>>({});
  const pendingFocus = useRef<{ target: TriggerTarget; from: HTMLButtonElement } | null>(null);
  const { plan, fromService } = manualGroupOf(config.value);
  const planRef = useRef(plan);
  planRef.current = plan;
  const blockInput = {
    actionsPhase: actions.phase, devicesLoaded, devicesPhase, main, signals, streamOpen: connection.status === "open", devicesUpdatedAt, now,
  };
  // Without the action key the service cannot send anything: the block explains that instead of showing controls.
  const unconfigured = config.value?.manual_actions_configured === false;
  const configUnavailable = config.value === null;
  const reason = blockReason(blockInput);
  const notes = blockNotes(blockInput);
  const blocked = reason !== null || unconfigured || configUnavailable;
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
  useEffect(() => {
    const request = pendingFocus.current;
    if (!request) return;
    pendingFocus.current = null;
    if (document.activeElement === request.from || document.activeElement === document.body) {
      receiptNodes.current[request.target]?.focus();
    }
  }, [running, result]);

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

  /**
   * One click, or with `retryOf` a retry of that click: the same target, parameters and request_id, so the service
   * answers with the first attempt's group if it already ran (contract: request_id is idempotent for 60 s).
   */
  const fire = useCallback(async (target: TriggerTarget, parameters: Record<string, unknown>, focusFrom: HTMLButtonElement | null, retryOf: TriggerOutcome | null = null) => {
    const sentAt = Date.now();
    if (inFlight.current || !canTrigger(lock, sentAt)) return;
    if (retryOf && !canRetrySame(retryOf.kind, false, retryOf.since, sentAt)) return;
    inFlight.current = true;
    stopClaimReads();
    resultRef.current = null;
    const started = retryOf ? retryOf.since : sentAt;
    const requestId = retryOf ? retryOf.requestId : newRequestId();
    pendingFocus.current = focusFrom ? { target, from: focusFrom } : null;
    dispatch({ type: "start", target, now: sentAt });
    setRunning({ target, since: sentAt });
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
    const base = {
      target, since: started, requestId, errorText: null as string | null, code: null as string | null, status: null as number | null,
      deadline: false, responseRecords: [] as ActionRecord[], groupId: null as string | null, parameters, replayed: false,
    };
    // A settled answer: a 200 by its own group, an explicit refusal as 「没有执行」; null when still unknown.
    const settledOutcome = (response: TriggerResult | null, failure: TriggerError | null): TriggerOutcome | null => {
      const kind = answerKind(response, failure);
      if (kind === "answered" && response) {
        // The service says it returned the first attempt's answer (`replayed`): shown as that result, at its time.
        const replayed = response.replayed;
        const at = replayed ? started : Date.now();
        return { ...base, at, kind, responseRecords: response.actions, groupId: response.groupId, replayed };
      }
      if (kind === "refused" && failure) return { ...base, at: Date.now(), kind, errorText: failure.text, code: failure.code, status: failure.status };
      return null;
    };
    const unknown = (failure: TriggerError | null, deadline = false): TriggerOutcome =>
      ({ ...base, at: Date.now(), kind: "unknown", errorText: failure?.text ?? null, code: failure?.code ?? null, status: failure?.status ?? null, deadline });
    const plan = target === "all" ? planRef.current : planRef.current.filter((item) => item.target === target);
    const request = api.triggerAction(clickBody(target, requestId, parameters)).then(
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
        const timedOut = unknown(null, true);
        finish(timedOut);
        startClaimReads(requestId);
        void request.then(({ response, failure }) => {
          if (response) addActions(response.actions);
          // A retry shares this request_id, but owns a different receipt.
          if (resultRef.current !== timedOut) return;
          const late = settledOutcome(response, failure);
          if (!late) return;
          if (failure?.code === "rate_limited") {
            dispatch({ type: "extend-cooldown", now: late.at, cooldownMs: failure.retryAfterMs ?? DEFAULT_COOLDOWN_MS });
          }
          show(late);
        });
        return;
      }
      const { response, failure } = settled;
      const known = settledOutcome(response, failure);
      if (known && response) {
        // 200: the answer names the group and its results; the log fills in anything newer for the same ids.
        addActions(response.actions);
        // A replayed answer moved nothing now: only what is left of the first attempt's interval applies.
        const interval = response.minIntervalMs ?? DEFAULT_COOLDOWN_MS;
        cooldown = known.replayed ? Math.max(0, started + interval - Date.now()) : interval;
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

  const retry = (event: MouseEvent<HTMLButtonElement>) => {
    const previous = resultRef.current;
    if (!previous) return;
    const focusFrom = event.detail === 0 && event.currentTarget === document.activeElement ? event.currentTarget : null;
    void fire(previous.target, previous.parameters, focusFrom, previous);
  };

  const onClick = (event: MouseEvent<HTMLButtonElement>, target: TriggerTarget) => {
    if (keyGuarded(focusedAt.current[target] ?? null, performance.now(), event.detail)) return;
    const focusFrom = event.detail === 0 && event.currentTarget === document.activeElement ? event.currentTarget : null;
    void fire(target, paramsBody(target, params), focusFrom);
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
  const receipt = result && summary
    ? receiptOf({ kind: result.kind, code: result.code, status: result.status, errorText: result.errorText, deadline: result.deadline, summary })
    : null;
  const planText = plan.map((item) => actionName(item)).join("、");
  const coolSource = result?.kind === "refused" && result.code === "rate_limited" ? "service" : "interval";
  const showCooling = lock.unlocked && !lock.running && cooling >= COOLDOWN_SHOWN_FROM_MS;

  const displayWhy = screenReason(params);
  const reasonOf = (target: TriggerTarget) => buttonReason({
    target, unlocked: lock.unlocked, blocked, running: lock.running, coolingMs: cooling,
    outputWhy: blocked ? null : targetReason(target, signals, plan), paramWhy: target === "oled" ? displayWhy : null,
  }, label);
  const setLine = (index: 0 | 1, value: string) =>
    setParams((current) => ({ ...current, lines: index === 0 ? [value, current.lines[1]] : [current.lines[0], value] }));

  // 「重试这次点击」: only while the answer is unknown and the service still knows the request_id.
  const retryable = !!result && !running && !!receipt && (receipt.kind === "network" || receipt.kind === "unknown")
    && canRetrySame(result.kind, summary?.executed ?? false, result.since, now);
  const retryWhy = blocked ? "主板暂不可用，原因见上方" : !lock.unlocked ? "先打开「解锁」" : cooling > 0 ? "冷却中" : null;

  // The receipt of the last click sits where that click happened: under 「整组提醒」 or inside the output's card.
  const receiptView = (target: TriggerTarget) => {
    // Keep the receipt in the keyboard flow when the triggering button becomes disabled.
    const ref = (node: HTMLDivElement | null) => { receiptNodes.current[target] = node; };
    if (running?.target === target) {
      return (
        <div ref={ref} tabIndex={-1} className="mc-receipt" role="status" aria-live="polite">
          <span className="spinner small" aria-hidden /><span className="muted">已发送，等待主板回执…</span>
        </div>
      );
    }
    if (!receipt || !result || result.target !== target) return <div ref={ref} tabIndex={-1} className="mc-receipt" role="status" aria-live="polite" />;
    return (
      <div ref={ref} tabIndex={-1} className={`mc-receipt has-result tone-${receipt.tone}-soft`} role="status" aria-live="polite" data-kind={receipt.kind}>
        <div className="mc-receipt-head">
          <span className={`badge badge-${receipt.tone === "muted" ? "state-unknown" : receipt.tone}`}>
            <span className={`outcome-mark om-${receipt.tone === "ok" ? "ok" : receipt.tone === "bad" ? "failed" : receipt.tone === "warn" ? "no_result" : "skipped"}`} aria-hidden />
            {receipt.badge}
          </span>
          <span className="mc-receipt-title">{receipt.title}</span>
          {result.kind === "refused" && result.code && (
            <code className="mono code-soft">{result.code === "invalid_parameters" ? `HTTP ${result.status ?? 422}` : result.code}</code>
          )}
          <span className="small muted mc-receipt-time"><Time ms={result.at} now={now} relative /></span>
        </div>
        {receipt.hint && <p className="mc-receipt-hint small">{receipt.hint}</p>}
        {result.replayed && receipt.kind !== "network" && receipt.kind !== "unknown" && (
          <p className="mc-receipt-hint small">{REPLAYED_TEXT}</p>
        )}
        {retryable && (
          <div className="mc-retry">
            <button type="button" className="button compact" disabled={retryWhy !== null}
              aria-describedby={retryWhy ? "mc-retry-why" : undefined} onClick={retry}>重试这次点击</button>
            <span id="mc-retry-why" className="small muted">
              {retryWhy ?? RETRY_HINT}
            </span>
          </div>
        )}
        {live.length > 0 && (
          <span className="trigger-live">
            {live.map((action) => (
              <span key={action.id} className="trigger-chip">
                {actionName(action)} <OutcomeText outcome={outcomeOf(action, now)} error={action.error} />
              </span>
            ))}
            {(result.groupId ?? live[0]?.groupId) && <span className="small muted">group <Id value={result.groupId ?? live[0]?.groupId} keep={10} /></span>}
          </span>
        )}
      </div>
    );
  };

  const triggerButton = (target: TriggerTarget, text: string, primary = false) => {
    const why = reasonOf(target);
    const busy = lock.running === target;
    const whyId = `mc-why-${target}`;
    return (
      <div className="mc-action">
        <button type="button" className={`button trigger-button${primary ? " primary mc-primary" : ""}`}
          disabled={why !== null} aria-busy={busy || undefined} aria-describedby={why ? whyId : undefined}
          onFocus={() => { focusedAt.current[target] = performance.now(); }}
          onKeyDown={(event) => { if (event.repeat) event.preventDefault(); }}
          onClick={(event) => onClick(event, target)}>
          {busy && <span className="spinner small" aria-hidden />}
          {text}
        </button>
        {why && <span id={whyId} className="mc-why small">{why}</span>}
      </div>
    );
  };

  const outputBadge = (target: TriggerTarget) => {
    if (blocked) return null;
    const why = targetReason(target, signals, plan);
    return why ? <span className="badge badge-warn">未就绪</span> : <span className="badge badge-ok">就绪</span>;
  };

  return (
    <Panel title="手动控制" id="manual-trigger" className={`trigger-panel${lock.unlocked ? " unlocked" : ""}`}
      actions={<span className="badge badge-manual">会让真实主板动起来</span>}>
      <p className="trigger-note">
        按下后<strong>真实的主板会动起来</strong>：屏幕显示表情或文字、舵机举手、扬声器出声。这是本页唯一会改变设备的地方，只在拍摄演示时使用。
      </p>
      {configUnavailable ? (
        config.error ? <ErrorLine>{config.error}</ErrorLine> : <Loading />
      ) : unconfigured ? (
        <div className="mc-unconfigured" role="status">
          <strong>手动控制暂时用不了：服务没有主板的动作口令。</strong>
          <p>即使主板在线，没有口令服务也不能向它下发任何动作。{UNCONFIGURED_HINT}</p>
          <p className="small muted">口令同步后这里会出现解锁开关、整组提醒和三个输出的控制。</p>
        </div>
      ) : (
        <>
          <div className="trigger-row">
            <button type="button" role="switch" aria-checked={lock.unlocked} className="lock-switch" disabled={blocked}
              aria-describedby="trigger-lock-state"
              onClick={() => dispatch(lock.unlocked ? { type: "lock" } : { type: "unlock", now: Date.now() })}>
              <span className="lock-track" aria-hidden><span className="lock-thumb" /></span>
              解锁
            </button>
            <span id="trigger-lock-state" className={`lock-state${lock.unlocked ? " open" : ""}`} aria-live="polite">
              {blocked ? "已上锁，不能解锁" : !lock.unlocked ? "已上锁，打开开关后才能触发"
                : lock.running ? `正在触发${label(lock.running)}，结束后重新计时`
                : <>已解锁，<span className="num">{seconds}</span> 秒无操作后自动上锁</>}
            </span>
            {showCooling && (
              <span className={`mc-cooldown${coolSource === "service" ? " service" : ""}`} role="timer" aria-live="off">
                <span className="mc-cooldown-text small">{cooldownText(coolSource, cooling, lock.cooldownMs)}</span>
                <span className="mc-cooldown-bar" aria-hidden>
                  <span style={{ transform: `scaleX(${lock.cooldownMs ? cooling / lock.cooldownMs : 0})` }} />
                </span>
              </span>
            )}
          </div>
          {blocked && <div className="trigger-blocked" role="status">{reason}</div>}
          {!blocked && notes.map((note) => <div key={note} className="trigger-note-warn small" role="status">{note}</div>)}

          <div className="mc-group">
            <div className="mc-group-main">
              {triggerButton("all", "整组提醒", true)}
              <p className="mc-group-text small">
                预设的短休息提醒，不用下方参数。按顺序：{planText}
                {fromService ? "" : "（服务没有给出整组计划，按默认三项）"}
                {willSkip && !blocked && <span className="trigger-skip">。{willSkip}</span>}
              </p>
            </div>
            {receiptView("all")}
          </div>

          <div className="mc-cards">
            <section className="mc-card" aria-labelledby="mc-oled-title">
              <header className="mc-card-head"><h3 id="mc-oled-title">屏幕</h3>{outputBadge("oled")}</header>
              <Segmented<ScreenMode> label="屏幕内容" value={params.screen}
                onChange={(screen) => setParams((p) => ({ ...p, screen }))}
                options={[{ value: "expression", label: "表情" }, { value: "text", label: "文字" }]} />
              <OledPreview lines={params.lines} expression={params.screen === "expression" ? params.expression : null} />
              {params.screen === "expression" ? (
                <>
                  <div className="mc-field">
                    <span className="mc-field-label">表情</span>
                    <Segmented<Expression> label="表情" value={params.expression}
                      onChange={(expression) => setParams((p) => ({ ...p, expression }))}
                      options={EXPRESSIONS.map(({ id, label: text }) => ({ value: id, label: text }))} />
                  </div>
                  <p className="mc-card-text small">每次播放 {EXPRESSION_SECONDS} 秒，时长由主板固定。表情和文字一次只能发一种。</p>
                </>
              ) : (
                <>
                  {([0, 1] as const).map((index) => {
                    const check = checkLine(params.lines[index]);
                    const problem = lineProblem(check);
                    const id = `mc-line-${index}`;
                    return (
                      <div key={index} className="mc-field">
                        <div className="mc-field-row">
                          <label htmlFor={id}>第 {index + 1} 行</label>
                          <span className={`mc-count num${check.over ? " tone-bad" : ""}`} aria-hidden>{check.count}/{DISPLAY_LINE_MAX}</span>
                        </div>
                        <input id={id} type="text" value={params.lines[index]} spellCheck={false} autoComplete="off"
                          aria-invalid={!check.ok || undefined} aria-describedby={`${id}-note`}
                          onChange={(event) => setLine(index, event.target.value)} />
                        <span id={`${id}-note`} className={`mc-field-note small${problem ? " tone-bad" : " muted"}`}>
                          {problem ?? <span className="sr-only">{check.count} / {DISPLAY_LINE_MAX} 个字符</span>}
                        </span>
                      </div>
                    );
                  })}
                  <RangeField id="mc-display-hold" label="显示时长" value={params.displaySeconds} {...DISPLAY_HOLD}
                    text={`${params.displaySeconds} 秒`} onChange={(value) => setParams((p) => ({ ...p, displaySeconds: value }))} />
                </>
              )}
              {triggerButton("oled", params.screen === "expression" ? "播放表情" : "显示到屏幕")}
              {receiptView("oled")}
            </section>

            <section className="mc-card" aria-labelledby="mc-servo-title">
              <header className="mc-card-head"><h3 id="mc-servo-title">舵机</h3>{outputBadge("servo")}</header>
              <p className="mc-card-text small">举手，保持一段时间后放下。</p>
              <RangeField id="mc-gesture-hold" label="举手保持" value={params.gestureSeconds} {...GESTURE_HOLD}
                text={params.gestureSeconds === 0 ? "0 秒（举起即放下）" : `${params.gestureSeconds} 秒`}
                onChange={(value) => setParams((p) => ({ ...p, gestureSeconds: value }))} />
              {triggerButton("servo", "举手")}
              {receiptView("servo")}
            </section>

            <section className="mc-card" aria-labelledby="mc-speaker-title">
              <header className="mc-card-head"><h3 id="mc-speaker-title">扬声器</h3>{outputBadge("speaker")}</header>
              <p className="mc-card-text small">播放一声提示音。</p>
              <RangeField id="mc-volume" label="音量" value={params.volumePercent} {...VOLUME_PERCENT}
                text={params.volumePercent === 0 ? "0%（静音）" : `${params.volumePercent}%`}
                onChange={(value) => setParams((p) => ({ ...p, volumePercent: value }))} />
              {triggerButton("speaker", "播放提示音")}
              {receiptView("speaker")}
            </section>
          </div>
        </>
      )}
    </Panel>
  );
}

const EXPRESSION_NAMES: Record<Expression, string> = Object.fromEntries(EXPRESSIONS.map(({ id, label }) => [id, label])) as Record<Expression, string>;

/**
 * The board's 128 × 32 screen: two rows of 16 cells for text, with a character the screen cannot show marked in
 * place; or a sketch of the chosen expression (the eyes' size and spacing follow firmware/main/oled_eyes.py, the
 * shapes are only a hint of RoboEyes' moods).
 */
export function OledPreview({ lines, expression = null }: { lines: readonly string[]; expression?: Expression | null }) {
  if (expression) {
    return (
      <div className="oled oled-eyes" role="img" aria-label={`屏幕预览：表情「${EXPRESSION_NAMES[expression]}」`} data-expression={expression}>
        <OledEyes expression={expression} />
      </div>
    );
  }
  const label = `屏幕预览：${lines.map((line, index) => `第 ${index + 1} 行 ${line || "空"}`).join("，")}`;
  return (
    <div className="oled" role="img" aria-label={label}>
      {lines.map((line, row) => {
        const chars = [...line];
        const extra = chars.length - DISPLAY_LINE_MAX;
        return (
          <div key={row} className="oled-row">
            {Array.from({ length: DISPLAY_LINE_MAX }, (_, index) => {
              const char = chars[index];
              const bad = char !== undefined && !displayable(char);
              // The board cannot draw it: a marked 「?」 cell (a wide glyph would not fit one cell anyway).
              return <span key={index} className={`oled-cell${bad ? " bad" : ""}`}>{bad ? "?" : char === undefined || char === " " ? "\u00a0" : char}</span>;
            })}
            {extra > 0 && <span className="oled-over num">+{extra}</span>}
          </div>
        );
      })}
    </div>
  );
}

/** Two 28 × 24 eyes, 12 apart, centred on 128 × 32. Happy cuts the lower lids up; tired drops the outer upper lids. */
function OledEyes({ expression }: { expression: Expression }) {
  const eyes = [{ x: 30, side: -1 }, { x: 70, side: 1 }];
  const y = 4, w = 28, h = 24;
  return (
    <svg viewBox="0 0 128 32" className="oled-svg" aria-hidden focusable="false">
      {eyes.map(({ x, side }) => (
        <g key={x} className="oled-eye">
          <rect x={x} y={y} width={w} height={h} rx={6} fill="currentColor" />
          {expression === "happy" && <ellipse cx={x + w / 2} cy={y + h + 5} rx={w * 0.72} ry={14} className="oled-lid" />}
          {expression === "tired" && (
            <polygon className="oled-lid"
              points={side < 0 ? `${x - 1},${y - 1} ${x + w + 1},${y - 1} ${x - 1},${y + h * 0.55}` : `${x - 1},${y - 1} ${x + w + 1},${y - 1} ${x + w + 1},${y + h * 0.55}`} />
          )}
        </g>
      ))}
    </svg>
  );
}

function RangeField({ id, label, value, min, max, step, text, onChange }: {
  id: string; label: string; value: number; min: number; max: number; step: number; text: string; onChange: (value: number) => void;
}) {
  return (
    <div className="mc-field">
      <div className="mc-field-row">
        <label htmlFor={id}>{label}</label>
        <span className="mc-value num">{text}</span>
      </div>
      <input id={id} type="range" min={min} max={max} step={step} value={value} aria-valuetext={text}
        onChange={(event) => onChange(event.target.valueAsNumber)} />
      <span className="mc-range-ends small muted num" aria-hidden><span>{min}</span><span>{max}</span></span>
    </div>
  );
}
