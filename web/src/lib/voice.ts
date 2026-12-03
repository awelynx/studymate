import { own } from "./lookup";
/**
 * Spoken reminders and spoken feedback: the voice_window stream event, feedback_source on decisions and the
 * `voice` object of GET /health. Shapes follow docs/dashboard-service-contract.md, 「语音播报与回应」; everything that
 * depends on them is in this file.
 *
 * Transcripts arrive only in live result events. They are kept in page memory (the store's state) and never written
 * to localStorage, sessionStorage or any other storage: a reload forgets them, by design.
 */

type Obj = Record<string, unknown>;
const obj = (value: unknown): Obj => (value && typeof value === "object" && !Array.isArray(value) ? value as Obj : {});
const num = (value: unknown): number | null => (typeof value === "number" && Number.isFinite(value) ? value : null);
const str = (value: unknown): string | null => (typeof value === "string" && value !== "" ? value : null);

// ---------------------------------------------------------------------------------------------------------------
// voice_window

/** The service's longest listening window, and how long past it a window without an end is still waited for. */
export const VOICE_WINDOW_MS = 6_000;
export const VOICE_END_MARGIN_MS = 4_000;
/** After an end with speech, how long a result (recognition) is waited for before 「没听清」. */
export const VOICE_RESULT_WAIT_MS = 4_000;

export interface VoiceWindow {
  decisionId: string;
  startedMs: number;
  endedMs: number | null;
  speechDetected: boolean | null;
  /** Why the window ended (answered, unknown, silence, panel, error); null before the end or on older records. */
  endReason: string | null;
  /** The error text that comes with reason error. */
  endError: string | null;
  /** Words recognized and speech duration (ms) of the reply; null when not sent to recognition or not given. */
  wordCount: number | null;
  speechMs: number | null;
  /** accept, wait or unknown; null until a result event. */
  intent: string | null;
  keywords: string[];
  /** Only in live result events; null after a resumed replay or when nobody spoke. */
  transcript: string | null;
  /** Highest seq applied, and the furthest phase seen (0 started, 1 ended, 2 result). */
  seq: number;
  stage: 0 | 1 | 2;
  /** When the page received the last event for this window (for the short 「not in the list」 line). */
  receivedAt: number;
}

export type VoiceWindows = Record<string, VoiceWindow>;

const STAGES: Record<string, 0 | 1 | 2> = { started: 0, ended: 1, result: 2 };

/**
 * Applies one voice_window event. Per decision one window is kept: a later started_ms opens a new window; for the
 * same window a later phase only adds to it (an ended or result never goes back to listening), duplicates and
 * older copies change nothing. Out of order (result before started) is fine: the result alone describes the end.
 */
export function applyVoiceEvent(windows: VoiceWindows, seq: number, data: unknown, receivedAt: number): VoiceWindows {
  const body = obj(data);
  const decisionId = str(body.decision_id);
  const stage = own(STAGES, str(body.phase) ?? "");
  const startedMs = num(body.started_ms);
  if (!decisionId || stage === undefined || startedMs === null) return windows;
  const current = windows[decisionId];
  if (current && startedMs < current.startedMs) return windows;
  const same = current && current.startedMs === startedMs;
  if (same && (stage < current.stage || (stage === current.stage && seq <= current.seq))) return windows;
  const base: VoiceWindow = same ? current : {
    decisionId, startedMs, endedMs: null, speechDetected: null, endReason: null, endError: null, wordCount: null, speechMs: null, intent: null, keywords: [], transcript: null, seq, stage: 0, receivedAt,
  };
  const next: VoiceWindow = { ...base, seq: Math.max(base.seq, seq), stage: Math.max(base.stage, stage) as 0 | 1 | 2, receivedAt };
  if (stage >= 1) {
    next.endedMs = num(body.ended_ms) ?? next.endedMs;
    if (typeof body.speech_detected === "boolean") next.speechDetected = body.speech_detected;
    if (stage === 1) {
      next.endReason = str(body.reason) ?? next.endReason;
      next.endError = str(body.error) ?? next.endError;
    }
    next.wordCount = num(body.word_count) ?? next.wordCount;
    next.speechMs = num(body.speech_ms) ?? next.speechMs;
  }
  if (stage === 2) {
    next.intent = str(body.intent) ?? "unknown";
    next.keywords = Array.isArray(body.keywords) ? body.keywords.filter((k): k is string => typeof k === "string") : [];
    next.transcript = str(body.transcript) ?? next.transcript;
  }
  return { ...windows, [decisionId]: next };
}

