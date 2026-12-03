import type { StreamEvent } from "../api/types";
import { ApiError } from "../api/client";

/**
 * Continuous voice conversation (contract 「连续语音对话」).
 *
 * The view of the current conversation is derived, not stored: the newest conversation the page knows of comes from
 * voice_conversation events and /health.voice.conversation, whichever is newer by seq (/health.latest_event_seq).
 * Its turns are a GET /voice/conversations/{id} answer (when one was read) with the voice_transcript and voice_turn
 * events after that answer's as_of_seq applied on top. Events and history share this one reducer, so a replay looks
 * exactly like the live view.
 */

type Obj = Record<string, unknown>;
const obj = (value: unknown): Obj => (value && typeof value === "object" && !Array.isArray(value) ? value as Obj : {});
const str = (value: unknown): string | null => (typeof value === "string" ? value : null);
const num = (value: unknown): number | null => (typeof value === "number" && Number.isFinite(value) ? value : null);
const own = <T,>(table: Record<string, T>, key: string): T | undefined =>
  Object.prototype.hasOwnProperty.call(table, key) ? table[key] : undefined;

export type LivePhase = "started" | "listening" | "user_speaking" | "thinking" | "speaking";
export type ConvPhase = LivePhase | "ended";
const LIVE_PHASES = new Set<string>(["started", "listening", "user_speaking", "thinking", "speaking"]);

export type TurnStatus = "running" | "completed" | "cancelled" | "error";

export interface ConvTurn {
  turn: number;
  /** Accumulated user text (partial or final). */
  user: string;
  userFinal: boolean;
  /** Assistant text as it arrived: each delta is one piece, so pieces already shown never change. */
  pieces: string[];
  assistantFinal: boolean;
  status: TurnStatus;
  timings: Record<string, number | null> | null;
}

export interface ConversationView {
  id: string;
  startedMs: number | null;
  phase: ConvPhase;
  endedMs: number | null;
  /** End reason code; null while it runs, or when it ended without the page learning why. */
  endReason: string | null;
  turns: ConvTurn[];
  costUsd: number | null;
}

// ---------------------------------------------------------------------------------------------------------------
// Copy

export const PHASE_LABELS: Record<ConvPhase, string> = {
  started: "准备中",
  listening: "在听",
  user_speaking: "你在说",
  thinking: "在想",
  speaking: "在说话",
  ended: "已结束",
};

/** The idle and length limits in seconds: /health voice.conversation idle_s and max_s, else the contract defaults. */
export interface Limits { idleS: number; maxS: number }
export const DEFAULT_LIMITS: Limits = { idleS: 60, maxS: 600 };

/** 「60 秒」「10 分钟」「2 分 30 秒」: seconds up to two minutes, then minutes. */
export function spanText(seconds: number): string {
  const total = Math.max(0, Math.round(seconds));
  if (total < 120) return `${total} 秒`;
  const minutes = Math.floor(total / 60);
  const rest = total % 60;
  return rest ? `${minutes} 分 ${rest} 秒` : `${minutes} 分钟`;
}

/**
 * Why a conversation ended, with that conversation's own limits. Null limits (an old record that did not keep them)
 * name the reason without a number: the current configuration may differ from the one the conversation ran with.
 */
export function endReasons(limits: Limits | null = DEFAULT_LIMITS): Record<string, string> {
  return {
    user_stop: "你手动结束了对话",
    idle: limits ? `${spanText(limits.idleS)}没有人说话，已自动结束` : "长时间没有人说话，已自动结束",
    max_duration: limits ? `对话满 ${spanText(limits.maxS)}，已自动结束` : "对话到了时长上限，已自动结束",
    cost_cap: "今天的云端费用到了上限，已自动结束",
    error: "出错了，对话已中断",
  };
}
export const END_REASONS = endReasons();

