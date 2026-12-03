import type { StreamEvent } from "../api/types";
import { own } from "./lookup";
import { mergeAudits, outputAuditOf, type OutputAudit } from "./outputs";
/**
 * Board actions: OLED display, servo, speaker. GET /dashboard/actions, the action_result stream event, the `actions`
 * array on decision records and POST /dashboard/actions/test.
 *
 * Shapes follow docs/dashboard-service-contract.md, 「动作与回执」. Everything that depends on the wire shape is in this
 * file (Wire* types, adaptAction*, adaptTriggerResult, triggerErrorOf and the constants below); the pages only read
 * the models.
 */

import { ApiError } from "../api/client";

// ---------------------------------------------------------------------------------------------------------------
// Wire shape

/**
 * One action. The same action_id is published twice: when it is sent to the board (result null) and when it ends
 * (result set). The later event wins by seq; a finished record is never replaced by an unfinished one.
 */
export interface WireAction {
  action_id: string;
  /** When the action was sent to the board, Unix ms. */
  ts_ms: number;
  /** Which output: oled, servo or speaker; matches the signal rows of the same id. */
  target: string;
  /** What it did: display, gesture, sound or voice (voice is a speaker kind, off by default). */
  kind?: string | null;
  /** decision or manual. */
  trigger?: string | null;
  /** The decision that caused it; null for manual triggers. */
  decision_id?: string | null;
  /** Shared by the actions of one reminder (one decision or one manual 「整组提醒」). */
  group_id?: string | null;
  /** null while sent and not finished; then ok, failed, timeout or skipped. Board busy / expired come as failed. */
  result?: string | null;
  /** Error text or code, e.g. busy, expired, or the board's own message. */
  error?: string | null;
  duration_ms?: number | null;
  /** What the action showed or played: the screen's two lines (separated by "\n"), the sound name, the spoken text. */
  detail?: string | null;
  /** Longest time from the request to a final result; the service records `timeout` itself when it passes. */
  timeout_ms?: number | null;
  /** The panel click that produced it, when the request carried one (announced; null otherwise). */
  request_id?: string | null;
}

/**
 * A group whose every channel was left out (focus mode, voice off, board offline before anything was sent, an empty
 * plan): nothing reached the board, so it has no action rows. The service stores one group-level entry for it, listed
 * among the actions of GET /dashboard/actions and published as the `action_group` stream event.
 */
export interface WireSuppressedGroup {
  group_id: string;
  status: "suppressed";
  /** When the entry was published, Unix ms (the event's ts_ms). */
  published_ms: number;
  /** The distinct suppression reasons in plan order, joined with 「, 」; `no_planned_outputs` for an empty plan. */
  reason: string;
  decision_id?: string | null;
  request_id?: string | null;
}

/** GET /dashboard/actions → {as_of_seq, actions, next_cursor}. Query: limit, cursor, decision_id. */
export interface WireActionPage {
  as_of_seq?: number | null;
  /** Action rows and group-level entries (status suppressed), newest first. */
  actions: (WireAction | WireSuppressedGroup)[];
  /** Opaque cursor for older actions; null when there are none. */
  next_cursor?: string | null;
}

/** POST /dashboard/actions/test → {group_id, actions, min_interval_ms, replayed}. */
export interface WireTriggerResult {
  group_id: string;
  actions: WireAction[];
  min_interval_ms?: number | null;
  /** True when the service recognised the request_id and returned the first attempt's answer. */
  replayed?: boolean;
}

// ---------------------------------------------------------------------------------------------------------------
// Constants

export const ACTION_TARGETS = ["oled", "servo", "speaker"] as const;
export type ActionTarget = (typeof ACTION_TARGETS)[number];
export type TriggerTarget = ActionTarget | "all";

export const TARGET_LABELS: Record<string, string> = { oled: "屏幕", servo: "舵机", speaker: "扬声器" };
export const KIND_LABELS: Record<string, string> = { display: "显示", gesture: "举手", sound: "提示音", voice: "语音" };
export const TRIGGER_LABELS: Record<string, string> = { decision: "决策", manual: "手动" };

export type Outcome = "ok" | "failed" | "timeout" | "skipped" | "running" | "no_result";
export const OUTCOME_LABELS: Record<Outcome, string> = {
  ok: "成功", failed: "失败", timeout: "超时", skipped: "跳过", running: "执行中", no_result: "未收到结果",
};
export const OUTCOME_TONES: Record<Outcome, "ok" | "bad" | "warn" | "muted"> = {
  ok: "ok", failed: "bad", timeout: "warn", skipped: "muted", running: "muted", no_result: "warn",
};

/** Error codes on failed actions with a readable explanation; others are shown as sent. */
/** Short reason after 「跳过」 in results: 「跳过（未初始化）」. */
export const SKIP_REASON: Record<string, string> = { not_initialized: "未初始化", previous_action_failed: "前一步失败" };

