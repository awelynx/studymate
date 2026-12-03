import type { StreamEvent } from "../api/types";
import { duration } from "./time";
import { own } from "./lookup";

/**
 * Interaction mode (GET /health `interaction_mode`, POST /interaction-mode, SSE `interaction_mode_changed`).
 * 专注 (focus): automatic reminders only reach the screen. 陪伴 (buddy): the action group's own channels.
 * Not to be confused with the run mode `mode` (baseline / live), which the status bar flags separately.
 */
export type InteractionMode = "focus" | "buddy";
export type ModeSource = "tap" | "voice" | "panel";

export const MODE_LABELS: Record<InteractionMode, string> = { focus: "专注", buddy: "陪伴" };
export const MODE_HINTS: Record<InteractionMode, string> = {
  focus: "自动提醒只上屏：文字和表情，不举手、不响提示音、不播报",
  buddy: "自动提醒按动作组的通道发出：屏幕、举手、提示音和语音",
};
/** How the last switch came about, as a person would say it. */
export const SOURCE_LABELS: Record<ModeSource, string> = { tap: "拍了两下", voice: "语音", panel: "面板" };
export const TAP_LABELS: Record<TapKind, string> = { single: "单击", double: "双击" };

export function readMode(value: unknown): InteractionMode | null {
  return value === "focus" || value === "buddy" ? value : null;
}

export function readSource(value: unknown): ModeSource | null {
  return value === "tap" || value === "voice" || value === "panel" ? value : null;
}

export function modeLabel(value: unknown): string | null {
  const mode = readMode(value);
  return mode ? MODE_LABELS[mode] : null;
}

/**
 * Times follow the service clock, then a local monotonic clock: when an event arrives, its age is the newest service
 * time seen in the same delivery minus the event's `ts_ms` (both service clock; 0 for a live event), and from then
 * on the page adds its own `performance.now()` time. The browser's Date is never subtracted from a service time.
 */
export interface Aged {
  /** Service time of the event (`ts_ms` of the stream envelope); null when only a POST answer is known. */
  tsMs: number | null;
  /** Age on the service clock when it arrived; null when nothing on the service clock was known to subtract from. */
  ageAtReceipt: number | null;
  /** performance.now() when it arrived. */
  receivedAt: number;
}

/** Age now on the page's clock, or null when the arrival age is unknown (a /health without `now_ms`). */
export function ageOf(item: Aged, nowPerf: number): number | null {
  return item.ageAtReceipt === null ? null : Math.max(0, item.ageAtReceipt + (nowPerf - item.receivedAt));
}

export function ageText(ms: number): string {
  return ms < 1000 ? "刚刚" : `${duration(ms)}前`;
}

export interface ModeChange extends Aged {
  seq: number | null;
  mode: InteractionMode;
  source: ModeSource | null;
  /** Local timestamp that identifies the first notification, even if SSE later supplies its service time. */
  shownAt: number;
  /** Seen as it happened (SSE or the panel's own answer); a switch read from /health is not announced again. */
  announce: boolean;
}

export type TapKind = "single" | "double";
export type TapEffect = "conversation_start" | "conversation_stop" | "mode_switch" | "ignored";

export interface TapEvent extends Aged {
  /** `tap_id` (`<boot_id>:<board seq>`), stable across retries. */
  key: string;
  seq: number;
  kind: TapKind;
  effect: TapEffect | null;
  /** Why it was ignored (a conversation refusal code, interrupted, conversation_error). */
  reason: string | null;
  /** The mode a double tap switched to: the tap's own `target_mode`. */
  switchedTo: InteractionMode | null;
  /** The conversation a single tap started or stopped: the tap's own `conversation_id` (same id as its voice_conversation). */
  conversationId: string | null;
}

/** Answer to the panel's POST: `changed` false means the service already had that mode and published nothing. */
export interface PanelAnswer {
  mode: InteractionMode;
  changed: boolean | null;
  /** The change's SSE seq (changed) or the service's event cursor when it answered (unchanged); null for older services. */
  seq: number | null;
  /** The service generation the seq belongs to; null or absent for older services. */
  epoch?: string | null;
}

export interface InteractionState {
  mode: InteractionMode | null;
  /** The event seq the current mode is known at; /health answers and POST answers from before it are ignored. */
  knownAt: number;
  /** Health answered without `interaction_mode` (a service older than the contract). */
  unsupported: boolean;
  /**
   * Only for a service whose POST answer has no seq: after the panel's own switch, until its change event arrives
   * (or PANEL_HOLD_MS pass), a /health answer that disagrees was read before the switch and is ignored.
   */
  holdUntil: number | null;
  /** Highest change event already recorded (from SSE or /health), so a replayed page does not list a switch twice. */
  eventSeq: number;
  last: ModeChange | null;
  /** Newest first. */
  taps: TapEvent[];
  /** Highest tap event recorded. */
  tapSeq: number;
}