/** Short form for the history list. */
export function endShorts(limits: Limits | null = DEFAULT_LIMITS): Record<string, string> {
  return {
    user_stop: "手动结束", idle: limits ? `${spanText(limits.idleS)}无人说话` : "无人说话",
    max_duration: limits ? `满 ${spanText(limits.maxS)}` : "到时长上限",
    cost_cap: "费用上限", error: "出错",
  };
}
export const END_SHORT = endShorts();

export const endShort = (reason: string | null, limits?: Limits | null) =>
  (reason === null ? "进行中" : own(endShorts(limits), reason) ?? reason);

export function endReasonText(reason: string | null, limits?: Limits | null): string {
  if (reason === null) return "对话已结束";
  return own(endReasons(limits), reason) ?? `对话已结束（${reason}）`;
}

/** The note under an idle conversation tab. */
export const limitsText = (limits: Limits = DEFAULT_LIMITS) =>
  `${spanText(limits.idleS)}没人说话或满 ${spanText(limits.maxS)}会自动结束。`;

export const endTone = (reason: string | null): "quiet" | "warn" | "bad" =>
  reason === "error" ? "bad" : reason === "cost_cap" ? "warn" : "quiet";

/** HTTP 409 codes of POST /voice/conversation/start and /stop, in plain words with what to do. */
export const START_CODES: Record<string, string> = {
  conversation_active: "已经有一段连续对话在进行。",
  no_active_conversation: "现在没有进行中的连续对话，不用结束。",
  voice_input_unavailable: "麦克风用不了，或者本机语音识别还没准备好。稍等片刻再试。",
  microphone_permission_denied: "运行服务的电脑不允许使用麦克风。在系统设置里允许后重启服务。",
  voice_busy: "按住说话或唤醒词的那一轮还没结束，结束后再开。",
  selftest_active: "正在做声学自检，做完再开。",
  voice_window_active: "提醒正在等回应或正在执行，结束后再开。",
  ollama_unavailable: "本机的 Ollama 没有运行，生成不了回复。",
  voicestudio_unavailable: "本机的 VoiceStudio 没有运行，合成不了语音。",
  kokoro_unavailable: "本机的 Kokoro 模型没装好或读不到，合成不了语音。",
  ollama_tools_unsupported: "配置的 Ollama 模型不支持工具调用，换一个支持工具的模型。",
  ollama_local_model_required: "连续对话只能用本机的 Ollama 模型，现在配置的是远程模型。",
  voice_dialogue_disabled: "云端对话没有开启：服务配置的 voice_llm 不是 openai_realtime。",
  openai_key_missing: "服务没有拿到 OpenAI 密钥（OPENAI_API_KEY）。",
  openai_model_price_unknown: "这个 OpenAI 模型没有已知费率，服务不会开始云端对话。",
  cloud_cap_reached: "今天的云端费用已到上限，明天恢复；也可以改用本机引擎。",
};

export interface StartFailure { code: string | null; text: string }

/** Reads a failed start or stop. The contract shape is 409 with {detail: {code}}; anything else is shown as received. */
export function startFailure(error: unknown): StartFailure {
  if (!(error instanceof ApiError)) {
    return { code: null, text: `请求没有送达：${error instanceof Error ? error.message : String(error)}` };
  }
  let code: string | null = null;
  try {
    code = str(obj(JSON.parse(error.detail)).code);
  } catch {
    // Not JSON: not the contract shape.
  }
  if (error.status === 409 && code !== null) return { code, text: own(START_CODES, code) ?? `服务拒绝了请求（${code}）。` };
  if (error.status === null) return { code: null, text: `请求没有送达：${error.detail}` };
  return { code, text: `服务返回 ${error.status}：${error.detail}` };
}

/** 「开口 1.2 秒」: first_audio_ms, from the end of the user's speech to the first speaker request. */
export function latencyText(ms: number | null | undefined): string | null {
  if (ms === null || ms === undefined || !Number.isFinite(ms)) return null;
  return ms < 1000 ? `开口 ${Math.round(ms)} 毫秒` : `开口 ${(ms / 1000).toFixed(1)} 秒`;
}

