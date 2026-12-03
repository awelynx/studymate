import { ApiError } from "../api/client";
import type { StreamEvent } from "../api/types";
import { own } from "./lookup";

/**
 * Free voice conversation: POST /voice/turn/start and /voice/turn/stop, the voice_turn stream event, GET /voice/turn,
 * /health.voice.dialogue, the voice fields of chat end events in /chat/history, and the wake word (/health.voice.wake,
 * POST /voice/wake, voice_wake). Shapes follow docs/dashboard-service-contract.md, 「自由语音对话」; everything that
 * depends on them is in this file.
 *
 * The microphone is on the computer that runs the service. The page never captures audio itself.
 */

type Obj = Record<string, unknown>;
const obj = (value: unknown): Obj => (value && typeof value === "object" && !Array.isArray(value) ? value as Obj : {});
const num = (value: unknown): number | null => (typeof value === "number" && Number.isFinite(value) ? value : null);
const str = (value: unknown): string | null => (typeof value === "string" && value !== "" ? value : null);

/** Contract: a push-to-talk press lasts at most 20 s; a follow-up window at most 6 s; at most four rounds. */
export const PTT_LIMIT_MS = 20_000;
export const PTT_WARN_MS = 15_000;
export const FOLLOWUP_WINDOW_MS = 6_000;
export const MAX_ROUNDS = 4;
/** A press shorter than this still starts and stops, but the control explains how to use it. */
export const SHORT_TAP_MS = 300;
/** Waited past the contract's listening limits before the stage counts as stalled. */
export const STALL_MARGIN_MS = 5_000;
/**
 * Recognition, model, synthesis and playback have no limit in the contract; the service's model and synthesis
 * requests time out after 30 s, board playback after a few seconds more. Past this without an event: stalled.
 */
export const WORK_STALL_MS = 45_000;
/** How long a finished round stays on the stage bar (a follow-up round usually starts within this). */
export const ENDED_LINGER_MS = 1_500;
/** How long an error, an empty round or 「没有收到后续状态」 stays before the bar collapses. */
export const NOTICE_LINGER_MS = 6_000;
/** Today's cloud estimate counts as close to the cap from this share on. */
export const CAP_NEAR_RATIO = 0.8;

// ---------------------------------------------------------------------------------------------------------------
// Reason and error codes

/** Codes from /health.voice.dialogue.reason and from 409 answers of the voice and chat endpoints. */
export const VOICE_CODES: Record<string, string> = {
  voice_dialogue_disabled: "语音对话未开启（服务配置 voice_llm 为 none）",
  disabled: "语音对话未开启（服务配置 voice_llm 为 none）",
  starting: "语音对话正在准备：收音和对话后端启动中",
  voice_input_unavailable: "收音不可用：服务没有开启收音（voice_input），或收音依赖缺失",
  voicestudio_unavailable: "语音合成后端没有启动（VoiceStudio）",
  microphone_permission_denied: "麦克风权限被拒绝：在运行服务的电脑上允许麦克风后重启服务",
  openai_key_missing: "没有配置 OpenAI 密钥：服务进程没有收到 OPENAI_API_KEY",
  openai_model_price_unknown: "这个 OpenAI 模型没有已核实的价格，服务不提交音频",
  cloud_cap_reached: "今天的云端对话估算花费已到上限，明天恢复",
  selftest_active: "正在做声学自检，稍后再试",
  chat_busy: "文字对话进行中，结束后才能说话",
  voice_busy: "语音对话进行中，结束后再发送",
  no_active_turn: "当前没有进行中的语音对话",
  closing: "服务正在关闭",
};

/** Not faults: off by configuration, still starting, or waiting for the other conversation. Shown in neutral colour. */
const NEUTRAL_CODES = new Set(["voice_dialogue_disabled", "disabled", "starting", "closing"]);

/** Codes on the end of a round (voice_turn reason, chat end code of a voice turn). */
export const TURN_REASONS: Record<string, string> = {
  silence: "没有听到说话",
  ambient: "只听到环境声，没有识别出说话",
  recognition_failed: "识别失败",
  model_failed: "语言模型出错",
  synthesis_failed: "语音合成失败",
  playback_failed: "板子播放失败",
  no_playable_sentence: "回复里没有能播放的句子",
  voice_clip_missing: "缺少预合成的提示音",
  session_command_failed: "会话指令执行失败",
  voice_turn_failed: "语音对话出错",
  interrupted: "服务重启，这一轮没有完成",
  openai_connect_timeout: "5 秒内没有连上 OpenAI",
  openai_realtime_unavailable: "连不上 OpenAI 实时语音",
  openai_realtime_request_failed: "OpenAI 实时语音请求失败",
  openai_realtime_response_incomplete: "OpenAI 的回复没有完整返回",
  openai_realtime_empty_audio: "OpenAI 没有返回回复音频",
  openai_speech_text_mismatch: "OpenAI 回复的音频和文字对不上",
  pcm_conversion_failed: "音频格式转换失败",
  tool_loop_limit: "模型调用工具次数过多，已停止",
  openai_key_missing: "没有配置 OpenAI 密钥",
  openai_model_price_unknown: "OpenAI 模型没有已核实的价格",
  cloud_cap_reached: "今天的云端花费已到上限",
};

export const codeText = (code: string | null, table: Record<string, string> = VOICE_CODES) =>
  code === null ? null : own(table, code) ?? code;

export interface VoiceFailure {
  /** Machine code when the answer carried one; null otherwise. */
  code: string | null;
  /** Chinese text for the user: the code's description, the unknown code as is, or status and body. */
  text: string;
}

/**
 * Reads a failed voice or chat request. The contract shape is HTTP 409 with { detail: { code } }. Any other shape
 * (a 404 from an older service, a proxy error) shows status and text as received.
 */
export function voiceFailure(error: unknown): VoiceFailure {
  if (!(error instanceof ApiError)) return { code: null, text: error instanceof Error ? error.message : String(error) };
  let code: string | null = null;
  try {
    code = str(obj(JSON.parse(error.detail)).code);
  } catch {
    // Not JSON: not the contract shape.
  }
  if (code !== null) return { code, text: codeText(code)! };
  return { code: null, text: error.status === null ? error.message : `返回 ${error.status}：${error.detail}` };
}