export type VoiceState =
  | "listening" | "recognizing" | "accept" | "wait" | "unclear" | "silent" | "ambient" | "panel" | "no_result" | "error" | "other";

export interface VoiceView {
  state: VoiceState;
  text: string;
  tone: "ok" | "warn" | "muted";
  /** Milliseconds left while listening. */
  remainingMs: number | null;
  transcript: string | null;
  /** 「2 个词，0.8 秒」 for a reply that was recognized; null when the fields are missing. */
  speech: string | null;
}

/** 「2 个词，0.8 秒」; either part alone when only one is given; null when neither is. */
export function speechText(wordCount: number | null | undefined, speechMs: number | null | undefined): string | null {
  const parts: string[] = [];
  if (typeof wordCount === "number" && Number.isFinite(wordCount)) parts.push(`${wordCount} 个词`);
  if (typeof speechMs === "number" && Number.isFinite(speechMs)) parts.push(`${(speechMs / 1000).toFixed(1)} 秒`);
  return parts.length ? parts.join("，") : null;
}

const VIEW: Record<VoiceState, { text: string; tone: VoiceView["tone"] }> = {
  listening: { text: "正在听…", tone: "muted" },
  recognizing: { text: "已听到，正在识别…", tone: "muted" },
  accept: { text: "语音回应：接受（现在可以）", tone: "ok" },
  wait: { text: "语音回应：等一下（再等等）", tone: "ok" },
  unclear: { text: "语音回应：没听清", tone: "warn" },
  silent: { text: "没人说话", tone: "muted" },
  ambient: { text: "旁边有人声，这次没有收听", tone: "muted" },
  panel: { text: "已用面板回应，停止收听", tone: "muted" },
  no_result: { text: "收音没有收到结果", tone: "warn" },
  error: { text: "收听出错", tone: "warn" },
  other: { text: "收音结束", tone: "muted" },
};

/**
 * What a suggestion card says about its window. `panelAnswered`: the decision's feedback came from the panel
 * (then the service closed the window early and no spoken feedback follows).
 */
export function voiceView(window: VoiceWindow, now: number, panelAnswered: boolean): VoiceView {
  const view = (state: VoiceState, remainingMs: number | null = null, extra?: string): VoiceView => ({
    state, ...VIEW[state], text: extra ? `${VIEW[state].text}：${extra}` : VIEW[state].text, remainingMs,
    transcript: state === "accept" || state === "wait" || state === "unclear" ? window.transcript : null,
    speech: state === "accept" || state === "wait" || state === "unclear" || state === "recognizing" ? speechText(window.wordCount, window.speechMs) : null,
  });
  if (window.stage === 2) {
    if (window.intent === "accept") return view("accept");
    if (window.intent === "wait") return view("wait");
    return view("unclear");
  }
  if (window.stage === 1) {
    // The end event says why (contract: answered, unknown, silence, panel, error). Older records have no reason.
    switch (window.endReason) {
      case "panel": return view("panel");
      case "silence": return view("silent");
      case "ambient": return view("ambient");
      case "error": return view("error", null, window.endError ?? undefined);
      case "unknown": return view("unclear");
      case "answered": {
        // The result follows the end; without it after a while the end is all there is.
        const ended = Math.max(window.endedMs ?? window.startedMs, window.receivedAt);
        return now - ended <= VOICE_RESULT_WAIT_MS ? view("recognizing") : view("no_result");
      }
      case null: break;
      default: return view("other", null, window.endReason);
    }
    if (panelAnswered) return view("panel");
    if (window.speechDetected === false) return view("silent");
    const ended = window.endedMs ?? window.startedMs;
    return now - Math.max(ended, window.receivedAt) <= VOICE_RESULT_WAIT_MS ? view("recognizing") : view("unclear");
  }
  if (panelAnswered) return view("panel");
  const elapsed = now - window.startedMs;
  if (elapsed > VOICE_WINDOW_MS + VOICE_END_MARGIN_MS && now - window.receivedAt > VOICE_END_MARGIN_MS) return view("no_result");
  // Never more than the window (clocks of the service and the page differ by a little).
  return view("listening", Math.min(VOICE_WINDOW_MS, Math.max(0, VOICE_WINDOW_MS - elapsed)));
}