export const ACTION_ERROR_TEXT: Record<string, string> = {
  not_initialized: "这个输出在主板上没有初始化成功，已跳过",
  busy: "主板正忙，上一个动作还没做完，这个没有执行",
  expired: "排队太久已过期，没有执行",
  previous_action_failed: "同组前一个动作没有成功，这个没有发送",
  timeout: "没有在时限内收到主板的结果",
  interrupted: "服务停止时这个动作还没有结果",
  board_offline: "主板离线，动作没有下发",
  board_unconfigured: "服务没有配置主板地址或动作口令，动作没有下发",
  unauthorized: "主板拒绝了动作口令",
  http_error: "主板返回了 HTTP 错误",
  invalid_receipt: "主板的回执格式不对",
  board_error: "主板报告了错误",
  voice_synthesis_failed: "语音合成失败",
  short_i2s_write: "音频没有完整写入扬声器",
  oled_missing: "主板上没有检测到屏幕",
  expression_unavailable: "主板缺少 RoboEyes 绘图库",
  invalid_expression: "主板不支持这个屏幕表情",
  servo_init_failed: "舵机初始化失败",
  speaker_init_failed: "扬声器初始化失败",
  oled_write_failed: "写屏幕失败",
  servo_write_failed: "驱动舵机失败",
  speaker_write_failed: "写扬声器失败",
  audio_timeout: "音频传输超时",
  audio_disconnected: "音频传输中断",
};

/**
 * Fallback for 「未收到结果」 when a record has no timeout_ms: the service's deadline per kind. The service records
 * `timeout` itself when the deadline passes and publishes the end event, so the page only waits a margin longer.
 */
export const ACTION_TIMEOUT_MS: Record<string, number> = { display: 20_000, gesture: 20_000, sound: 20_000, voice: 30_000 };
export const ACTION_TIMEOUT_FALLBACK_MS = 30_000;
export const RESULT_MARGIN_MS = 5_000;

/** How long a running action may go without an end event before it is shown as 「未收到结果」. */
export function resultWaitMs(action: Pick<ActionRecord, "timeoutMs" | "kind">): number {
  const deadline = action.timeoutMs ?? (action.kind ? own(ACTION_TIMEOUT_MS, action.kind) : undefined) ?? ACTION_TIMEOUT_FALLBACK_MS;
  return deadline + RESULT_MARGIN_MS;
}

/** Status of the three action rows in the signal table. */
export const ACTUATOR_STATUS: Record<string, { label: string; tone: "ok" | "warn" | "bad" | "muted" }> = {
  ready: { label: "就绪", tone: "ok" },
  busy: { label: "执行中", tone: "muted" },
  error: { label: "出错", tone: "bad" },
  not_initialized: { label: "未初始化", tone: "warn" },
  unavailable: { label: "不可用", tone: "bad" },
};

// ---------------------------------------------------------------------------------------------------------------
// Model

export interface ActionRecord {
  id: string;
  /** Event seq this version is current at; null when it came from a trigger response. */
  seq: number | null;
  tsMs: number;
  target: string;
  kind: string | null;
  trigger: string | null;
  decisionId: string | null;
  groupId: string | null;
  /** null while the action is running. */
  result: string | null;
  error: string | null;
  durationMs: number | null;
  detail: string | null;
  timeoutMs: number | null;
  /** The panel click that produced it (request_id); null when the service does not record one. */
  requestId: string | null;
  /** Its group's planned / delivered / suppressed outputs as of this copy; null on older records. */
  audit: OutputAudit | null;
  raw: unknown;
}

type Obj = Record<string, unknown>;
const obj = (value: unknown): Obj => (value && typeof value === "object" && !Array.isArray(value) ? value as Obj : {});
const num = (value: unknown): number | null => (typeof value === "number" && Number.isFinite(value) ? value : null);
const str = (value: unknown): string | null => (typeof value === "string" && value !== "" ? value : null);

export function adaptAction(raw: unknown, seq: number | null = null): ActionRecord | null {
  const body = obj(raw);
  const id = str(body.action_id);
  const tsMs = num(body.ts_ms);
  // Older drafts named the output `kind`; accept it as the target when `target` is missing.
  const target = str(body.target) ?? (ACTION_TARGETS.includes(body.kind as ActionTarget) ? body.kind as string : null);
  if (!id || tsMs === null || !target) return null;
  const kind = str(body.kind);
  return {
    id,
    seq,
    tsMs,
    target,
    kind: kind === target ? null : kind,
    trigger: str(body.trigger),
    decisionId: str(body.decision_id),
    groupId: str(body.group_id),
    result: str(body.result),
    error: str(body.error),
    durationMs: num(body.duration_ms),
    detail: str(body.detail),
    timeoutMs: num(body.timeout_ms),
    requestId: str(body.request_id),
    audit: outputAuditOf(body),
    raw,
  };
}

const list = (value: unknown): ActionRecord[] =>
  (Array.isArray(value) ? value : []).map((item) => adaptAction(item)).filter((a): a is ActionRecord => !!a);