/** US dollars as the contract gives them (estimates); null shows 「—」. Small per-round amounts keep four decimals. */
export function formatCloudAmount(value: number | null | undefined, digits = 2): string {
  return value === null || value === undefined || !Number.isFinite(value) ? "—" : `$${value.toFixed(digits)}`;
}

// ---------------------------------------------------------------------------------------------------------------
// /health.voice.dialogue and GET /voice/turn

/** A round as GET /voice/turn and /health.voice.dialogue.active describe it. */
export interface TurnSnapshot {
  voiceTurnId: string;
  chainId: string;
  round: number;
  trigger: string;
  phase: string;
  phaseTs: number;
  followupDeadline: number | null;
}

export function adaptTurnSnapshot(raw: unknown): TurnSnapshot | null {
  const body = obj(raw);
  const voiceTurnId = str(body.voice_turn_id);
  const phase = str(body.phase);
  const phaseTs = num(body.phase_ts_ms);
  if (!voiceTurnId || !phase || phaseTs === null || own(RANK, phase) === undefined) return null;
  return {
    voiceTurnId, chainId: str(body.chain_id) ?? voiceTurnId, round: num(body.round) ?? 1, trigger: str(body.trigger) ?? "ptt",
    phase, phaseTs, followupDeadline: num(body.followup_deadline_ms),
  };
}

export interface DialogueHealth {
  /** False when /health has no voice.dialogue (an older service): the control stays disabled and says so. */
  known: boolean;
  available: boolean;
  code: string | null;
  backend: string | null;
  model: string | null;
  active: TurnSnapshot | null;
  /** local or openai; null when the service does not say. */
  provider: string | null;
  /** The user's voice goes to OpenAI when they talk. */
  cloudAudio: boolean;
  /** Today's estimated cloud spend and the daily cap, US dollars; null in local mode or when missing. */
  todayUsd: number | null;
  capUsd: number | null;
}

export function dialogueHealth(voice: unknown): DialogueHealth {
  const v = obj(voice);
  if (!("dialogue" in v)) {
    return {
      known: false, available: false, code: null, backend: null, model: null, active: null, provider: null, cloudAudio: false,
      todayUsd: null, capUsd: null,
    };
  }
  const d = obj(v.dialogue);
  const available = d.available === true;
  return {
    known: true, available, code: available ? null : str(d.reason), backend: str(d.backend), model: str(d.model),
    active: adaptTurnSnapshot(d.active), provider: str(d.provider), cloudAudio: d.cloud_audio === true,
    todayUsd: num(d.cloud_today_estimated_usd), capUsd: num(d.cloud_daily_usd_cap),
  };
}

export type SpendLevel = "ok" | "near" | "reached" | "unknown";

/** Today's spend against the cap: at or past it, from 80 % on, or below. */
export function spendLevel(health: Pick<DialogueHealth, "todayUsd" | "capUsd">): SpendLevel {
  if (health.todayUsd === null || health.capUsd === null) return "unknown";
  if (health.todayUsd >= health.capUsd) return "reached";
  if (health.capUsd > 0 && health.todayUsd >= health.capUsd * CAP_NEAR_RATIO) return "near";
  return "ok";
}

export interface PttBlock {
  code: string | null;
  text: string;
  /** muted: off by configuration or waiting; warn: the other conversation; bad: a real fault. */
  tone: "muted" | "warn" | "bad";
}

/** Why push-to-talk cannot be used now, or null. Health first, then the text conversation. */
export function pttBlock(health: DialogueHealth | null, textRunning: boolean): PttBlock | null {
  if (health === null) return { code: null, text: "还没有读到服务状态", tone: "muted" };
  if (!health.known) return { code: null, text: "服务没有提供语音对话状态（/health 缺少 voice.dialogue），可能是旧版服务", tone: "bad" };
  if (!health.available) {
    if (health.code === null) return { code: null, text: "语音对话暂不可用", tone: "muted" };
    return { code: health.code, text: codeText(health.code)!, tone: NEUTRAL_CODES.has(health.code) ? "muted" : "bad" };
  }
  if (textRunning) return { code: "chat_busy", text: VOICE_CODES.chat_busy, tone: "warn" };
  return null;
}

// ---------------------------------------------------------------------------------------------------------------
// Clock offset between the page and the service

/**
 * Page time minus service time, estimated as the smallest (arrival − ts_ms) over recent stream events. Latency only
 * makes a sample larger, so the minimum is the clock difference plus the shortest delivery delay.
 */
export class ClockOffset {
  private samples: number[] = [];
  constructor(private keep = 40) {}
  add(serverTs: number, receivedAt: number) {
    this.samples.push(receivedAt - serverTs);
    if (this.samples.length > this.keep) this.samples.shift();
  }
  get value(): number | null {
    return this.samples.length ? Math.min(...this.samples) : null;
  }
}

// ---------------------------------------------------------------------------------------------------------------
// Stage bar: the current round, from voice_turn events and GET /voice/turn

/**
 * Order of phases within one round. Local and OpenAI phases share it; phases of the same rank can come in either
 * order (the OpenAI transcript may arrive after the first audio). truncated and tool_called only mark the round.
 */
const RANK: Record<string, number> = {
  started: 0, listening: 1, captured: 2, connecting: 3, submitted: 4, transcribed: 5, filler_started: 5,
  first_sentence: 6, first_audio: 6, synthesized: 7, playback_started: 8, response_audio_done: 8,
  ended: 9, cancelled: 9, error: 9,
};
const FINAL = new Set(["ended", "cancelled", "error"]);
const MARKS = new Set(["truncated", "tool_called"]);