// ---------------------------------------------------------------------------------------------------------------
// Engine

export type Engine = "local" | "openai_realtime";

const ENGINES = new Set(["local", "openai_realtime"]);
export const engineOf = (value: unknown): Engine | null => {
  const text = str(value);
  return text !== null && ENGINES.has(text) ? text as Engine : null;
};

/**
 * The engine of a conversation. Services that follow the contract report it: on records and stop answers (fixed
 * when the record was created), on the start answer and in /health while the conversation runs (when idle, /health
 * gives the configured engine for the next one). For older services: a positive cost confirms cloud use, and a
 * dialogue backend other than Realtime rules it out.
 */
export function conversationEngine(
  voice: unknown, record: Pick<ConversationRecord, "costUsd"> & { engine?: Engine | null } | null = null,
): Engine | null {
  if (record) {
    if (record.engine) return record.engine;
    return record.costUsd !== null && record.costUsd > 0 ? "openai_realtime" : null;
  }
  const status = conversationStatus(voice);
  if (status?.engine) return status.engine;
  const backend = str(obj(obj(voice).dialogue).backend);
  return backend !== null && backend !== "openai_realtime" ? "local" : null;
}

export const ENGINE_LABELS: Record<Engine, string> = { local: "本机运行", openai_realtime: "云端" };

// ---------------------------------------------------------------------------------------------------------------
// Health snapshot and history answers

export interface ConversationStatus {
  active: boolean;
  id: string | null;
  phase: LivePhase | null;
  startedMs: number | null;
  /** While active, the engine this conversation runs on; when idle, the configured one. Null from older services. */
  engine: Engine | null;
  /** idle_s and max_s; null from older services. */
  limits: Limits | null;
}

/** /health.voice.conversation; null when the service does not send it (older services). */
export function conversationStatus(voice: unknown): ConversationStatus | null {
  const raw = obj(voice).conversation;
  if (!raw || typeof raw !== "object") return null;
  const body = obj(raw);
  const phase = str(body.state);
  return {
    active: body.active === true,
    id: str(body.conversation_id),
    phase: phase !== null && LIVE_PHASES.has(phase) ? phase as LivePhase : null,
    startedMs: num(body.started_ms),
    engine: engineOf(body.engine),
    limits: limitsOf(body),
  };
}

/**
 * The engine and limits a conversation started with, from its `started` event (contract: `engine`, `idle_s`,
 * `max_s`; null on events from before the upgrade). Null when the events do not have that conversation's start.
 */
export function startedWith(events: StreamEvent[], id: string | null): { engine: Engine | null; limits: Limits | null } | null {
  if (id === null) return null;
  for (let i = events.length - 1; i >= 0; i--) {
    const event = events[i];
    if (event.kind === "voice_conversation" && event.data.conversation_id === id && event.data.phase === "started") {
      return { engine: engineOf(event.data.engine), limits: limitsOf(event.data) };
    }
  }
  return null;
}

/** idle_s and max_s of the health snapshot, a start answer, a started event or a record; null unless both are positive. */
export function limitsOf(body: unknown): Limits | null {
  const idleS = num(obj(body).idle_s);
  const maxS = num(obj(body).max_s);
  return idleS !== null && maxS !== null && idleS > 0 && maxS > 0 ? { idleS, maxS } : null;
}

export interface ConversationRecord {
  id: string;
  /** Fixed when the record was created; null from older services. */
  engine: Engine | null;
  /** idle_s and max_s fixed when the conversation started; null for old records (and absent from older panels' data). */
  limits?: Limits | null;
  startedMs: number;
  endedMs: number | null;
  endReason: string | null;
  turnCount: number;
  costUsd: number | null;
}