/** A group-level entry (status suppressed): one per group that sent nothing. */
export interface GroupRecord {
  /** `group:<group_id>`; never collides with an action_id in the log's frozen-id set. */
  id: string;
  groupId: string;
  /** Event seq this copy is current at (the action_group event, or the page's as_of_seq). */
  seq: number;
  /** published_ms: where the entry sits in the log. */
  tsMs: number;
  status: "suppressed";
  /** Raw reason codes, split from the service's 「, 」-joined string. */
  reasons: string[];
  decisionId: string | null;
  requestId: string | null;
  audit: OutputAudit | null;
  raw: unknown;
}

export const groupRecordId = (groupId: string) => `group:${groupId}`;

export function adaptGroupRecord(raw: unknown, seq: number): GroupRecord | null {
  const body = obj(raw);
  const groupId = str(body.group_id);
  const tsMs = num(body.published_ms);
  if (body.status !== "suppressed" || !groupId || tsMs === null || str(body.action_id)) return null;
  const reasons = (str(body.reason) ?? "").split(",").map((part) => part.trim()).filter(Boolean);
  return {
    id: groupRecordId(groupId), groupId, seq, tsMs, status: "suppressed", reasons,
    decisionId: str(body.decision_id), requestId: str(body.request_id), audit: outputAuditOf(body), raw,
  };
}

export interface ActionPage { asOfSeq: number; actions: ActionRecord[]; groups: GroupRecord[]; nextCursor: string | null }

/** GET /dashboard/actions: action rows and group-level entries. A bare array (no paging) is accepted too. */
export function adaptActionPage(raw: unknown): ActionPage {
  const body = Array.isArray(raw) ? { actions: raw } : obj(raw);
  const asOfSeq = num(body.as_of_seq) ?? 0;
  const items = Array.isArray(body.actions) ? body.actions : [];
  const groups = items.map((item) => adaptGroupRecord(item, asOfSeq)).filter((g): g is GroupRecord => !!g);
  return {
    asOfSeq,
    actions: list(items).map((action) => ({ ...action, seq: asOfSeq })),
    groups,
    nextCursor: Array.isArray(raw) ? null : str(body.next_cursor),
  };
}

/** action_result stream event: `data` is the action row, or {action: row}. */
export function adaptActionEvent(seq: number, data: unknown): ActionRecord | null {
  const body = obj(data);
  return adaptAction(body.action_id ? body : body.action, seq);
}

/** The `actions` array on a decision record; null when the field is missing. */
export function decisionActionsOf(decision: Record<string, unknown>): ActionRecord[] | null {
  return Array.isArray(decision.actions) ? list(decision.actions) : null;
}

export interface ActionUpdates { actions: ActionRecord[]; groups: GroupRecord[] }

/**
 * What the action log takes from the stream: `action_result` rows and `action_group` entries. Decision events are
 * not read here: the log shows its own records only (every group has one: action rows, or the group-level entry when
 * nothing was sent); the decision detail reads the decision's audit.
 */
export function actionUpdatesFrom(events: StreamEvent[]): ActionUpdates {
  const actions: ActionRecord[] = [];
  const groups: GroupRecord[] = [];
  for (const event of events) {
    if (event.kind === "action_result") {
      const action = adaptActionEvent(event.seq, event.data);
      if (action) actions.push(action);
    } else if (event.kind === "action_group") {
      const group = adaptGroupRecord(event.data, event.seq);
      if (group) groups.push(group);
    }
  }
  return { actions, groups };
}

// ---------------------------------------------------------------------------------------------------------------
// State: one entry per action_id and one per suppressed group; the higher seq wins

export interface ActionState { entries: Record<string, ActionRecord>; groups: Record<string, GroupRecord> }
export const emptyActionState = (): ActionState => ({ entries: {}, groups: {} });

function newer(current: ActionRecord | undefined, next: ActionRecord): boolean {
  if (!current) return true;
  // A finished action never goes back to 「执行中」, whatever order the copies arrive in.
  if (current.result !== null && next.result === null) return false;
  // A copy without seq (a trigger response) only replaces an unfinished copy with its end; it never replaces an end.
  if (next.seq === null) return current.result === null && next.result !== null;
  if (current.seq === null) return true;
  return next.seq >= current.seq;
}

/**
 * Inserts new actions and group entries and replaces known ones (by action_id / group_id) with a newer version.
 * Returns the same state if nothing changed.
 */
export function applyActions(state: ActionState, incoming: ActionRecord[], incomingGroups: GroupRecord[] = []): ActionState {
  let entries: Record<string, ActionRecord> | null = null;
  for (const action of incoming) {
    const current = (entries ?? state.entries)[action.id];
    if (!newer(current, action)) continue;
    entries ??= { ...state.entries };
    entries[action.id] = action;
  }
  let groups: Record<string, GroupRecord> | null = null;
  for (const group of incomingGroups) {
    const current = (groups ?? state.groups)[group.groupId];
    if (current && current.seq > group.seq) continue;
    if (current && current.seq === group.seq && current.raw === group.raw) continue;
    groups ??= { ...state.groups };
    groups[group.groupId] = group;
  }
  return entries || groups ? { entries: entries ?? state.entries, groups: groups ?? state.groups } : state;
}