export const TAP_KEEP = 3;

export const emptyInteraction = (): InteractionState => ({
  mode: null, knownAt: -1, unsupported: false, holdUntil: null, eventSeq: -1, last: null, taps: [], tapSeq: -1,
});

export const PANEL_HOLD_MS = 5_000;

/** `interaction_mode_last_change` of /health: `{source, ts_ms, seq}` of the last real switch, or null. */
function readLastChange(value: unknown): { source: ModeSource | null; tsMs: number; seq: number } | null {
  if (!value || typeof value !== "object") return null;
  const body = value as Record<string, unknown>;
  if (typeof body.seq !== "number" || typeof body.ts_ms !== "number") return null;
  return { source: readSource(body.source), tsMs: body.ts_ms, seq: body.seq };
}

/**
 * A /health answer. Its `seq` (or the older `latest_event_seq`) says which events it already reflects; one older than a
 * change event the page has applied (a poll that was in flight when the event arrived) must not switch the mode back.
 * Its `interaction_mode_last_change` names the last switch, so a page opened after it still says who switched and
 * when; that switch is not announced in the status bar. With `now_ms` (the service clock in the same snapshot) the
 * switch's age is `now_ms − ts_ms` and runs on from there on the page's monotonic clock; the browser's Date is never
 * used. Seqs only compare within one epoch: the store starts over (emptyInteraction) when the epoch changes.
 */
export function applyHealth(
  state: InteractionState,
  health: { interaction_mode?: unknown; seq?: unknown; latest_event_seq?: number; now_ms?: unknown; interaction_mode_last_change?: unknown },
  nowPerf: number,
): InteractionState {
  if (!("interaction_mode" in health) || health.interaction_mode === undefined) {
    return state.unsupported && state.mode === null ? state : { ...state, mode: null, unsupported: true };
  }
  const mode = readMode(health.interaction_mode);
  const seq = typeof health.seq === "number" ? health.seq : typeof health.latest_event_seq === "number" ? health.latest_event_seq : null;
  const serviceNow = typeof health.now_ms === "number" && Number.isFinite(health.now_ms) ? health.now_ms : null;
  if (seq !== null && seq < state.knownAt) return state;
  // The service cannot switch modes without advancing the cursor. Keep an already confirmed mode on a tie.
  if (state.holdUntil === null && seq === state.knownAt && state.mode !== null && mode !== state.mode) return state;
  if (state.holdUntil !== null && nowPerf < state.holdUntil && mode !== state.mode) return state;
  let next = state;
  const lastChange = readLastChange(health.interaction_mode_last_change);
  // The last switch led to the current mode: nothing changed after it, by definition.
  if (lastChange && mode && lastChange.seq > next.eventSeq && lastChange.seq !== next.last?.seq) {
    next = {
      ...next, eventSeq: lastChange.seq,
      last: {
        seq: lastChange.seq, mode, source: lastChange.source, tsMs: lastChange.tsMs,
        ageAtReceipt: serviceNow === null ? null : Math.max(0, serviceNow - lastChange.tsMs),
        receivedAt: nowPerf, shownAt: nowPerf, announce: false,
      },
    };
  } else if (lastChange && lastChange.seq > next.eventSeq) {
    next = { ...next, eventSeq: lastChange.seq };
  }
  if (mode === next.mode && !next.unsupported && (seq === null || seq === next.knownAt)) return next;
  return { ...next, mode, unsupported: false, knownAt: seq ?? next.knownAt };
}

const TAP_EFFECTS = new Set<string>(["conversation_start", "conversation_stop", "mode_switch", "ignored"]);

/**
 * One delivery of stream events (a live event or a replay page after a reconnect), received at `receivedAt`
 * (performance.now()). Events are applied in seq order and each at most once:
 * - `interaction_mode_changed`: the mode and the last switch;
 * - `tap`: single and double taps on the doll, with what they did. A single tap names its conversation
 *   (`conversation_id`), a double tap the mode it switched to (`target_mode`); nothing is inferred from neighbours.
 */
