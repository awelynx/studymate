import type { StreamEvent } from "../api/types";
import { ApiError } from "../api/client";
import { own } from "./lookup";

/**
 * Synthesis voice (contract 「本机声线」): GET /voice/voices lists the voices, POST /voice/voice switches, /health
 * voice.selection is the current one and the voice_changed event carries the switched-to entry. Everything the panel
 * reads about voices goes through here.
 *
 * The current voice is the newest of: the /health selection (as of its latest_event_seq), voice_changed events after
 * that, and the answer of this panel's own switch until health or an event catches up.
 */

type Obj = Record<string, unknown>;
const obj = (value: unknown): Obj => (value && typeof value === "object" && !Array.isArray(value) ? value as Obj : {});
const str = (value: unknown): string | null => (typeof value === "string" && value !== "" ? value : null);

export type Place = "local" | "cloud";

export interface VoiceKey { provider: string; voice: string }

export interface VoiceOption extends VoiceKey {
  label: string;
  language: string | null;
  available: boolean;
  /**
   * Why it is unavailable (contract 「声线和试听」): model_missing, engine_unreachable, voice_deleted, synthesis_failed or
   * cloud_engine_disabled; null when available or from older services, absent on entries made up by the panel.
   */
  unavailableReason?: string | null;
}

export const sameVoice = (a: VoiceKey | null | undefined, b: VoiceKey | null | undefined) =>
  !!a && !!b && a.provider === b.provider && a.voice === b.voice;

export const voiceId = (key: VoiceKey) => `${key.provider}:${key.voice}`;

/** VoiceStudio and Kokoro synthesize on the service computer; the OpenAI voice is the cloud one. */
export const placeOf = (provider: string): Place => (provider === "openai" ? "cloud" : "local");
export const PLACE_LABELS: Record<Place, string> = { local: "本机", cloud: "云端" };

export const PROVIDER_LABELS: Record<string, string> = { voicestudio: "VoiceStudio", kokoro: "Kokoro", openai: "OpenAI" };
export const providerLabel = (provider: string) => own(PROVIDER_LABELS, provider) ?? provider;

const LANGUAGES: Record<string, string> = {
  "en-us": "美式英语", "en-gb": "英式英语", en: "英语", zh: "中文", "zh-cn": "中文", "zh-hans": "中文", ja: "日语",
};
/** A language tag in words; an unknown tag is shown as given. */
export function languageLabel(language: string | null): string | null {
  if (!language) return null;
  return own(LANGUAGES, language.toLowerCase()) ?? language;
}

export function adaptOption(raw: unknown): VoiceOption | null {
  const body = obj(raw);
  const provider = str(body.provider);
  const voice = str(body.voice);
  if (!provider || !voice) return null;
  return {
    provider, voice, label: str(body.label) ?? voice, language: str(body.language),
    // The contract always sends it; anything but true cannot be chosen.
    available: body.available === true,
    unavailableReason: body.available === true ? null : str(body.unavailable_reason),
  };
}

export function adaptVoices(raw: unknown): VoiceOption[] {
  const list = obj(raw).voices;
  return Array.isArray(list) ? list.map(adaptOption).filter((item): item is VoiceOption => item !== null) : [];
}

/** /health voice.selection; null when the service does not report one (older services, or no voice object). */
export function healthSelection(voice: unknown): VoiceKey | null {
  const body = obj(obj(voice).selection);
  const provider = str(body.provider);
  const name = str(body.voice);
  return provider && name ? { provider, voice: name } : null;
}

/** The voice_changed events in the log, oldest first, as list entries. */
export function voiceChanges(events: StreamEvent[]): { seq: number; option: VoiceOption }[] {
  const out: { seq: number; option: VoiceOption }[] = [];
  for (const event of events) {
    if (event.kind !== "voice_changed") continue;
    const option = adaptOption(event.data);
    if (option) out.push({ seq: event.seq, option });
  }
  return out;
}