/** Group entries, newest first. */
export function groupRecordsOf(state: ActionState): GroupRecord[] {
  return Object.values(state.groups).sort((a, b) => b.tsMs - a.tsMs || b.id.localeCompare(a.id));
}

/** Newest first; same millisecond by id so the order is stable. */
export function actionsOf(state: ActionState): ActionRecord[] {
  return Object.values(state.entries).sort((a, b) => b.tsMs - a.tsMs || b.id.localeCompare(a.id));
}

/** What the result column shows. A running action past its deadline plus a margin (resultWaitMs) is 「未收到结果」. */
export function outcomeOf(action: Pick<ActionRecord, "result" | "tsMs" | "timeoutMs" | "kind">, now: number): Outcome | string {
  if (action.result === null) return now - action.tsMs > resultWaitMs(action) ? "no_result" : "running";
  return action.result;
}

export const isProblem = (outcome: string) => outcome === "failed" || outcome === "timeout" || outcome === "no_result";

/** 「屏幕 · 显示」; unknown codes as sent. */
export function actionName(action: Pick<ActionRecord, "target" | "kind">): string {
  const target = own(TARGET_LABELS, action.target) ?? action.target;
  if (!action.kind) return target;
  return `${target} · ${own(KIND_LABELS, action.kind) ?? action.kind}`;
}

export function actionCode(action: Pick<ActionRecord, "target" | "kind">): string {
  return action.kind ? `${action.target}.${action.kind}` : action.target;
}

export function errorText(error: string | null): string | null {
  if (!error) return null;
  return own(ACTION_ERROR_TEXT, error) ?? error;
}

export function formatMs(ms: number | null): string {
  if (ms === null) return "—";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  return `${(ms / 1000).toFixed(ms < 10_000 ? 1 : 0)} 秒`;
}

// ---------------------------------------------------------------------------------------------------------------
// Groups: actions of one reminder share group_id

export interface ActionGroup {
  key: string;
  groupId: string | null;
  /** Oldest first, then by target (屏幕, 舵机, 扬声器). Empty for a group that sent nothing. */
  items: ActionRecord[];
  /** The group-level entry when every channel was left out; null otherwise. */
  suppressed: GroupRecord | null;
  /** Newest action time in the group; groups are ordered by it. */
  tsMs: number;
  trigger: string | null;
  decisionId: string | null;
  /** The group's outputs, merged over its actions (a stream copy may predate later channels). */
  audit: OutputAudit | null;
}

const targetRank = (target: string) => {
  const index = (ACTION_TARGETS as readonly string[]).indexOf(target);
  return index === -1 ? ACTION_TARGETS.length : index;
};

export function groupActions(actions: ActionRecord[], records: GroupRecord[] = []): ActionGroup[] {
  const groups = new Map<string, ActionGroup>();
  for (const action of actions) {
    const key = action.groupId ? `g:${action.groupId}` : `a:${action.id}`;
    const group = groups.get(key);
    if (group) {
      group.items.push(action);
      group.tsMs = Math.max(group.tsMs, action.tsMs);
      group.trigger ??= action.trigger;
      group.decisionId ??= action.decisionId;
    } else {
      groups.set(key, {
        key, groupId: action.groupId, items: [action], suppressed: null, tsMs: action.tsMs, trigger: action.trigger,
        decisionId: action.decisionId, audit: null,
      });
    }
  }
  for (const record of records) {
    const key = `g:${record.groupId}`;
    const group = groups.get(key);
    if (group) {
      group.suppressed = record;
      group.decisionId ??= record.decisionId;
    } else {
      groups.set(key, {
        key, groupId: record.groupId, items: [], suppressed: record, tsMs: record.tsMs,
        trigger: record.decisionId ? "decision" : record.requestId ? "manual" : null, decisionId: record.decisionId, audit: null,
      });
    }
  }
  const result = [...groups.values()];
  for (const group of result) {
    group.audit = mergeAudits([...group.items.map((item) => item.audit), group.suppressed?.audit ?? null]);
    group.items.sort((a, b) => a.tsMs - b.tsMs || targetRank(a.target) - targetRank(b.target) || a.id.localeCompare(b.id));
  }
  return result.sort((a, b) => b.tsMs - a.tsMs || b.key.localeCompare(a.key));
}

export interface ActionFilter { problemsOnly: boolean }

/** 「只看失败」 keeps failed, timed-out and never-answered actions (a group keeps only those rows). */
export function filterActions(actions: ActionRecord[], filter: ActionFilter, now: number): ActionRecord[] {
  if (!filter.problemsOnly) return actions;
  return actions.filter((action) => isProblem(outcomeOf(action, now)));
}

/**
 * Like the decision feed: while the reader is in the list, actions that were not on screen and are newer than the
 * newest one shown are held back and counted. Updates of rows already shown (the end of a running action) apply
 * in place; older pages loaded at the bottom are shown.
 */
export interface ActionCutoff { ts: number; ids: Set<string> }

/** Works for action rows and group entries alike (both have a unique id and a time). */
export function freezeActions(shown: { id: string; tsMs: number }[]): ActionCutoff {
  return { ts: shown.length ? Math.max(...shown.map((a) => a.tsMs)) : -Infinity, ids: new Set(shown.map((a) => a.id)) };
}