export function applyStreamEvents(state: InteractionState, events: StreamEvent[], receivedAt: number): InteractionState {
  const newest = events.reduce((max, event) => (typeof event.ts_ms === "number" && event.ts_ms > max ? event.ts_ms : max), -Infinity);
  const aged = (event: StreamEvent): Aged => {
    const tsMs = typeof event.ts_ms === "number" ? event.ts_ms : null;
    return { tsMs, ageAtReceipt: tsMs === null ? 0 : Math.max(0, newest - tsMs), receivedAt };
  };
  const ordered = events.filter((event) => RELEVANT.has(event.kind)).sort((a, b) => a.seq - b.seq);
  let next = state;
  for (const event of ordered) {
    if (event.kind === "interaction_mode_changed") next = applyChange(next, event, aged(event), receivedAt);
    else if (event.kind === "tap") next = applyTap(next, event, aged(event));
  }
  return next;
}

const RELEVANT = new Set(["interaction_mode_changed", "tap"]);
/** Stream kinds applyStreamEvents reads. */
export const INTERACTION_KINDS: ReadonlySet<string> = RELEVANT;

function applyChange(state: InteractionState, event: StreamEvent, aged: Aged, receivedAt: number): InteractionState {
  const mode = readMode(event.data.interaction_mode);
  if (!mode) return state;
  const source = readSource(event.data.source);
  if (event.seq < state.eventSeq) return state;
  const previous = state.last;
  // The panel's own switch is already listed from its POST answer: the event adds the service time, keeping the hint.
  const confirms = previous !== null && previous.tsMs === null && previous.mode === mode
    && (previous.seq === event.seq || (previous.seq === null && source === "panel"));
  if (event.seq === state.eventSeq && !confirms) return state;
  const change: ModeChange = {
    seq: event.seq, mode, source, shownAt: confirms ? previous.shownAt : receivedAt, announce: true, ...aged,
  };
  let next: InteractionState = { ...state, eventSeq: event.seq, last: change };
  // A /health answer that already reflects a later state keeps its mode; the event still names the last switch.
  if (event.seq >= next.knownAt) next = { ...next, mode, knownAt: event.seq, unsupported: false, holdUntil: null };
  return next;
}

function applyTap(state: InteractionState, event: StreamEvent, aged: Aged): InteractionState {
  const data = event.data;
  const kind = data.kind === "single" || data.kind === "double" ? data.kind : null;
  const key = typeof data.tap_id === "string" && data.tap_id ? data.tap_id : `seq-${event.seq}`;
  if (!kind || event.seq <= state.tapSeq || state.taps.some((tap) => tap.key === key)) return state;
  const effect = typeof data.effect === "string" && TAP_EFFECTS.has(data.effect) ? data.effect as TapEffect : null;
  const switchedTo = effect === "mode_switch" && kind === "double" ? readMode(data.target_mode) : null;
  const conversationId = kind === "single" && (effect === "conversation_start" || effect === "conversation_stop")
    && typeof data.conversation_id === "string" && data.conversation_id ? data.conversation_id : null;
  const tap: TapEvent = {
    key, seq: event.seq, kind, effect, reason: typeof data.reason === "string" && data.reason ? data.reason : null,
    switchedTo, conversationId, ...aged,
  };
  return { ...state, tapSeq: event.seq, taps: [tap, ...state.taps].slice(0, TAP_KEEP) };
}

/**
 * The answer to the panel's own POST, at `receivedAt`. With `seq` (contract): a change is the switch with that SSE seq
 * and shows at once (the event later adds its service time); an unchanged answer only confirms the mode as of the
 * service's cursor and is not a switch. Anything the page already knows at or past that seq wins. Without `seq`
 * (older services): an answer cannot override a change received since the request began, and a disagreeing /health
 * answer is held off until the change event arrives (at most PANEL_HOLD_MS).
 */
export function applyPanelResult(
  state: InteractionState, answer: PanelAnswer, requestCursor: number, receivedAt: number,
): InteractionState {
  const { mode, changed, seq } = answer;
  if (seq !== null) {
    if (changed === false) {
      // At the same cursor as a /health read or an applied event the answer is the later reading of the same state.
      if (seq < state.knownAt || seq < state.eventSeq || (state.mode === mode && seq === state.knownAt)) return state;
      return { ...state, mode, unsupported: false, knownAt: seq, holdUntil: null };
    }
    if (seq <= state.knownAt || seq <= state.eventSeq) return state;
    return {
      ...state, mode, unsupported: false, knownAt: seq, holdUntil: null,
      last: { seq, mode, source: "panel", tsMs: null, ageAtReceipt: 0, receivedAt, shownAt: receivedAt, announce: true },
    };
  }
  if (changed === false || state.mode === mode || state.eventSeq > requestCursor) return state;
  return {
    ...state, mode, unsupported: false, knownAt: Math.max(state.knownAt, requestCursor), holdUntil: receivedAt + PANEL_HOLD_MS,
    last: { seq: null, mode, source: "panel", tsMs: null, ageAtReceipt: 0, receivedAt, shownAt: receivedAt, announce: true },
  };
}