export interface CurrentVoice {
  key: VoiceKey;
  /** The list entry when one is known (from the list, an event or a switch answer). */
  option: VoiceOption | null;
  /** seq it is known as of; the switch answer has none of its own. */
  seq: number | null;
}

/**
 * The current voice. Health counts as of its latest_event_seq; a voice_changed event with a larger seq is newer. A
 * switch this panel made stands until health confirms it or a later voice_changed event establishes the selection.
 */
export function currentVoice(
  health: { selection: VoiceKey | null; latestSeq: number | null; epoch?: string | null } | null,
  events: StreamEvent[],
  options: VoiceOption[],
  answer: SwitchAnswer | null = null,
): CurrentVoice | null {
  let current: CurrentVoice | null = null;
  if (health?.selection) current = { key: health.selection, option: null, seq: health.latestSeq };
  let changeSeq: number | null = null;
  for (const { seq, option } of voiceChanges(events)) {
    if (changeSeq === null || seq > changeSeq) changeSeq = seq;
    if (current === null || current.seq === null || seq > current.seq) current = { key: option, option, seq };
  }
  // An answer with its own seq (contract: the voice_changed seq, or the cursor for a repeated choice) is ordered like
  // the interaction mode's: it is the state as of that seq. A /health read at the same cursor is the same state read
  // earlier, so the answer wins the tie; an event at the same seq is the same change. Another epoch's answer is ignored.
  if (answer && answer.seq != null) {
    const sameEpoch = !answer.epoch || !health?.epoch || answer.epoch === health.epoch;
    if (!sameEpoch) return withOption(current, options);
    const eventAtOrAfter = changeSeq !== null && changeSeq >= answer.seq;
    if (!eventAtOrAfter && (current === null || current.seq === null || answer.seq >= current.seq)) {
      current = { key: answer.option, option: answer.option, seq: answer.seq };
    }
    return withOption(current, options);
  }
  if (answer) {
    const laterChange = changeSeq !== null && (answer.afterSeq === null || changeSeq > answer.afterSeq);
    const confirmed = sameVoice(current?.key, answer.option)
      && (answer.afterSeq === null || (current?.seq != null && current.seq > answer.afterSeq));
    // A higher global cursor alone could describe a health poll taken before the switch committed.
    if (!laterChange && !confirmed) current = { key: answer.option, option: answer.option, seq: null };
  }
  return withOption(current, options);
}

function withOption(current: CurrentVoice | null, options: VoiceOption[]): CurrentVoice | null {
  if (current && current.option === null) current.option = options.find((item) => sameVoice(item, current!.key)) ?? null;
  return current;
}

/**
 * The answer of this panel's last successful switch. `seq` and `epoch` come from the answer itself (contract); without
 * them (older services) `afterSeq` is the page's cursor when the answer arrived and the answer is held until health or
 * an event confirms it.
 */
export interface SwitchAnswer {
  option: VoiceOption;
  afterSeq: number | null;
  seq?: number | null;
  epoch?: string | null;
}

/** The cursor of a POST /voice/voice or /voice/effect answer; nulls for older services. */
export function answerCursor(raw: unknown): { seq: number | null; epoch: string | null } {
  const body = obj(raw);
  const seq = typeof body.seq === "number" && Number.isInteger(body.seq) && body.seq >= 0 ? body.seq : null;
  return { seq, epoch: str(body.epoch) };
}

/**
 * The list as shown: the service's list, plus the current voice when it is not on it (a cloud voice, or a voice that
 * arrived by event before the list was read again).
 */
export function shownOptions(options: VoiceOption[], current: CurrentVoice | null): VoiceOption[] {
  if (!current || options.some((item) => sameVoice(item, current.key))) return options;
  const extra: VoiceOption = current.option ?? {
    ...current.key, label: current.key.voice, language: null, available: false,
  };
  return [...options, extra];
}