export function holdNewerActions<T extends { id: string; tsMs: number }>(actions: T[], cutoff: ActionCutoff | null): { shown: T[]; held: number } {
  if (!cutoff) return { shown: actions, held: 0 };
  const shown: T[] = [];
  let held = 0;
  for (const action of actions) {
    if (cutoff.ids.has(action.id) || action.tsMs < cutoff.ts) shown.push(action);
    else held += 1;
  }
  return { shown, held };
}

// ---------------------------------------------------------------------------------------------------------------
// Per decision

/**
 * Actions of one decision, read from the decision record's own `actions` array (the service publishes the decision
 * again whenever one of its actions ends). Null when the record has no such field.
 */
export function actionsForDecision(decision: Record<string, unknown>): ActionRecord[] | null {
  const embedded = decisionActionsOf(decision);
  if (embedded === null) return null;
  return [...embedded].sort((a, b) => a.tsMs - b.tsMs || targetRank(a.target) - targetRank(b.target) || a.id.localeCompare(b.id));
}

/** Expression names the service records as `expression:<name>` in a display action's detail. */
export const EXPRESSION_LABELS: Record<string, string> = {
  blink: "眨眼", happy: "开心", tired: "困倦", listening: "在听", focus: "专注", buddy: "陪伴",
};

/**
 * The detail as shown: `expression:blink` reads 「表情：眨眼」. An expression name the page does not know, and any other
 * detail, is shown as recorded.
 */
export function detailText(detail: string | null): string | null {
  if (detail === null) return null;
  const match = /^expression:(.+)$/.exec(detail.trim());
  const label = match ? own(EXPRESSION_LABELS, match[1]) : undefined;
  return label ? `表情：${label}` : detail;
}

/** The screen's two lines on one line, for table cells; expressions in Chinese. */
export function detailLine(detail: string | null): string | null {
  const text = detailText(detail);
  return text === null ? null : text.split("\n").map((line) => line.trim()).filter(Boolean).join(" / ");
}

export interface ActionSummary {
  total: number;
  ok: number;
  failed: number;
  timeout: number;
  noResult: number;
  skipped: number;
  running: number;
  /** failed + timeout + noResult. */
  problems: number;
}

export function summarizeActions(actions: ActionRecord[], now: number): ActionSummary {
  const outcomes = actions.map((action) => outcomeOf(action, now));
  const count = (outcome: string) => outcomes.filter((o) => o === outcome).length;
  return {
    total: actions.length,
    ok: count("ok"),
    failed: count("failed"),
    timeout: count("timeout"),
    noResult: count("no_result"),
    skipped: count("skipped"),
    running: count("running"),
    problems: outcomes.filter(isProblem).length,
  };
}

/** 「1 成功，1 失败，1 跳过」: every non-zero count, success first. Unknown result codes are not counted. */
export function countsText(summary: ActionSummary): string {
  const parts: [number, string][] = [
    [summary.ok, "成功"], [summary.failed, "失败"], [summary.timeout, "超时"], [summary.noResult, "未收到结果"],
    [summary.skipped, "跳过"], [summary.running, "执行中"],
  ];
  return parts.filter(([n]) => n > 0).map(([n, word]) => `${n} ${word}`).join("，");
}

/** Overall tone of a set of results: any failure is bad; only skips (no failure) are neutral; all ok is ok. */
export function summaryTone(summary: ActionSummary): "ok" | "bad" | "muted" {
  if (summary.problems > 0) return "bad";
  if (summary.total > 0 && summary.ok === summary.total) return "ok";
  return "muted";
}

// ---------------------------------------------------------------------------------------------------------------
// Action rows in the signal table: summary {last_kind, last_result, last_ts_ms}

export interface ActuatorSummary { lastKind: string | null; lastResult: string | null; lastTsMs: number | null }

export function adaptActuatorSummary(value: unknown): ActuatorSummary {
  const body = obj(value);
  return { lastKind: str(body.last_kind), lastResult: str(body.last_result), lastTsMs: num(body.last_ts_ms) };
}

/**
 * The last action of an output row: 「显示「该休息了」」 and its result. The content comes from the action log when it
 * has the same action (same target and kind, within a minute of last_ts_ms). Null when the output never acted.
 */
export function actuatorParts(target: string, summary: ActuatorSummary, state: ActionState): { what: string; outcome: string | null } | null {
  if (summary.lastTsMs === null && summary.lastKind === null && summary.lastResult === null) return null;
  const near = (a: ActionRecord) => summary.lastTsMs === null || Math.abs(a.tsMs - summary.lastTsMs) < 60_000;
  const match = Object.values(state.entries)
    .filter((a) => a.target === target && near(a) && (!summary.lastKind || a.kind === summary.lastKind))
    .sort((a, b) => b.tsMs - a.tsMs)[0];
  const kind = summary.lastKind ? own(KIND_LABELS, summary.lastKind) ?? summary.lastKind : "动作";
  return { what: match?.detail ? `${kind}「${detailLine(match.detail)}」` : kind, outcome: summary.lastResult };
}