export function adaptRecord(raw: unknown): ConversationRecord | null {
  const body = obj(raw);
  const id = str(body.conversation_id);
  const startedMs = num(body.started_ms);
  if (!id || startedMs === null) return null;
  return {
    id, engine: engineOf(body.engine), limits: limitsOf(body), startedMs, endedMs: num(body.ended_ms), endReason: str(body.end_reason),
    turnCount: num(body.turn_count) ?? 0, costUsd: num(body.cost_usd_estimate),
  };
}

export function adaptPage(raw: unknown): { asOfSeq: number | null; conversations: ConversationRecord[] } {
  const body = obj(raw);
  const list = Array.isArray(body.conversations) ? body.conversations : [];
  return { asOfSeq: num(body.as_of_seq), conversations: list.map(adaptRecord).filter((row) => row !== null) };
}

export interface ConversationDetail extends ConversationRecord {
  asOfSeq: number;
  turns: ConvTurn[];
}

const TURN_STATUSES = new Set(["running", "completed", "cancelled", "error"]);

function timingsOf(value: unknown): Record<string, number | null> | null {
  if (!value || typeof value !== "object") return null;
  const out: Record<string, number | null> = {};
  for (const [key, item] of Object.entries(value as Obj)) out[key] = num(item);
  return out;
}

export function adaptDetail(raw: unknown): ConversationDetail | null {
  const record = adaptRecord(raw);
  if (!record) return null;
  const body = obj(raw);
  const turns: ConvTurn[] = [];
  for (const item of Array.isArray(body.turns) ? body.turns : []) {
    const row = obj(item);
    const turn = num(row.turn);
    if (turn === null) continue;
    const status = str(row.status);
    const reply = str(row.reply);
    turns.push({
      turn, user: str(row.user_message) ?? "", userFinal: true,
      pieces: reply ? [reply] : [], assistantFinal: status !== "running" && reply !== null,
      status: status !== null && TURN_STATUSES.has(status) ? status as TurnStatus : "running",
      timings: timingsOf(row.timings),
    });
  }
  turns.sort((a, b) => a.turn - b.turn);
  return { ...record, asOfSeq: num(body.as_of_seq) ?? 0, turns };
}

// ---------------------------------------------------------------------------------------------------------------
// Turns: one reducer for history answers and live events

const CONVERSATION_KINDS = new Set(["voice_conversation", "voice_transcript", "voice_turn"]);

/** The events of one conversation, by conversation_id (voice_turn also carries it as chain_id). */
export function isConversationEvent(event: Pick<StreamEvent, "kind" | "data">, id?: string): boolean {
  if (!CONVERSATION_KINDS.has(event.kind)) return false;
  const data = obj(event.data);
  if (event.kind === "voice_turn" && data.trigger !== "conversation") return false;
  return id === undefined || data.conversation_id === id || (event.kind === "voice_turn" && data.chain_id === id);
}

function upsert(turns: ConvTurn[], number: number): ConvTurn {
  let found = turns.find((turn) => turn.turn === number);
  if (!found) {
    found = { turn: number, user: "", userFinal: false, pieces: [], assistantFinal: false, status: "running", timings: null };
    turns.push(found);
    turns.sort((a, b) => a.turn - b.turn);
  }
  return found;
}

/**
 * Joins the assistant's pieces. Deltas are appended as given (the contract: 「assistant.delta 的 text 直接追加」); the
 * local engine already puts the space between sentences into the delta.
 */
export const joinPieces = (pieces: string[]) => pieces.join("");

/**
 * A piece as displayed. The local engine starts every sentence after the first with a space, which is right between
 * English sentences but shows as a gap after Chinese punctuation; only that space is dropped, the text is kept.
 */
const CJK_PUNCT = "\\u3000-\\u303f\\uff00-\\uffef\\u2026";
const SPACE_AFTER_CJK = new RegExp(`([${CJK_PUNCT}]) (?=[^\\x00-\\x7f])`, "g");
export function displayPiece(previous: string | undefined, piece: string): string {
  // Within a piece too: a reply read back from the record is one piece with the spaces in it.
  let text = piece.replace(SPACE_AFTER_CJK, "$1");
  if (previous && new RegExp(`[${CJK_PUNCT}]$`).test(previous) && /^ [^ ]/.test(text)) text = text.slice(1);
  return text;
}