/** Reads the POST /interaction-mode answer; `requested` stands in for a missing or unknown mode. */
export function readPanelAnswer(
  raw: { interaction_mode?: unknown; changed?: unknown; seq?: unknown; epoch?: unknown }, requested: InteractionMode,
): PanelAnswer {
  return {
    mode: readMode(raw.interaction_mode) ?? requested,
    changed: typeof raw.changed === "boolean" ? raw.changed : null,
    seq: typeof raw.seq === "number" && Number.isFinite(raw.seq) ? raw.seq : null,
    epoch: typeof raw.epoch === "string" && raw.epoch ? raw.epoch : null,
  };
}

/** Readable refusals of a single tap (the conversation rejection codes); others show as sent. */
export const TAP_REASONS: Record<string, string> = {
  voice_input_unavailable: "麦克风不可用",
  voice_busy: "语音正忙",
  voice_window_active: "正在提醒",
  interrupted: "处理被打断",
  conversation_error: "对话出错",
};

/** 「开始对话」 / 「结束对话」 / 「切到陪伴」 / 「没有反应：麦克风不可用」; null when the service did not say. */
export function tapEffectText(tap: Pick<TapEvent, "effect" | "switchedTo" | "reason">): string | null {
  switch (tap.effect) {
    case "conversation_start": return "开始对话";
    case "conversation_stop": return "结束对话";
    case "mode_switch": return tap.switchedTo ? `切到${MODE_LABELS[tap.switchedTo]}` : "切换模式";
    case "ignored": return tap.reason ? `没有反应：${own(TAP_REASONS, tap.reason) ?? tap.reason}` : "没有反应";
    default: return null;
  }
}

/** 「已经是专注」: the receipt when the service already had the chosen mode. */
export function alreadyText(mode: InteractionMode): string {
  return `已经是${MODE_LABELS[mode]}`;
}

/** 「拍了两下切到陪伴」 — the last switch in one phrase; the time goes beside it. */
export function changeText(change: ModeChange): string {
  const to = MODE_LABELS[change.mode];
  if (change.source === "tap") return `拍了两下，切到${to}`;
  if (change.source === "voice") return `语音切到${to}`;
  if (change.source === "panel") return `面板切到${to}`;
  return `切到${to}`;
}

export const FOCUS_NOTE = "专注模式：只发屏幕";

/**
 * Whether a decision from before the output fields (no planned / delivered / suppressed outputs) gets the general
 * focus-mode note: a reminder made in focus mode in a run mode that sends reminders. Quiet decisions and shadow
 * (baseline) decisions sent nothing anyway. Records with the fields list their channels instead.
 */
export function focusOmits(decision: { interaction_mode?: unknown; action?: unknown; mode?: unknown }): boolean {
  return readMode(decision.interaction_mode) === "focus" && decision.mode === "live"
    && (decision.action === "suggest_break" || decision.action === "suggest_wrapup" || decision.action === "selfcheck");
}

export function sourceLabel(value: unknown): string | null {
  const source = readSource(value);
  return source ? own(SOURCE_LABELS, source) ?? null : null;
}

/** How long the status-bar hint stays out after a switch, and the oldest switch that still gets one. */
export const HINT_MS = 4_000;
export const HINT_FRESH_MS = 10_000;

/** Whether a switch is recent enough to announce in the status bar (a replayed old one is not). */
export function freshChange(change: ModeChange | null, nowPerf: number): boolean {
  if (change === null || !change.announce) return false;
  const age = ageOf(change, nowPerf);
  return age !== null && age < HINT_FRESH_MS;
}

/**
 * The marker's hint: who switched it, then when (service time is added beside it). A voice request says what it
 * switched to (「语音切到专注」), since 「语音」 alone does not say the doll understood it.
 */
export function hintText(change: ModeChange): string {
  if (change.source === "voice") return changeText(change);
  return change.source ? SOURCE_LABELS[change.source] : "已切换";
}

/** 「运行模式」 in words: the service's `mode` (live / baseline), not the interaction mode. */
export function runModeText(mode: unknown): string | null {
  if (typeof mode !== "string" || !mode) return null;
  if (mode === "live") return "正常提醒";
  if (mode === "baseline" || mode === "shadow") return "影子模式：只记录，不发提醒";
  return "未知运行模式";
}