export interface StageTurn {
  voiceTurnId: string;
  chainId: string;
  round: number;
  trigger: string;
  phase: string;
  rank: number;
  /** Service time of the latest phase. */
  phaseTs: number;
  /** Page time when the latest phase (or a confirmation of it) arrived; stall checks use this, not service time. */
  receivedAt: number;
  /** Service time when listening began, and page time it arrived; null before listening. */
  listeningTs: number | null;
  listeningAt: number | null;
  /** Follow-up window: the service's deadline (Unix ms, service clock); null otherwise. */
  followupDeadline: number | null;
  filler: boolean;
  sentences: number;
  truncated: boolean;
  /** Last local tool the OpenAI model called in this round. */
  tool: string | null;
  reason: string | null;
}

export interface StageState {
  turn: StageTurn | null;
  /** Highest event seq applied; older and repeated events change nothing. */
  seq: number;
  /** Chains replaced by a newer press (interrupted); their late events do not move the bar. */
  superseded: string[];
  /** 「没有收到后续状态」: set when a stalled round was confirmed gone; page time. */
  lostAt: number | null;
  /** Page minus service clock (ClockOffset); null until stream events arrived. */
  offset: number | null;
}

export const emptyStage = (): StageState => ({ turn: null, seq: 0, superseded: [], lostAt: null, offset: null });

const supersede = (state: StageState, chainId: string) =>
  state.superseded.includes(chainId) ? state.superseded : [...state.superseded.slice(-15), chainId];

/** Applies one voice_turn event: only forward (by seq, then round and phase order within a chain). */
export function applyStageEvent(state: StageState, event: Pick<StreamEvent, "seq" | "ts_ms" | "data">, receivedAt: number): StageState {
  const data = obj(event.data);
  const voiceTurnId = str(data.voice_turn_id);
  const phase = str(data.phase);
  if (!voiceTurnId || !phase || event.seq <= state.seq) return state;
  const next: StageState = { ...state, seq: event.seq };
  const chainId = str(data.chain_id) ?? voiceTurnId;
  if (state.superseded.includes(chainId)) return next;
  const round = num(data.round) ?? 1;
  const trigger = str(data.trigger) ?? "ptt";
  const current = state.turn;
  const same = current && current.voiceTurnId === voiceTurnId ? current : null;
  if (MARKS.has(phase)) {
    if (same && same.rank !== 9) {
      next.turn = phase === "truncated" ? { ...same, truncated: true } : { ...same, tool: str(data.tool) ?? same.tool };
    }
    return next;
  }
  const rank = own(RANK, phase);
  if (rank === undefined) return next;
  if (current && current.chainId === chainId && round < current.round) return next;
  if (same) {
    if (same.rank === 9) return next;
    const filler = same.filler || phase === "filler_started";
    if (rank < same.rank) {
      // An earlier-ranked phase arriving late (the OpenAI transcript after the first audio) only adds its mark.
      if (filler !== same.filler) next.turn = { ...same, filler };
      return next;
    }
    const listening = phase === "listening" && same.listeningTs === null;
    next.turn = {
      ...same, phase, rank, phaseTs: event.ts_ms, receivedAt, filler,
      sentences: same.sentences + (phase === "synthesized" ? 1 : 0),
      listeningTs: listening ? event.ts_ms : same.listeningTs, listeningAt: listening ? receivedAt : same.listeningAt,
      followupDeadline: num(data.followup_deadline_ms) ?? same.followupDeadline,
      reason: FINAL.has(phase) ? str(data.reason) : same.reason,
    };
    next.lostAt = null;
    return next;
  }
  if (current && current.chainId !== chainId && current.rank !== 9) next.superseded = supersede(state, current.chainId);
  next.turn = {
    voiceTurnId, chainId, round, trigger, phase, rank, phaseTs: event.ts_ms, receivedAt,
    listeningTs: phase === "listening" ? event.ts_ms : null, listeningAt: phase === "listening" ? receivedAt : null,
    followupDeadline: num(data.followup_deadline_ms),
    filler: phase === "filler_started", sentences: phase === "synthesized" ? 1 : 0, truncated: false, tool: null,
    reason: FINAL.has(phase) ? str(data.reason) : null,
  };
  next.lostAt = null;
  return next;
}

/**
 * Applies a GET /voice/turn answer (or /health.voice.dialogue.active). `issuedAt` is when the request was sent: an
 * empty answer only ends a round nothing has been heard about since then. Older answers never replace newer state.
 * `lost` marks the round as 「没有收到后续状态」 (used when confirming a stall).
 */
export function applyStageQuery(
  state: StageState, snapshot: TurnSnapshot | null, at: { issuedAt: number; receivedAt: number; lost?: boolean },
): StageState {
  const current = state.turn;
  if (snapshot === null) {
    if (!current || current.rank === 9 || current.receivedAt > at.issuedAt) return state;
    return { ...state, turn: null, lostAt: at.lost ? at.receivedAt : state.lostAt };
  }
  if (state.superseded.includes(snapshot.chainId)) return state;
  const rank = RANK[snapshot.phase];
  if (current) {
    if (current.chainId === snapshot.chainId) {
      const order = Math.sign(snapshot.round - current.round) || Math.sign(rank - current.rank)
        || Math.sign(snapshot.phaseTs - current.phaseTs);
      // The service still reports this round (at this or an earlier phase): it is alive, the bar keeps its newer phase.
      if (order <= 0 && snapshot.voiceTurnId === current.voiceTurnId && current.rank !== 9) {
        return {
          ...state,
          turn: {
            ...current, receivedAt: Math.max(current.receivedAt, at.receivedAt),
            followupDeadline: current.followupDeadline ?? snapshot.followupDeadline,
          },
        };
      }
      if (order <= 0) return state;
      if (snapshot.round === current.round && current.rank === 9) return state;
    } else if (snapshot.phaseTs <= current.phaseTs) {
      return state;
    }
  }
  const sameTurn = current?.voiceTurnId === snapshot.voiceTurnId ? current : null;
  const listening = snapshot.phase === "listening";
  return {
    ...state,
    superseded: current && current.chainId !== snapshot.chainId && current.rank !== 9 ? supersede(state, current.chainId) : state.superseded,
    lostAt: null,
    turn: {
      voiceTurnId: snapshot.voiceTurnId, chainId: snapshot.chainId, round: snapshot.round, trigger: snapshot.trigger,
      phase: snapshot.phase, rank, phaseTs: snapshot.phaseTs, receivedAt: at.receivedAt,
      listeningTs: sameTurn?.listeningTs ?? (listening ? snapshot.phaseTs : null),
      listeningAt: sameTurn?.listeningAt ?? (listening ? at.receivedAt : null),
      followupDeadline: snapshot.followupDeadline,
      filler: (sameTurn?.filler ?? false) || (rank > RANK.filler_started && rank < 9),
      sentences: sameTurn?.sentences ?? 0, truncated: sameTurn?.truncated ?? false, tool: sameTurn?.tool ?? null,
      reason: null,
    },
  };
}