/**
 * Applies one voice_transcript or voice_turn event to a list of turns (copied on write).
 *
 * assistant.final carries the whole reply. When it continues what the deltas already showed, only the rest is added
 * as one more piece, so text on screen never moves; when it disagrees, the final text replaces the pieces.
 */
export function applyTurnEvent(turns: ConvTurn[], event: Pick<StreamEvent, "kind" | "data">): ConvTurn[] {
  const data = obj(event.data);
  const next = turns.map((turn) => ({ ...turn, pieces: [...turn.pieces] }));
  if (event.kind === "voice_transcript") {
    const number = num(data.turn);
    const role = str(data.role);
    const phase = str(data.phase);
    const text = str(data.text);
    if (number === null || text === null) return turns;
    const turn = upsert(next, number);
    if (role === "user") {
      if (phase === "partial" && turn.userFinal) return turns;
      turn.user = text;
      if (phase === "final") turn.userFinal = true;
    } else if (role === "assistant") {
      if (turn.assistantFinal) return turns;
      if (phase === "delta") {
        if (text) turn.pieces.push(text);
      } else if (phase === "final") {
        const shown = joinPieces(turn.pieces);
        if (text.startsWith(shown)) {
          if (text.length > shown.length) turn.pieces.push(text.slice(shown.length));
        } else {
          turn.pieces = text ? [text] : [];
        }
        turn.assistantFinal = true;
      }
    } else {
      return turns;
    }
    return next;
  }
  if (event.kind === "voice_turn") {
    const number = num(data.round);
    if (number === null) return turns;
    const turn = upsert(next, number);
    const phase = str(data.phase);
    turn.status = phase === "ended" ? "completed" : phase === "cancelled" ? "cancelled" : phase === "error" ? "error" : turn.status;
    turn.timings = timingsOf(data.timings) ?? turn.timings;
    return next;
  }
  return turns;
}

// ---------------------------------------------------------------------------------------------------------------
// The current conversation

interface PhaseMark { id: string; phase: ConvPhase; startedMs: number | null; endedMs: number | null; endReason: string | null; seq: number }

/** Newest voice_conversation event of any conversation, and the newest per conversation. */
function phaseMarks(events: StreamEvent[]): { latest: PhaseMark | null; byId: Map<string, PhaseMark> } {
  const byId = new Map<string, PhaseMark>();
  let latest: PhaseMark | null = null;
  for (const event of events) {
    if (event.kind !== "voice_conversation") continue;
    const data = obj(event.data);
    const id = str(data.conversation_id);
    const phase = str(data.phase);
    if (!id || !phase || (phase !== "ended" && !LIVE_PHASES.has(phase))) continue;
    const previous = byId.get(id);
    // Ended is final for a conversation; an older phase never replaces a newer one.
    if (previous && (previous.phase === "ended" || previous.seq > event.seq)) continue;
    const mark: PhaseMark = {
      id, phase: phase as ConvPhase, startedMs: num(data.started_ms) ?? previous?.startedMs ?? null,
      endedMs: num(data.ended_ms), endReason: phase === "ended" ? str(data.end_reason) : null, seq: event.seq,
    };
    byId.set(id, mark);
    if (!latest || event.seq >= latest.seq) latest = mark;
  }
  return { latest, byId };
}

export interface HealthSnapshot { status: ConversationStatus | null; latestSeq: number | null }
export type ConversationIdentity = Pick<ConversationView, "id" | "startedMs">;

/**
 * Which conversation the panel shows and its phase. A /health answer counts when its latest_event_seq is at least the
 * seq of the newest phase event: then the service's own view is newer than the events the page has.
 */