// ---------------------------------------------------------------------------------------------------------------
// Manual trigger

export const TRIGGER_TARGETS: { target: TriggerTarget; label: string; hint: string }[] = [
  { target: "oled", label: "屏幕", hint: "屏幕显示一条测试文字" },
  { target: "servo", label: "舵机", hint: "舵机举手一次" },
  { target: "speaker", label: "扬声器", hint: "扬声器播放提示音" },
  { target: "all", label: "整组提醒", hint: "屏幕、舵机、扬声器按一次真实提醒的顺序一起动作" },
];

export const TRIGGER_ERROR_TEXT: Record<string, string> = {
  ...ACTION_ERROR_TEXT,
  board_offline: "主板离线，动作没有下发",
  board_unconfigured: "服务没有配置主板地址或动作口令，动作没有下发",
  busy: "主板正在执行上一个动作，稍后再试",
  not_initialized: "有要触发的输出在主板上没有初始化成功，服务没有下发动作",
  rate_limited: "触发太频繁，服务要求稍等",
  invalid_parameters: "参数不合格，服务没有下发",
  timeout: "主板没有在时限内完成动作",
};

/** Codes the service returns before sending anything to the board: no action of this request was recorded. */
export const PRE_DISPATCH_CODES = new Set(["board_unconfigured", "board_offline", "busy", "not_initialized", "rate_limited", "invalid_parameters"]);

/**
 * `replayed`: the service's own flag (contract 「动作与回执」). Only `true` counts; a missing field (an older service)
 * reads as a fresh run. The panel no longer guesses it from group ids, action ids or times.
 */
export interface TriggerResult { groupId: string | null; actions: ActionRecord[]; minIntervalMs: number | null; replayed: boolean }

export function adaptTriggerResult(raw: unknown): TriggerResult {
  const body = obj(raw);
  return { groupId: str(body.group_id), actions: list(body.actions), minIntervalMs: num(body.min_interval_ms), replayed: body.replayed === true };
}

export interface TriggerError { code: string | null; text: string; retryAfterMs: number | null; status: number | null }

const PARAM_NAMES: Record<string, string> = {
  display: "屏幕", gesture: "舵机", sound: "扬声器", lines: "文字", hold_s: "保持时长", volume: "音量", target: "目标", name: "名称",
};

/** FastAPI's loc ["body", "display", "lines", 0] as 「屏幕 文字 第 1 行」. */
function paramPlace(loc: unknown[]): string | null {
  const parts = loc.filter((part) => part !== "body").map((part) =>
    typeof part === "number" ? `第 ${part + 1} 行` : own(PARAM_NAMES, String(part)) ?? String(part));
  return parts.length ? parts.join(" ") : null;
}

/**
 * Error of POST /dashboard/actions/test. The code is read from {detail: {code, message, retry_after_ms}},
 * {detail: "<code>"} or a top-level {code}; ApiError.detail carries the detail as text (JSON for objects).
 */
export function triggerErrorOf(error: unknown): TriggerError {
  if (!(error instanceof ApiError)) return { code: null, text: error instanceof Error ? error.message : String(error), retryAfterMs: null, status: null };
  let body: Obj = {};
  let parsed: unknown = null;
  try {
    parsed = JSON.parse(error.detail) as unknown;
    body = typeof parsed === "string" ? { code: parsed } : obj(obj(parsed).detail ?? parsed);
  } catch {
    body = { code: error.detail };
  }
  // 422 is request validation (FastAPI: detail is a list of {loc, msg}); nothing was sent to the board.
  if (error.status === 422) {
    const first = Array.isArray(parsed) ? obj(parsed[0]) : {};
    const where = Array.isArray(first.loc) ? paramPlace(first.loc) : null;
    const message = str(first.msg);
    const why = [where, message].filter(Boolean).join("：");
    return { code: "invalid_parameters", text: why ? `${TRIGGER_ERROR_TEXT.invalid_parameters}（${why}）` : TRIGGER_ERROR_TEXT.invalid_parameters, retryAfterMs: null, status: 422 };
  }
  const code = str(body.code) ?? str(body.error);
  const known = code && own(TRIGGER_ERROR_TEXT, code);
  const message = str(body.message);
  let text: string;
  if (error.status === 404 && !known) text = "服务还没有提供手动触发接口（POST /dashboard/actions/test 返回 404）";
  else if (known) text = known;
  else if (message) text = message;
  else text = code ? `动作没有成功（${code}）` : error.message;
  return { code, text, retryAfterMs: num(body.retry_after_ms), status: error.status };
}

// ---------------------------------------------------------------------------------------------------------------
// The manual 「整组提醒」 plan and the result of one trigger request

export interface PlanItem { target: string; kind: string | null }

/** Used when GET /dashboard/config has no manual_group (older service): screen, raise hand, chime. */
export const DEFAULT_MANUAL_GROUP: PlanItem[] = [
  { target: "oled", kind: "display" }, { target: "servo", kind: "gesture" }, { target: "speaker", kind: "sound" },
];