/** Keep a failed choice visible when the refreshed catalog no longer contains it. */
export function withFailedOption(options: VoiceOption[], failed: VoiceOption | null): VoiceOption[] {
  if (!failed || options.some((option) => sameVoice(option, failed))) return options;
  return [...options, { ...failed, available: false }];
}

/** HTTP 409 codes of POST /voice/voice, in plain words with what to do. */
export const SWITCH_CODES: Record<string, string> = {
  voice_provider_unavailable: "这个合成引擎在运行服务的电脑上没装好或读不到，先装好或启动它。",
  unknown_voice: "服务找不到这条声线，可能已被删除或改名。刷新列表再选。",
  voice_unavailable: "找到了这条声线，但现在合成不了。检查合成引擎后再试。",
  cloud_engine_disabled: "云端声线现在选不了：连续对话用的是本机引擎，或服务没有 OpenAI 密钥。",
};

/** `unavailable_reason` of a list entry, one plain sentence each (contract 「声线和试听」). */
export const UNAVAILABLE_REASONS: Record<string, string> = {
  model_missing: "本机没装这条声线要用的模型或依赖，装好后才能选。",
  engine_unreachable: "运行服务的电脑上启动不了或读不到这个语音引擎，先把它开起来。",
  voice_deleted: "语音引擎里已经找不到这条声线，可能被删除或改名了。",
  synthesis_failed: "上次用它合成失败了。可以再选一次或试听，成功后就恢复。",
  cloud_engine_disabled: "连续对话用 OpenAI Realtime 并且服务有密钥时才能选；现在用的是本机引擎，或缺少密钥。",
};

/** Why a list entry cannot be chosen, said on the entry itself. A refused switch's reason wins over the list's. */
export function unavailableText(option: VoiceOption, refused: string | null = null): string | null {
  if (refused) return own(SWITCH_CODES, refused) ?? `服务拒绝了切换（${refused}）。`;
  if (option.available) return null;
  const reason = option.unavailableReason ?? null;
  if (reason) return own(UNAVAILABLE_REASONS, reason) ?? `服务说这条声线现在不能用（${reason}）。`;
  // Older services had a single case: the configured local voice was not found.
  return placeOf(option.provider) === "cloud" ? "这条云端声线现在不能用。" : "本机查不到这条声线，选不了。";
}

/** The popover's subtitle, by the current voice's engine. */
export function voiceSubtitle(current: VoiceKey | null): string {
  if (!current) return "提醒播报和连续对话用的声音";
  if (placeOf(current.provider) === "cloud") {
    return `云端 ${providerLabel(current.provider)}：用于之后的云端连续对话；提醒播报和本机回复仍用最近一次选的本机声线`;
  }
  return `本机 ${providerLabel(current.provider)}：提醒播报和本机连续对话都用它`;
}

/**
 * Whether the entry can be chosen (and previewed). An unavailable entry cannot, except one whose last synthesis
 * failed: the contract lets a new choice or preview retry it.
 */
export const selectable = (option: VoiceOption) => option.available || option.unavailableReason === "synthesis_failed";

/** A selected voice can be selected again to retry a failed synthesis. */
export const canSelectVoice = (option: VoiceOption, current: VoiceKey | null | undefined) =>
  selectable(option) && (!sameVoice(option, current) || option.unavailableReason === "synthesis_failed");

/** The list in two groups: 本机 (VoiceStudio, Kokoro, by engine) then 云端 (OpenAI). Empty groups are left out. */
export function placeGroups(options: VoiceOption[]): { place: Place; providers: [string, VoiceOption[]][] }[] {
  const out: { place: Place; providers: [string, VoiceOption[]][] }[] = [];
  for (const place of ["local", "cloud"] as Place[]) {
    const byProvider = new Map<string, VoiceOption[]>();
    for (const option of options) {
      if (placeOf(option.provider) === place) byProvider.set(option.provider, [...(byProvider.get(option.provider) ?? []), option]);
    }
    if (byProvider.size) out.push({ place, providers: [...byProvider.entries()] });
  }
  return out;
}