export function currentConversation(
  events: StreamEvent[], health: HealthSnapshot | null, detail: ConversationDetail | null,
  known: ConversationIdentity | null = null, stopped: ConversationRecord | null = null,
): ConversationView | null {
  const { latest, byId } = phaseMarks(events);
  const status = health?.status ?? null;
  const healthNewer = status !== null && health?.latestSeq !== null && health?.latestSeq !== undefined
    && (latest === null || health.latestSeq >= latest.seq);
  let id: string | null = latest?.id ?? null;
  let phase: ConvPhase | null = latest?.phase ?? null;
  let startedMs = latest?.startedMs ?? null;
  let endedMs = latest?.endedMs ?? null;
  let endReason = latest?.endReason ?? null;
  // A conversation found through health may have no phase events in this tab's log.
  if (known && (id === null || (known.startedMs !== null && startedMs !== null && known.startedMs > startedMs))) {
    id = known.id;
    startedMs = known.startedMs;
    phase = "started";
    endedMs = null;
    endReason = null;
  }
  if (healthNewer && status) {
    if (status.active && status.id) {
      const mark = byId.get(status.id);
      if (mark?.phase === "ended") {
        // The service may still report it for the moment the end is written; the event is final.
      } else {
        id = status.id;
        phase = status.phase ?? mark?.phase ?? "started";
        startedMs = status.startedMs ?? mark?.startedMs ?? null;
        endedMs = null;
        endReason = null;
      }
    } else if (!status.active && phase !== null && phase !== "ended") {
      // It ended while the page was not hearing events; the reason comes from the record when it was read.
      phase = "ended";
    }
  }
  if (id === null && detail) id = detail.id;
  if (id === null) return null;
  const record = detail && detail.id === id ? detail : null;
  const stop = stopped?.id === id ? stopped : null;
  if (stop?.endedMs != null || record?.endedMs != null) phase = "ended";
  if (phase === null) phase = record ? (record.endedMs !== null ? "ended" : "started") : "started";
  if (phase === "ended") {
    endedMs ??= stop?.endedMs ?? record?.endedMs ?? null;
    endReason ??= stop?.endReason ?? record?.endReason ?? null;
  }
  startedMs ??= record?.startedMs ?? null;
  let turns = record ? record.turns : [];
  const after = record?.asOfSeq ?? -Infinity;
  for (const event of events) {
    if (event.seq <= after || event.kind === "voice_conversation" || !isConversationEvent(event, id)) continue;
    turns = applyTurnEvent(turns, event);
  }
  if (phase === "ended") {
    // Turns still open when it ended were cut off; the service marks them the same way in the record.
    turns = turns.map((turn) => turn.status === "running" ? { ...turn, status: endReason === "error" ? "error" : "cancelled" } : turn);
  }
  return { id, startedMs, phase, endedMs, endReason, turns, costUsd: stop?.costUsd ?? record?.costUsd ?? null };
}

/** A read-only replay of a history record: the same view the live panel renders. */
export function replayView(detail: ConversationDetail): ConversationView {
  return {
    id: detail.id, startedMs: detail.startedMs, phase: detail.endedMs === null ? "started" : "ended",
    endedMs: detail.endedMs, endReason: detail.endReason, turns: detail.turns, costUsd: detail.costUsd,
  };
}

/** chat turns that belong to a continuous conversation (chat_start and chat ends carry conversation_id). */
export function conversationChatIds(events: StreamEvent[]): Set<number> {
  const ids = new Set<number>();
  for (const event of events) {
    if (event.kind.startsWith("chat_") && event.turn_id !== null && typeof obj(event.data).conversation_id === "string") ids.add(event.turn_id);
    if (event.kind === "voice_turn" && obj(event.data).trigger === "conversation") {
      const chat = num(obj(event.data).chat_turn_id);
      if (chat !== null) ids.add(chat);
    }
  }
  return ids;
}