/** Records a clock sample; returns the same state when the estimate did not move by more than 20 ms. */
export function withOffset(state: StageState, offset: number | null): StageState {
  if (offset === null || (state.offset !== null && Math.abs(state.offset - offset) <= 20)) return state;
  return { ...state, offset };
}

const isFollowupListening = (turn: StageTurn) => turn.phase === "listening" && turn.trigger === "followup";

/** Length of the follow-up window this round has: its deadline minus its start, at most the contract's 6 s. */
const followupWindow = (turn: StageTurn) => {
  const start = turn.listeningTs ?? turn.phaseTs;
  const deadline = turn.followupDeadline ?? start + FOLLOWUP_WINDOW_MS;
  return Math.min(FOLLOWUP_WINDOW_MS, Math.max(0, deadline - start));
};

/**
 * Time left in the follow-up window: the service's deadline moved to page time with the clock offset. Without an
 * offset the page clock is used as is, and either way the result stays within the window's length.
 */
export function followupRemaining(turn: StageTurn, now: number, offset: number | null): number | null {
  if (!isFollowupListening(turn)) return null;
  const start = turn.listeningTs ?? turn.phaseTs;
  const deadline = turn.followupDeadline ?? start + FOLLOWUP_WINDOW_MS;
  return Math.min(followupWindow(turn), Math.max(0, deadline + (offset ?? 0) - now));
}

/** Page time when the service started listening (from the event's service time), or null before listening. */
export function listeningSince(turn: StageTurn | null, offset: number | null): number | null {
  if (!turn || turn.listeningTs === null) return null;
  return offset !== null ? turn.listeningTs + offset : turn.listeningAt;
}

/** How long a phase may go without a following event before it counts as stalled; null when it cannot stall. */
export function stallLimit(turn: StageTurn): number | null {
  if (turn.rank === 9) return null;
  if (isFollowupListening(turn)) return followupWindow(turn) + STALL_MARGIN_MS;
  if (turn.rank <= RANK.listening) return PTT_LIMIT_MS + STALL_MARGIN_MS;
  return WORK_STALL_MS;
}

export const isStalled = (turn: StageTurn | null, now: number) => {
  const limit = turn ? stallLimit(turn) : null;
  return turn !== null && limit !== null && now - turn.receivedAt > limit;
};

export type Stage =
  | "idle" | "preparing" | "listening" | "followup" | "recognizing" | "connecting" | "thinking" | "answering"
  | "ended" | "empty" | "cancelled" | "error" | "lost";

export interface StageView {
  stage: Stage;
  /** Stage name; what the screen reader announces once per change. */
  label: string;
  detail: string | null;
  round: number | null;
  trigger: string | null;
  /** Follow-up window only: time left (ms). */
  remainingMs: number | null;
  /** Shown at all (false once a finished round has lingered). */
  visible: boolean;
  /** Something is in progress (status-bar flag, text send disabled). */
  active: boolean;
  voiceTurnId: string | null;
}

const hidden = (stage: Stage = "idle"): StageView => ({
  stage, label: "空闲", detail: null, round: null, trigger: null, remainingMs: null, visible: false, active: false, voiceTurnId: null,
});

const TRIGGER_START: Record<string, string> = { ptt: "等板子上正在播放的内容结束后开麦", followup: "准备接着听", wake: "听到唤醒词，准备收音" };

export function stageView(state: StageState, now: number, options: { cloud?: boolean } = {}): StageView {
  const turn = state.turn;
  if (!turn) {
    if (state.lostAt !== null && now - state.lostAt < NOTICE_LINGER_MS) {
      return { ...hidden("lost"), label: "没有收到后续状态", detail: "语音对话的状态中断了，已回到空闲", visible: true };
    }
    return hidden();
  }
  const base = { round: turn.round, trigger: turn.trigger, remainingMs: null, visible: true, active: true, voiceTurnId: turn.voiceTurnId };
  const lingered = (ms: number) => now - turn.receivedAt >= ms;
  const model = options.cloud ? "OpenAI" : "模型";
  const tool = turn.tool ? `，模型在调用本机工具 ${turn.tool}` : "";
  switch (turn.phase) {
    case "ended": {
      if (turn.reason === "silence" || turn.reason === "ambient") {
        return { ...base, stage: "empty", label: "没识别出内容", detail: TURN_REASONS[turn.reason], active: false, visible: !lingered(NOTICE_LINGER_MS) };
      }
      return { ...base, stage: "ended", label: "结束", detail: null, active: false, visible: !lingered(ENDED_LINGER_MS) };
    }
    case "cancelled":
      return { ...base, stage: "cancelled", label: "已打断", detail: null, active: false, visible: !lingered(ENDED_LINGER_MS) };
    case "error":
      return {
        ...base, stage: "error", label: "出错", detail: codeText(turn.reason, TURN_REASONS) ?? "服务没有给出原因", active: false,
        visible: !lingered(NOTICE_LINGER_MS),
      };
    case "started":
      return { ...base, stage: "preparing", label: "准备收音", detail: own(TRIGGER_START, turn.trigger) ?? "准备收音" };
    case "listening":
      if (isFollowupListening(turn)) {
        return {
          ...base, stage: "followup", label: "接着听", detail: "回复已播完，可以直接接着说",
          remainingMs: followupRemaining(turn, now, state.offset),
        };
      }
      return { ...base, stage: "listening", label: "正在听", detail: turn.trigger === "ptt" ? "松开结束" : "说完停一下就结束" };
    case "captured":
      return options.cloud
        ? { ...base, stage: "recognizing", label: "提交中", detail: "把这段录音交给 OpenAI" }
        : { ...base, stage: "recognizing", label: "识别中", detail: "把这段录音转成文字" };
    case "connecting":
      return { ...base, stage: "connecting", label: "连接中", detail: "正在连接 OpenAI，最多等 5 秒" };
    case "first_audio":
      return { ...base, stage: "thinking", label: "思考中", detail: `回复音频已到，准备播放${tool}` };
    case "playback_started":
    case "response_audio_done":
      return {
        ...base, stage: "answering", label: "正在回答",
        detail: `板子在播放回复${turn.sentences > 1 ? `，已合成 ${turn.sentences} 句` : ""}${turn.truncated ? "（有句子过长被截短）" : ""}`,
      };
    default:
      return {
        ...base, stage: "thinking", label: "思考中",
        detail: `${turn.filler ? `板子在说垫话，等${model}的回答` : `等${model}的回答`}${tool}`,
      };
  }
}