/** The note on the 云端 group: when a cloud voice is used, and why the group may be greyed. */
export function cloudGroupNote(options: VoiceOption[]): string {
  const cloud = options.filter((option) => placeOf(option.provider) === "cloud");
  if (cloud.length && cloud.every((option) => option.unavailableReason === "cloud_engine_disabled")) {
    return "云端引擎没开：连续对话改用 OpenAI Realtime 并配好密钥后才能选。";
  }
  return "只用于云端连续对话，从下一段云端对话起生效；提醒播报仍用本机声线。";
}

export interface SwitchFailure {
  code: string | null;
  text: string;
  /** The service may have switched without the browser receiving confirmation. */
  uncertain: boolean;
}

const UNCONFIRMED_SWITCH = "服务没有及时回答，不确定是否已经切换，以上方的当前声线为准。";

/** Reads a failed switch. The contract shape is 409 with {detail: {code}}. */
export function switchFailure(error: unknown): SwitchFailure {
  if (!(error instanceof ApiError) || error.status === null) {
    return { code: null, text: UNCONFIRMED_SWITCH, uncertain: true };
  }
  let code: string | null = null;
  try {
    code = str(obj(obj(JSON.parse(error.detail))).code);
  } catch {
    // Not JSON: not the contract shape.
  }
  if (error.status === 409 && code !== null) {
    return { code, text: own(SWITCH_CODES, code) ?? `服务拒绝了切换（${code}）。`, uncertain: false };
  }
  return { code, text: `服务返回 ${error.status}：${error.detail}`, uncertain: error.status >= 500 };
}

/**
 * What a switch does to a running conversation (contract: the switch applies to later local synthesis; a sentence
 * already being synthesized or played finishes; OpenAI Realtime replies keep the configured cloud voice).
 */
export function conversationNote(conversation: { active: boolean; engine: string | null }): string | null {
  if (!conversation.active) return null;
  if (conversation.engine === "openai_realtime") return "这段云端对话保持开始时的云端声线，换了从下一段云端对话起生效；换本机声线影响提醒播报和之后的本机对话。";
  return conversation.engine === "local" ? "对话中也能换：已经开始合成或播放的句子会说完，下一句起换新声线。" : null;
}

// ---------------------------------------------------------------------------------------------------------------
// Preview (POST /voice/preview): the board's speaker says a fixed short line. Nothing plays in the browser.

export const PREVIEW_LINE = "Ready when you are.";

/** HTTP 409 codes of POST /voice/preview, in plain words; the switch codes cover the voice itself. */
export const PREVIEW_CODES: Record<string, string> = {
  board_offline: "主板离线，没有出声。主板上线后再试。",
  board_unconfigured: "服务没有配置主板地址或动作口令，没有出声。",
  not_initialized: "主板扬声器没有初始化成功，没有出声。",
  conversation_active: "连续对话正在进行，结束后再试听。",
  voice_busy: "语音正在用（提醒播报、按住说话或另一次试听），稍后再试。",
  cloud_cap_reached: "今天的云端费用到了上限，云端声线明天才能试听。",
  synthesis_failed: "这条声线合成失败，主板没有出声。可以再试一次。",
  playback_failed: "合成好了，但主板没有播完。",
  busy: "主板正在执行上一个动作，稍后再试。",
  timeout: "主板没有在时限内播完。",
};

export type PreviewFailure = SwitchFailure;