/** GET /dashboard/config `manual_group`: the ordered {target, kind} list of 「整组提醒」 (one more item with voice on). */
export function manualGroupOf(config: unknown): { plan: PlanItem[]; fromService: boolean } {
  const raw = obj(config).manual_group;
  if (!Array.isArray(raw)) return { plan: DEFAULT_MANUAL_GROUP, fromService: false };
  const plan = raw.flatMap((item) => {
    const row = obj(item);
    const target = str(row.target);
    return target ? [{ target, kind: str(row.kind) }] : [];
  });
  return plan.length ? { plan, fromService: true } : { plan: DEFAULT_MANUAL_GROUP, fromService: false };
}

function latestById(candidates: ActionRecord[], keep: (action: ActionRecord) => boolean): ActionRecord[] {
  const byId = new Map<string, ActionRecord>();
  for (const action of candidates) {
    if (!keep(action)) continue;
    const current = byId.get(action.id);
    if (!current || newer(current, action)) byId.set(action.id, action);
  }
  return [...byId.values()].sort((a, b) => a.tsMs - b.tsMs || targetRank(a.target) - targetRank(b.target) || a.id.localeCompare(b.id));
}

/**
 * The panel's own deadlines (all in one place). A single output gets SINGLE_DEADLINE_MS; 「整组提醒」 gets
 * GROUP_ITEM_MS per item of its plan, at most GROUP_DEADLINE_CAP_MS. When a deadline passes the result is
 * 「结果不明」 with cooldown; an answer that still arrives later replaces it with the real result. The log read used
 * for attribution gets ATTRIBUTION_READ_MS.
 */
export const SINGLE_DEADLINE_MS = 10_000;
export const GROUP_ITEM_MS = 6_000;
export const GROUP_DEADLINE_CAP_MS = 25_000;
export const ATTRIBUTION_READ_MS = 5_000;

export function triggerDeadlineMs(group: boolean, plan: PlanItem[]): number {
  if (!group) return SINGLE_DEADLINE_MS;
  return Math.min(GROUP_DEADLINE_CAP_MS, Math.max(1, plan.length) * GROUP_ITEM_MS);
}

// ---------------------------------------------------------------------------------------------------------------
// request_id: ties one panel click to the records it produced

/**
 * Whether the trigger request carries `request_id` (accepted by the service since the contract's 「动作与回执」 added
 * it; it is stored on every action the request produced). With it off, an unknown answer is never attributed.
 */
export const SEND_REQUEST_ID = true;
const REQUEST_ID = /^[A-Za-z0-9_-]{1,64}$/;

/** A fresh id per click: letters, digits, 「_」 and 「-」, 1 to 64 characters (the service's format). */
export function newRequestId(random: () => number = Math.random, now: number = Date.now()): string {
  const part = () => Math.floor(random() * 36 ** 6).toString(36).padStart(6, "0");
  return `p-${now.toString(36)}-${part()}${part()}`;
}

export const isRequestId = (value: unknown): value is string => typeof value === "string" && REQUEST_ID.test(value);

/** The request body: `request_id` only when sending is on and the id is well formed. */
export function triggerBody(target: string, requestId: string | null, send: boolean = SEND_REQUEST_ID): Record<string, string> {
  return send && isRequestId(requestId) ? { target, request_id: requestId } : { target };
}

/**
 * The service keeps a manual request_id in memory for 60 s (contract 「动作与回执」): a repeat inside that window
 * returns the first group's answer with `replayed: true` and moves nothing. A restart forgets it, so nothing here is
 * a promise that the board will not move again. The panel offers 「重试」 with the same id only inside this shorter
 * window, so a late retry never becomes a second action.
 */
export const REQUEST_REPLAY_MS = 50_000;

/** Whether one click whose answer is unknown may be sent again with its request_id. */
export function canRetrySame(kind: ClaimKind, executed: boolean, since: number, now: number): boolean {
  return kind === "unknown" && !executed && now - since < REQUEST_REPLAY_MS;
}

/** The whole request of one click; a retry of that click sends exactly this again. */
export function clickBody(target: string, requestId: string, parameters: Record<string, unknown>): Record<string, unknown> {
  return { ...triggerBody(target, requestId), ...parameters };
}

/**
 * Only when the answer is unknown: the records that carry this click's request_id. Without the field (or with no
 * match) nothing is attributed: target sets and times cannot tell two callers apart.
 */
export function requestRecords(candidates: ActionRecord[], requestId: string | null): ActionRecord[] {
  if (!isRequestId(requestId)) return [];
  return latestById(candidates, (action) => action.requestId === requestId);
}

/** The actions of one group (a 200 answer names it), newest copy of each. */
export function groupRecords(candidates: ActionRecord[], groupId: string): ActionRecord[] {
  return latestById(candidates, (action) => action.groupId === groupId);
}

/**
 * How a trigger answer is read. `refused`: an explicit pre-dispatch code (nothing was sent); `unknown`: no answer, a
 * 5xx, or an answer the page cannot read; `answered`: a 200 with a group.
 */
export type TriggerAnswer = "answered" | "refused" | "unknown";