/** What the hold-to-talk control shows for its own press, from the service's phase (never from the browser alone). */
export type PressPhase = "waiting" | "preparing" | "listening" | "captured";

/**
 * The phase of the round this press started: before the service answered or before it reports listening the press is
 * 「准备收音」; listening while the service listens; after it the capture is over and the press can be let go.
 */
export function pressPhase(stage: StageState, pressTurnId: string | null): PressPhase {
  const turn = stage.turn;
  if (pressTurnId === null || !turn || turn.voiceTurnId !== pressTurnId) return pressTurnId === null ? "waiting" : "preparing";
  if (turn.rank < RANK.listening) return "preparing";
  if (turn.phase === "listening") return "listening";
  return "captured";
}

// ---------------------------------------------------------------------------------------------------------------
// Rounds for the message list

export interface VoiceRound {
  voiceTurnId: string;
  chainId: string;
  round: number;
  trigger: string;
  chatTurnId: number | null;
  /** Service time of the first event seen for the round (started, else listening). */
  startedTs: number | null;
  /** Service time the round started listening; the origin of a follow-up round's timings. */
  listeningTs: number | null;
  firstSeq: number;
  /** Highest phase reached: the round has been captured (the user bubble shows 「识别中…」 until the transcript). */
  captured: boolean;
  /** transcribed data.text. */
  transcript: string | null;
  /** playback_started data.text, in order; empty strings (no new text) are kept out. */
  segments: string[];
  final: { phase: string; reason: string | null; ts: number; seq: number; timings: Obj; estimatedUsd: number | null } | null;
}

/** Rounds seen on this page, by voice_turn_id. Only live events carry them. */
export function voiceRounds(events: StreamEvent[]): Map<string, VoiceRound> {
  const rounds = new Map<string, VoiceRound>();
  for (const event of events) {
    if (event.kind !== "voice_turn") continue;
    const data = obj(event.data);
    // Continuous conversation rounds are shown by the conversation view.
    if (data.trigger === "conversation") continue;
    const id = str(data.voice_turn_id);
    const phase = str(data.phase);
    if (!id || !phase) continue;
    let round = rounds.get(id);
    if (!round) {
      round = {
        voiceTurnId: id, chainId: str(data.chain_id) ?? id, round: num(data.round) ?? 1, trigger: str(data.trigger) ?? "ptt",
        chatTurnId: null, startedTs: null, listeningTs: null, firstSeq: event.seq, captured: false, transcript: null, segments: [],
        final: null,
      };
      rounds.set(id, round);
    }
    round.chatTurnId = num(data.chat_turn_id) ?? round.chatTurnId;
    if (phase === "started" || (phase === "listening" && round.startedTs === null)) round.startedTs = event.ts_ms;
    if (phase === "listening" && round.listeningTs === null) round.listeningTs = event.ts_ms;
    if ((own(RANK, phase) ?? 0) >= RANK.captured) round.captured = true;
    if (phase === "transcribed") round.transcript = str(data.text) ?? round.transcript;
    if (phase === "playback_started" && typeof data.text === "string" && data.text !== "") round.segments.push(data.text);
    if (FINAL.has(phase) && (!round.final || event.seq > round.final.seq)) {
      round.final = {
        phase, reason: str(data.reason), ts: event.ts_ms, seq: event.seq, timings: obj(data.timings), estimatedUsd: num(data.estimated_usd),
      };
    }
  }
  return rounds;
}

/**
 * Joins the reply segments as the board plays them. OpenAI segments are increments that keep their boundary
 * whitespace (contract), so they are concatenated as they are. Local segments are whole sentences without the space
 * between them; a space goes in after sentence punctuation.
 */