/** Reads a failed preview. Without an answer the board may or may not have spoken. */
export function previewFailure(error: unknown): PreviewFailure {
  if (!(error instanceof ApiError) || error.status === null) {
    return { code: null, text: "服务没有及时回答，不确定主板有没有出声。", uncertain: true };
  }
  let code: string | null = null;
  try {
    code = str(obj(obj(JSON.parse(error.detail))).code);
  } catch {
    // Not JSON: not the contract shape.
  }
  if (error.status === 409 && code !== null) {
    return { code, text: own(PREVIEW_CODES, code) ?? own(SWITCH_CODES, code) ?? `服务拒绝了试听（${code}）。`, uncertain: false };
  }
  return { code, text: `服务返回 ${error.status}：${error.detail}`, uncertain: error.status >= 500 };
}

/** The `action_id` of a preview answer; the played line is also in the action history under it. */
export const previewActionId = (raw: unknown): string | null => str(obj(raw).action_id);

// ---------------------------------------------------------------------------------------------------------------
// Voice effect (GET/POST /voice/effect, SSE voice_effect_changed)

export type EffectPreset = "off" | "light" | "medium" | "strong";
export const EFFECT_PRESETS: EffectPreset[] = ["off", "light", "medium", "strong"];
export const EFFECT_LABELS: Record<EffectPreset, string> = { off: "原声", light: "轻", medium: "中", strong: "强" };

export const readPreset = (value: unknown): EffectPreset | null =>
  (typeof value === "string" && (EFFECT_PRESETS as string[]).includes(value) ? value as EffectPreset : null);

/** An effect reading: a GET or POST answer (with its own seq) or an event. */
export interface EffectReading { preset: EffectPreset; seq: number | null; epoch: string | null }

export function adaptEffect(raw: unknown): EffectReading | null {
  const preset = readPreset(obj(raw).preset);
  return preset ? { preset, ...answerCursor(raw) } : null;
}

/** Keep the newest reading in each epoch. On a tie, a POST receipt takes precedence over a GET. */
export function mergeEffectReading(
  current: EffectReading | null, incoming: EffectReading | null, source: "read" | "write",
): EffectReading | null {
  if (incoming === null) return current;
  if (current?.seq == null || incoming.seq === null || current.epoch !== incoming.epoch) return incoming;
  return incoming.seq > current.seq || (source === "write" && incoming.seq === current.seq) ? incoming : current;
}

/**
 * The current preset: the newest of the last answer (GET or POST, as of its seq) and voice_effect_changed events. An
 * event at the answer's seq is the same change; an answer from another epoch is ignored.
 */
export function currentEffect(answer: EffectReading | null, events: StreamEvent[], epoch: string | null = null): EffectReading | null {
  let current = answer && (!answer.epoch || !epoch || answer.epoch === epoch) ? answer : null;
  for (const event of events) {
    if (event.kind !== "voice_effect_changed") continue;
    const preset = readPreset(event.data.preset);
    if (!preset) continue;
    if (current === null || current.seq === null || event.seq > current.seq) current = { preset, seq: event.seq, epoch: current?.epoch ?? epoch };
  }
  return current;
}

/** HTTP 409 codes of POST /voice/effect. */
export const EFFECT_CODES: Record<string, string> = {
  voice_effect_unavailable: "服务缺少变声要用的依赖，开不了变声；原声照常可用。",
};

export function effectFailure(error: unknown): string {
  if (!(error instanceof ApiError) || error.status === null) return "服务没有及时回答，不确定是否已经换档，以上方高亮的档位为准。";
  let code: string | null = null;
  try {
    code = str(obj(obj(JSON.parse(error.detail))).code);
  } catch {
    // Not JSON.
  }
  if (error.status === 409 && code !== null) return own(EFFECT_CODES, code) ?? `服务拒绝了换档（${code}）。`;
  return `服务返回 ${error.status}：${error.detail}`;
}

/** When a change of preset is heard (contract 「语音变声」). */
export function effectNote(conversationActive: boolean): string {
  return conversationActive
    ? "对话进行中换档，从下一句起生效：已经合成或在播放的句子按原来的档位说完。提示音不变声。"
    : "提醒播报和对话的人声都会变声，换档后从下一句起生效。提示音不变声。";
}