export function answerKind(response: { groupId: string | null } | null, failure: { code: string | null; status: number | null } | null): TriggerAnswer {
  if (response) return response.groupId ? "answered" : "unknown";
  if (failure && failure.code && PRE_DISPATCH_CODES.has(failure.code) && failure.status !== null && failure.status >= 400 && failure.status < 500) return "refused";
  return "unknown";
}

export interface TriggerSummary { tone: "ok" | "bad" | "muted" | "warn"; title: string; executed: boolean }

/**
 * The line shown after a trigger. The recorded actions decide: as long as anything was recorded for the request the
 * result is described from them (「整组部分执行：1 成功，1 失败，1 跳过」), whatever the HTTP answer said. Only without
 * records is it 「没有执行」 with the error's explanation, or 「结果不明」 when the answer never arrived.
 */
export function triggerSummary(
  { group, records, errorText: failure, unknown }: { group: boolean; records: ActionRecord[]; errorText: string | null; unknown: boolean },
  now: number,
): TriggerSummary {
  if (!records.length) {
    if (unknown) return { tone: "warn", title: "结果不明，请看动作记录", executed: false };
    if (failure) return { tone: "bad", title: `没有执行，${failure}`, executed: false };
    return { tone: "muted", title: "服务接受了请求，没有返回动作", executed: false };
  }
  const summary = summarizeActions(records, now);
  const tone = summaryTone(summary);
  const counts = countsText(summary);
  if (!group) {
    const action = records[records.length - 1];
    const outcome = outcomeOf(action, now);
    const label = own(OUTCOME_LABELS, outcome as Outcome) ?? outcome;
    const reason = outcome === "skipped" ? own(SKIP_REASON, action.error ?? "") ?? errorText(action.error) : outcome === "ok" || outcome === "running" ? null : errorText(action.error);
    return { tone, title: reason ? `${label}（${reason}）` : outcome === "ok" ? "完成" : label, executed: true };
  }
  if (summary.ok === summary.total) return { tone, title: `整组完成：${counts}`, executed: true };
  if (summary.ok > 0) return { tone, title: `整组部分执行：${counts}`, executed: true };
  return { tone, title: `整组没有成功：${counts}`, executed: true };
}

// ---------------------------------------------------------------------------------------------------------------
// Claiming a trigger's records by request_id, continuously

/** After an unknown answer, the log is read at these offsets (ms) to catch records the stream did not deliver. */
export const CLAIM_READS_MS = [1_000, 3_000, 8_000, 20_000];

/**
 * The records of one click: everything in the action log that carries its request_id, merged by action_id with
 * the actions of its 200 answer (the newer copy wins, as everywhere). Recomputed whenever the log changes, so
 * records that arrive later appear one by one and running ones turn into results.
 */
export function claimRecords(entries: Record<string, ActionRecord>, requestId: string | null, fromResponse: ActionRecord[] = []): ActionRecord[] {
  const tagged = isRequestId(requestId) ? Object.values(entries).filter((a) => a.requestId === requestId) : [];
  const stored = fromResponse.map((a) => entries[a.id]).filter((a): a is ActionRecord => !!a);
  // Same action_id from both sides: the usual comparison decides (a finished copy beats a running one; a copy
  // without seq never replaces a finished one with seq).
  return latestById([...tagged, ...stored, ...fromResponse], () => true);
}

/**
 * Whether more records of this click may still come: fewer than its plan has items, and the plan's deadlines
 * (each action's own timeout plus a margin, run one after another) have not passed since the click.
 */
export function claimIncomplete(records: ActionRecord[], plan: PlanItem[], since: number, now: number): boolean {
  if (records.length >= plan.length) return false;
  const window = plan.reduce((sum, item) => sum + (item.kind ? own(ACTION_TIMEOUT_MS, item.kind) ?? ACTION_TIMEOUT_FALLBACK_MS : ACTION_TIMEOUT_FALLBACK_MS), 0) + RESULT_MARGIN_MS;
  return now - since <= window;
}

export type ClaimKind = "answered" | "refused" | "unknown";

/**
 * The result line of one click from what is known now: its claimed records decide whenever there are any (an
 * unknown answer turns into the real results as they appear); 「已知 N 项」 while more may still come. Without
 * records: 「没有执行」 for a refusal, 「结果不明，请看动作记录」 for an unknown answer.
 */
export function claimSummary(
  { kind, group, records, errorText: failure, plan, since }: {
    kind: ClaimKind; group: boolean; records: ActionRecord[]; errorText: string | null; plan: PlanItem[]; since: number;
  },
  now: number,
): TriggerSummary {
  if (!records.length) return triggerSummary({ group, records, errorText: failure, unknown: kind === "unknown" }, now);
  const summary = triggerSummary({ group, records, errorText: null, unknown: false }, now);
  if (kind !== "answered" && claimIncomplete(records, plan, since, now)) {
    const counts = countsText(summarizeActions(records, now));
    return { ...summary, title: `${group ? "整组" : ""}（已知 ${records.length} 项）：${counts}` };
  }
  return summary;
}