/** Whether a window still changes with time (the card re-renders every 250 ms only then). */
export function voiceTicking(window: VoiceWindow): boolean {
  return window.stage < 2;
}

// ---------------------------------------------------------------------------------------------------------------
// feedback_source

/** 「· 语音」 or 「· 面板」 after an answered suggestion; nothing for older records without the field. */
export const FEEDBACK_SOURCE_LABELS: Record<string, string> = { voice: "语音", panel: "面板" };

export function feedbackSourceLabel(source: unknown): string | null {
  return typeof source === "string" ? own(FEEDBACK_SOURCE_LABELS, source) ?? source : null;
}

// ---------------------------------------------------------------------------------------------------------------
// /health.voice

export interface VoiceHealthRow { key: string; label: string; ready: boolean | null; text: string; reason: string | null }
export interface VoiceHealthView {
  /** Neither playback nor input is on: the section folds into 「语音未开启」. */
  off: boolean;
  /** Overall line on top of the section: a fault (bad), baseline or loading (neutral); null when nothing to say. */
  status: { text: string; tone: "bad" | "muted" } | null;
  rows: VoiceHealthRow[];
  /** On, with some part not ready: worth a line in the status bar's source list. */
  degraded: boolean;
}

export const INPUT_REASONS: Record<string, string> = {
  disabled: "语音输入未开启",
  baseline: "基线模式不收音",
  loading: "识别模型加载中",
  unsupported_platform: "这个系统不支持本机收音",
  missing_voice_dependencies: "缺少收音和识别依赖",
  parakeet_cache_missing: "本机没有识别模型缓存",
  parakeet_load_failed: "识别模型加载失败",
  microphone_permission_denied: "麦克风权限被拒绝",
  microphone_capture_failed: "麦克风采集失败",
  recognition_failed: "识别出错",
  board_mic_busy: "摄像头板麦克风正被占用",
  board_mic_offline: "连不上摄像头板麦克风",
  board_mic_unauthorized: "摄像头板麦克风认证失败（动作令牌）",
};

/** Not faults: input off, baseline mode (neutral) and the model still loading (in progress), and null (works). */
const NEUTRAL_REASONS = new Set(["disabled", "baseline", "loading"]);
/** Which row a fault belongs to; unknown codes are faults that only appear in the overall line. */
const REASON_ROW: Record<string, "model" | "mic"> = {
  unsupported_platform: "model", missing_voice_dependencies: "model", parakeet_cache_missing: "model",
  parakeet_load_failed: "model", recognition_failed: "model",
  microphone_permission_denied: "mic", microphone_capture_failed: "mic",
  board_mic_busy: "mic", board_mic_offline: "mic", board_mic_unauthorized: "mic",
};

const PERMISSIONS: Record<string, string> = {
  authorized: "已授权", not_determined: "尚未请求授权", denied: "已拒绝", restricted: "受限", unavailable: "不可用",
};

const reasonText = (reason: string | null) => (reason ? own(INPUT_REASONS, reason) ?? reason : null);

/**
 * The one rule for 「is voice broken」, shared by the local card and the status bar: an input_reason that is not
 * null, disabled, baseline or loading (unknown codes included), or playback on with an incomplete clip cache (the
 * contract skips those clips with voice_cache_missing). Sub-rows never raise a fault on their own.
 */