export function joinSegments(segments: string[], cloud = false): string {
  if (cloud) return segments.join("");
  let text = "";
  for (const segment of segments) {
    if (text && !/\s$/.test(text) && !/^\s/.test(segment) && /[.!?。！？…]["')\]]?$/.test(text)) text += " ";
    text += segment;
  }
  return text;
}

/** A finished round's record: from the chat end event in /chat/history when it carries one, else from live events. */
export interface RoundRecord {
  trigger: string;
  timings: Obj;
  reason: string | null;
  estimatedUsd: number | null;
  /** Service time of the round's origin, when a live event gave it (history has none). */
  originTs: number | null;
  fromHistory: boolean;
}

export function roundRecord(endData: unknown, live: VoiceRound | null): RoundRecord | null {
  const end = obj(endData);
  // timings.started_ms (service: press received, wake phrase end, follow-up window open) is the origin when present;
  // older records fall back to the round's first live event.
  const liveOrigin = live ? (live.trigger === "followup" ? live.listeningTs ?? live.startedTs : live.startedTs) : null;
  const originTs = num(obj(end.timings).started_ms) ?? num(live?.final?.timings.started_ms) ?? liveOrigin;
  if ("timings" in end && Object.keys(obj(end.timings)).length) {
    return {
      trigger: str(end.trigger) ?? live?.trigger ?? "ptt", timings: obj(end.timings), reason: str(end.reason) ?? str(end.code),
      estimatedUsd: num(end.estimated_usd), originTs, fromHistory: true,
    };
  }
  if (live?.final) {
    return {
      trigger: live.trigger, timings: live.final.timings, reason: live.final.reason, estimatedUsd: live.final.estimatedUsd,
      originTs, fromHistory: false,
    };
  }
  return null;
}

// ---------------------------------------------------------------------------------------------------------------
// Timings

export interface TimingRow {
  key: string;
  label: string;
  /** What the span measures, e.g. 「识别完成 → 垫话开始」. */
  span: string;
  /** Relative to the round's origin (ms); null when missing. */
  start: number | null;
  end: number | null;
  duration: number | null;
}

export interface TimingView {
  rows: TimingRow[];
  /** What 0 is, in words, e.g. 「起止相对按下」. */
  originNote: string;
  total: number | null;
  /** From the end of capture to the board starting the answer, and its label for this trigger. */
  toAnswer: number | null;
  toAnswerLabel: string;
  estimatedUsd: number | null;
}

/** Copy by trigger: a push-to-talk round has a press and a release; a follow-up or wake round has neither. */
export const TRIGGER_COPY: Record<string, { capture: string; toAnswer: string; origin: string }> = {
  ptt: { capture: "按下 → 收音结束", toAnswer: "松开到开口", origin: "起止相对按下（服务收到按下的时刻）" },
  followup: { capture: "接话窗口开始 → 收音结束", toAnswer: "收音结束到开口", origin: "起止相对接话窗口开始" },
  wake: { capture: "唤醒 → 收音结束", toAnswer: "收音结束到开口", origin: "起止相对唤醒词说完" },
};
const NEUTRAL_COPY = { capture: "开始收音 → 收音结束", toAnswer: "收音结束到开口", origin: "起止相对开始收音" };
export const triggerCopy = (trigger: string) => own(TRIGGER_COPY, trigger) ?? NEUTRAL_COPY;

/**
 * Reads a round's `timings`. All values are Unix ms on the service clock, except recognition_elapsed_ms (a duration)
 * and synthesized_ms (one time per sentence). `originTs` is the service time of the round's start (live events only);
 * without it 0 is the end of capture. OpenAI rounds (connecting_ms, submitted_ms, first_audio_ms …) get their own rows.
 * Missing values stay null and show as 「—」.
 */
export function timingView(raw: unknown, originTs: number | null, trigger = "ptt", estimatedUsd: number | null = null): TimingView {
  const t = obj(raw);
  const capture = num(t.capture_ended_ms);
  const playback = num(t.playback_started_ms);
  const finished = num(t.finished_ms);
  const filler = num(t.filler_started_ms);
  originTs = num(t.started_ms) ?? originTs;
  const origin = originTs ?? capture;
  const rel = (value: number | null) => (value === null || origin === null ? null : value - origin);
  const row = (key: string, label: string, span: string, from: number | null, to: number | null, duration?: number | null): TimingRow => ({
    key, label, span, start: rel(from), end: rel(to),
    duration: duration !== undefined ? duration : from !== null && to !== null ? to - from : null,
  });
  const copy = triggerCopy(trigger);
  const rows: TimingRow[] = [row("capture", "收音", copy.capture, originTs, capture)];
  const chime = num(t.wake_chime_started_ms);
  if (chime !== null) rows.push(row("chime", "提示音", "提示音开始播放 → 播放返回", chime, num(t.wake_chime_finished_ms)));
  const cloud = ["connecting_ms", "submitted_ms", "first_audio_ms", "response_audio_done_ms"].some((key) => key in t);
  if (cloud) {
    const connecting = num(t.connecting_ms);
    const submitted = num(t.submitted_ms);
    const firstAudio = num(t.first_audio_ms);
    rows.push(
      row("connect", "连接", "开始连接 → 提交录音", connecting, connecting !== null ? submitted : null),
      row("submit", "提交", "收音结束 → 录音交给 OpenAI", capture, submitted),
      row("transcript", "转写", "提交 → 收到转写", submitted, num(t.transcribed_ms)),
      row("first_audio", "首包", "提交 → 收到第一段回复音频", submitted, firstAudio),
      row("filler", "垫话", "提交 → 垫话开始播放", submitted, filler),
      row("playback", "开始播放", "收到首包 → 板子开始播放", firstAudio, playback),
      row("audio_done", "回复收完", "收到首包 → 回复音频收完", firstAudio, num(t.response_audio_done_ms)),
    );
  } else {
    const recognition = num(t.recognition_elapsed_ms);
    const first = num(t.first_sentence_ms);
    const synthesized = Array.isArray(t.synthesized_ms) ? t.synthesized_ms.map(num) : [];
    const recognized = capture !== null && recognition !== null ? capture + recognition : null;
    rows.push(
      row("recognition", "识别", "收音结束 → 识别完成", capture, recognized, recognition),
      row("filler", "垫话", "识别完成 → 垫话开始播放", recognized, filler),
      row("first_sentence", "模型首句", "识别完成 → 模型给出第一句", recognized, first),
      row("synthesis", "合成", "第一句 → 第一句合成完成", first, synthesized[0] ?? null),
      ...synthesized.slice(1).map((at, index) =>
        row(`synthesis_${index + 2}`, `第 ${index + 2} 句`, "上一句合成完成 → 这一句生成并合成完成", synthesized[index] ?? null, at)),
      row("playback", "开始播放", "第一句合成完成 → 板子开始播放", synthesized[0] ?? null, playback),
    );
  }
  rows.push(row("finish", "播放到结束", "开始播放 → 本轮结束", playback, finished));
  return {
    rows,
    originNote: originTs !== null ? copy.origin : capture !== null ? "起止相对收音结束（没有本轮开始的时间）" : "—",
    total: origin !== null && finished !== null ? finished - origin : null,
    toAnswer: capture !== null && playback !== null ? playback - capture : null,
    toAnswerLabel: copy.toAnswer,
    estimatedUsd,
  };
}

// ---------------------------------------------------------------------------------------------------------------
// Wake word ("Hey Minion")

export const WAKE_PHRASE = "Hey Minion";

export interface WakeHealth {
  /** /health.voice.wake present. */
  known: boolean;
  /** Switched on (runtime setting). */
  enabled: boolean;
  /** listening, paused or unavailable (contract); null when missing. */
  state: string | null;
  /** On and listening for the wake word now. */
  standby: boolean;
  /** On but paused for a while (playback, a conversation, cooldown …). */
  paused: boolean;
  available: boolean;
  reason: string | null;
  phrase: string;
  todayCount: number | null;
}

/** 「hey minion」 → 「Hey Minion」 for display. */
const titleCase = (text: string) => text.replace(/\b\p{L}/gu, (letter) => letter.toUpperCase());

/** /health.voice.wake and the POST /voice/wake answer: { enabled, state, reason, phrase, today_count }. */
export function wakeHealth(voice: unknown): WakeHealth {
  const v = obj(voice);
  if (!("wake" in v) || v.wake === null || typeof v.wake !== "object") {
    return {
      known: false, enabled: false, state: null, standby: false, paused: false, available: false, reason: null,
      phrase: WAKE_PHRASE, todayCount: null,
    };
  }
  const w = obj(v.wake);
  const enabled = w.enabled === true;
  const state = str(w.state);
  return {
    known: true, enabled, state, standby: enabled && state === "listening", paused: enabled && state === "paused",
    available: state !== "unavailable", reason: str(w.reason), phrase: titleCase(str(w.phrase) ?? WAKE_PHRASE),
    todayCount: num(w.today_count),
  };
}

/** Pause and unavailable reasons of the wake word; dialogue reasons fall back to VOICE_CODES. */
export const WAKE_REASONS: Record<string, string> = {
  disabled: "已关闭",
  wake_unavailable: "唤醒所需的依赖或语音对话不可用",
  wake_recognizer_unavailable: "唤醒识别不可用（本机 Parakeet 识别没有就绪）",
  playback_active: "板子正在播放",
  dialogue_active: "语音对话进行中",
  voice_window_active: "提醒后的回应窗口在收音",
  chat_busy: "文字对话进行中",
  cooldown: "刚结束一轮对话，稍后恢复",
  shutdown: "服务正在关闭",
  dialogue_unavailable: "语音对话暂不可用",
  voice_input_unavailable: "收音不可用",
  wake_model_missing: "缺少唤醒词模型",
  wake_dependencies_missing: "缺少唤醒词依赖",
  wake_model_load_failed: "唤醒词模型加载失败",
  wake_phrase_unsupported: "这个唤醒词不受支持",
  microphone_capture_failed: "麦克风采集失败",
};

export const wakeReasonText = (reason: string | null) =>
  reason === null ? null : own(WAKE_REASONS, reason) ?? own(VOICE_CODES, reason) ?? reason;

export interface WakeEvent { kind: string; text: string; ts: number; seq: number; todayCount: number | null }

/**
 * The latest voice_wake event. The contract sends it on detection only ({ voice_turn_id, phrase, day,
 * phrase_ended_ms, today_count }); a phase or result field, if a later service adds one, is shown as is.
 */
export function latestWake(events: StreamEvent[]): WakeEvent | null {
  for (let index = events.length - 1; index >= 0; index -= 1) {
    const event = events[index];
    if (event.kind !== "voice_wake") continue;
    const data = obj(event.data);
    const kind = str(data.phase) ?? str(data.result) ?? "detected";
    const phrase = str(data.phrase);
    return {
      kind, ts: event.ts_ms, seq: event.seq, todayCount: num(data.today_count),
      text: kind === "detected" ? `检测到唤醒词${phrase ? `「${titleCase(phrase)}」` : ""}` : kind,
    };
  }
  return null;
}

/** Where the microphone is: the camera board's (input "board") or this computer's. */
export function micPlace(voice: unknown): "board" | "local" {
  return str(obj(voice).input) === "board" ? "board" : "local";
}

/** What goes to OpenAI, by provider and cloud_audio: the voice, only text, or nothing. */
export function cloudShare(health: Pick<DialogueHealth, "provider" | "cloudAudio"> | null): "audio" | "text" | null {
  if (!health || health.provider !== "openai") return null;
  return health.cloudAudio ? "audio" : "text";
}

export interface WakeSwitchState {
  /** A POST /voice/wake is on its way: the switch is disabled. */
  pending: boolean;
  /** The wake state the last answer reported; replaced by /health once a newer health arrives. */
  confirmed: WakeHealth | null;
  error: VoiceFailure | null;
}

/**
 * The wake switch: one request at a time, no optimistic change. The answer (adapted like /health.voice.wake) is
 * what shows; a failure leaves the shown state as it was and says why.
 */
export class WakeSwitch {
  private state: WakeSwitchState = { pending: false, confirmed: null, error: null };
  private confirmedAt = 0;
  private listeners = new Set<() => void>();
  constructor(private send: (enabled: boolean) => Promise<unknown>, private clock: () => number = Date.now) {}
  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  };
  get = () => this.state;
  private set(patch: Partial<WakeSwitchState>) {
    this.state = { ...this.state, ...patch };
    this.listeners.forEach((listener) => listener());
  }
  async toggle(enabled: boolean): Promise<void> {
    if (this.state.pending) return;
    this.set({ pending: true, error: null });
    try {
      const answer = await this.send(enabled);
      const body = obj(answer);
      // The answer is the wake object itself or { wake: … }.
      this.confirmedAt = this.clock();
      this.set({ pending: false, confirmed: wakeHealth({ wake: "wake" in body ? body.wake : body }) });
    } catch (error) {
      const failure = voiceFailure(error);
      this.set({ pending: false, error: failure.code ? { code: failure.code, text: wakeReasonText(failure.code)! } : failure });
    }
  }
  /**
   * A newer /health arrived: it is the truth again. One that arrives within 1.5 s of the answer may have been read
   * before the switch took effect, so the answer stays until a later one.
   */
  settle() {
    if (this.state.confirmed && this.clock() - this.confirmedAt >= 1_500) this.set({ confirmed: null });
  }
}

// ---------------------------------------------------------------------------------------------------------------
// Hold-to-talk gesture

export type PttVia = "mouse" | "touch" | "pen" | "keyboard";

export interface PttSnapshot {
  /** The control is held down (immediate, before any answer from the service). */
  pressed: boolean;
  pressedAt: number | null;
  via: PttVia | null;
  /** This press interrupts a round in progress. */
  interrupting: boolean;
  /** A start or stop is on its way. */
  busy: boolean;
  /** voice_turn_id of the held press once the service answered; ties the press to the stage's phases. */
  turnId: string | null;
  error: VoiceFailure | null;
  /** 「按住说话，松开结束」 after a very short press; page time it was set. */
  hintAt: number | null;
}

export type PttSend = (kind: "start" | "stop", voiceTurnId?: string) => Promise<string | null>;
/** A last-chance stop when the page is going away (fetch with keepalive); it cannot wait for the queue. */
export type PttUrgentStop = (voiceTurnId?: string) => void;

interface Press {
  pressedAt: number;
  released: boolean;
  /** start: pending until answered, then the id or failed. */
  id: string | null;
  failed: boolean;
  /** The start got no answer (network error, timeout): the service may be listening, so a stop without id follows. */
  uncertain: boolean;
  /** The stop already went out (urgent), the queued one is skipped. */
  stopped: boolean;
}

/** Every way a press ends. One release path handles them all; `pagehide` sends its stop with keepalive. */
export type ReleaseCause =
  | "pointerup" | "pointercancel" | "lostpointercapture" | "blur" | "window-blur" | "hidden" | "drawer-closed"
  | "escape" | "keyup" | "route" | "unmount" | "disabled" | "pagehide";

/**
 * Press and release → POST /voice/turn/start and /stop. All requests go through one queue, so a stop always
 * follows its start, a release before the start answered sends the stop right after it, and two starts never run
 * at the same time. A failed start sends no stop. A stop answered 「no_active_turn」 (the service already ended the
 * press, e.g. at 20 s) is harmless.
 */
export class PttController {
  private snapshot: PttSnapshot = {
    pressed: false, pressedAt: null, via: null, interrupting: false, busy: false, turnId: null, error: null, hintAt: null,
  };
  private listeners = new Set<() => void>();
  private press_: Press | null = null;
  private queue: Promise<void> = Promise.resolve();
  private pending = 0;
  /** The causes seen, newest last (tests and diagnostics). */
  readonly causes: ReleaseCause[] = [];

  constructor(private send: PttSend, private clock: () => number = Date.now, private urgentStop?: PttUrgentStop) {}

  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  };

  get = () => this.snapshot;

  private set(patch: Partial<PttSnapshot>) {
    this.snapshot = { ...this.snapshot, ...patch };
    this.listeners.forEach((listener) => listener());
  }

  private enqueue(job: () => Promise<void>) {
    this.pending += 1;
    this.set({ busy: true });
    this.queue = this.queue.then(job).catch(() => undefined).finally(() => {
      this.pending -= 1;
      if (this.pending === 0) this.set({ busy: false });
    });
    return this.queue;
  }

  /** Returns false when ignored (already held: key repeat, a second pointer). */
  press(via: PttVia, interrupting = false): boolean {
    if (this.press_ && !this.press_.released) return false;
    const press: Press = { pressedAt: this.clock(), released: false, id: null, failed: false, uncertain: false, stopped: false };
    this.press_ = press;
    this.set({ pressed: true, pressedAt: press.pressedAt, via, interrupting, turnId: null, error: null, hintAt: null });
    void this.enqueue(async () => {
      try {
        press.id = (await this.send("start")) ?? "";
        if (this.press_ === press && !press.released) this.set({ turnId: press.id || null });
      } catch (error) {
        // A refused start (an HTTP answer) is over: the service did not start listening, so no stop follows.
        if (error instanceof ApiError && error.status !== null) press.failed = true;
        else press.uncertain = true;
        if (this.press_ === press) this.set({ pressed: press.uncertain && !press.released, error: voiceFailure(error) });
      }
    });
    return true;
  }

  /** The one release path for every cause. `pagehide` stops at once with keepalive; the rest go through the queue. */
  release(cause: ReleaseCause = "pointerup"): void {
    const press = this.press_;
    if (!press || press.released) return;
    press.released = true;
    this.causes.push(cause);
    const held = this.clock() - press.pressedAt;
    this.set({ pressed: false, turnId: null, hintAt: held < SHORT_TAP_MS && !press.failed ? this.clock() : this.snapshot.hintAt });
    if (cause === "pagehide" && this.urgentStop && !press.failed) {
      // The page is going away: the queue will not run. Stop by id if known, else the current press.
      press.stopped = true;
      this.urgentStop(press.id || undefined);
      return;
    }
    void this.enqueue(async () => {
      if (press.stopped || press.failed || (press.id === null && !press.uncertain)) return;
      try {
        await this.send("stop", press.id ?? undefined);
      } catch (error) {
        const failure = voiceFailure(error);
        if (failure.code !== "no_active_turn" && this.press_ === press) this.set({ error: failure });
      }
    });
  }

  /** Waits for the queued requests (tests). */
  settled(): Promise<void> {
    return this.queue;
  }
}

/**
 * Page-level events that end a held press: the window losing focus, the page being hidden or left, and any route
 * change (hash change, back and forward). The control adds its own (pointer, keys, focus, drawer, disabled, unmount).
 */
export function bindPageReleases(
  target: Pick<EventTarget, "addEventListener" | "removeEventListener">,
  doc: Pick<EventTarget, "addEventListener" | "removeEventListener"> & { visibilityState: string },
  release: (cause: ReleaseCause) => void,
): () => void {
  const handlers: [Pick<EventTarget, "addEventListener" | "removeEventListener">, string, () => void][] = [
    [target, "blur", () => release("window-blur")],
    [target, "hashchange", () => release("route")],
    [target, "popstate", () => release("route")],
    [target, "pagehide", () => release("pagehide")],
    [doc, "visibilitychange", () => { if (doc.visibilityState === "hidden") release("hidden"); }],
  ];
  for (const [on, type, handler] of handlers) on.addEventListener(type, handler);
  return () => { for (const [on, type, handler] of handlers) on.removeEventListener(type, handler); };
}