export function voiceFault(raw: unknown): { input: string | null; playback: boolean } {
  const v = obj(raw);
  const reason = (str(v.input) ?? "none") !== "none" ? str(v.input_reason) : null;
  return {
    input: reason !== null && !NEUTRAL_REASONS.has(reason) ? reason : null,
    playback: v.playback_enabled === true && v.cache_ready !== true,
  };
}

/** The four rows of the local card's 「语音」 section, from GET /health `voice`; null without the field. */
export function voiceHealthView(raw: unknown): VoiceHealthView | null {
  if (!raw || typeof raw !== "object") return null;
  const v = obj(raw);
  const playback = v.playback_enabled === true;
  const input = str(v.input) ?? "none";
  const inputOn = input !== "none";
  const reason = str(v.input_reason);
  const ready = num(v.clips_ready);
  const required = num(v.clips_required);
  const cacheReady = v.cache_ready === true;
  const permission = str(v.microphone_permission) ?? "unavailable";
  const fault = voiceFault(raw);
  const faultRow = fault.input ? own(REASON_ROW, fault.input) ?? null : null;
  const modelReady = v.recognition_model_ready === true;
  // Each row says its own state; only the fault rule makes a row red.
  const modelRow: VoiceHealthRow = !inputOn
    ? { key: "model", label: "识别模型", ready: null, text: "未开启", reason: null }
    : faultRow === "model" ? { key: "model", label: "识别模型", ready: false, text: "不可用", reason: reasonText(fault.input) }
    : reason === "loading" ? { key: "model", label: "识别模型", ready: null, text: "加载中", reason: null }
    : modelReady ? { key: "model", label: "识别模型", ready: true, text: "就绪", reason: null }
    : { key: "model", label: "识别模型", ready: null, text: "未就绪", reason: null };
  // The camera board's microphone has no macOS permission; its row says whether the connection is open.
  const boardMic = v.board_mic_connected;
  const micRow: VoiceHealthRow = !inputOn
    ? { key: "mic", label: "麦克风", ready: null, text: "未使用", reason: null }
    : input === "board" ? (faultRow === "mic"
      ? { key: "mic", label: "摄像头板麦克风", ready: false, text: "不可用", reason: reasonText(fault.input) }
      : { key: "mic", label: "摄像头板麦克风", ready: boardMic === true ? true : null,
        text: boardMic === true ? "已连接" : boardMic === false ? "未连接" : "未就绪", reason: null })
    : faultRow === "mic" ? { key: "mic", label: "麦克风", ready: false, text: "不可用", reason: reasonText(fault.input) }
    : permission === "authorized" ? { key: "mic", label: "麦克风", ready: true, text: "已授权", reason: null }
    : { key: "mic", label: "麦克风", ready: null, text: own(PERMISSIONS, permission) ?? permission, reason: null };
  const rows: VoiceHealthRow[] = [
    {
      key: "cache", label: "播报缓存",
      ready: playback ? cacheReady : null,
      text: !playback ? "播报未开启" : `${cacheReady ? "齐全" : "不全"}${ready !== null && required !== null ? `（${ready}/${required} 条）` : ""}`,
      reason: fault.playback ? "缺的提示语播报时会跳过；运行 sm voice build 补齐" : null,
    },
    { key: "input", label: "收音来源", ready: inputOn ? true : null, text: input === "mac" ? "本机麦克风（mac）" : input === "board" ? "摄像头板麦克风（board）" : inputOn ? input : "未开启（none）", reason: null },
    modelRow,
    micRow,
  ];
  const off = !playback && !inputOn;
  const status = fault.input ? { text: `收音不可用：${reasonText(fault.input)}`, tone: "bad" as const }
    : inputOn && reason !== null && reason !== "disabled" ? { text: reasonText(reason)!, tone: "muted" as const }
    : null;
  return { off, status, rows, degraded: !off && (fault.input !== null || fault.playback) };
}
