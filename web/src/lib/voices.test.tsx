import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import type { StreamEvent } from "../api/types";
import { ApiError } from "../api/client";
import {
  SWITCH_CODES, adaptVoices, conversationNote, currentVoice, healthSelection, languageLabel, placeOf, selectable, shownOptions,
  switchFailure, unavailableText, withFailedOption, type VoiceOption,
} from "./voices";
import { RULE_LABELS, decisionReason, ruleText } from "./labels";
import { conversationEngine, conversationStatus, endReasonText, endShort, limitsText, spanText, START_CODES } from "./conversation";

const store = vi.hoisted(() => ({ health: null as unknown, events: [] as unknown[] }));
vi.mock("../store", async (original) => {
  const { emptyStage } = await import("./voiceDialogue");
  return {
  ...(await original<typeof import("../store")>()),
  useNow: () => 2_000,
  useStore: () => ({
    health: { value: store.health, error: null, loading: false }, log: { events: store.events }, connection: { status: "open" },
    voiceStage: emptyStage(), mergeChat: () => undefined, notify: () => undefined, refreshHealth: async () => null, resolve: () => undefined,
  }),
  };
});
const { ChatDrawer } = await import("../sections/ChatDrawer");
const { VoicePicker, voiceList, receiptValue, refusedValue } = await import("../sections/VoicePicker");

const opt = (provider: string, voice: string, available = true, language: string | null = null): VoiceOption =>
  ({ provider, voice, label: voice, language, available });
const changed = (seq: number, option: VoiceOption): StreamEvent =>
  ({ seq, ts_ms: seq, kind: "voice_changed", turn_id: null, data: { ...option } });
const LIST = { voices: [
  { provider: "voicestudio", voice: "雷塞", label: "雷塞", language: "zh", available: true },
  { provider: "kokoro", voice: "af_heart", label: "af_heart", language: "en-us", available: true },
  { provider: "voicestudio", voice: "旧声线", label: "旧声线", language: null, available: false },
  { provider: "kokoro" }, "junk",
] };

describe("voice list and the current voice", () => {
  it("reads the contract list and drops malformed entries", () => {
    const options = adaptVoices(LIST);
    expect(options.map((item) => item.voice)).toEqual(["雷塞", "af_heart", "旧声线"]);
    expect(options[2].available).toBe(false);
    expect(adaptVoices(null)).toEqual([]);
    expect(languageLabel("en-US")).toBe("美式英语");
    expect(languageLabel("xx")).toBe("xx");
    expect(placeOf("kokoro")).toBe("local");
    expect(placeOf("openai")).toBe("cloud");
  });

  it("takes /health's selection, then any newer voice_changed event, then this panel's own answer", () => {
    const options = adaptVoices(LIST);
    const health = { selection: healthSelection({ selection: { provider: "voicestudio", voice: "雷塞" } }), latestSeq: 10 };
    expect(currentVoice(health, [], options)?.option?.label).toBe("雷塞");
    // An event the health answer already covers does not count; a newer one does.
    expect(currentVoice(health, [changed(9, opt("kokoro", "af_heart"))], options)?.key.voice).toBe("雷塞");
    expect(currentVoice(health, [changed(11, opt("kokoro", "af_heart"))], options)?.key.voice).toBe("af_heart");
    // The panel's switch answer stands until something newer than it arrives.
    const answer = { option: opt("kokoro", "bf_emma"), afterSeq: 11 };
    expect(currentVoice(health, [changed(11, opt("kokoro", "af_heart"))], options, answer)?.key.voice).toBe("bf_emma");
    expect(currentVoice(health, [changed(12, opt("kokoro", "af_heart"))], options, answer)?.key.voice).toBe("af_heart");
    expect(currentVoice({ selection: null, latestSeq: null }, [], options)).toBeNull();
    expect(healthSelection(null)).toBeNull();
  });

  it("lists the current voice even when the list does not have it (an event before the list, or an older service)", () => {
    const options = adaptVoices(LIST);
    const cloud = currentVoice({ selection: { provider: "openai", voice: "marin" }, latestSeq: 1 }, [], options)!;
    const shown = shownOptions(options, cloud);
    expect(shown.at(-1)).toMatchObject({ provider: "openai", voice: "marin" });
    expect(selectable(shown.at(-1)!)).toBe(false);
    expect(unavailableText(shown.at(-1)!)).toBe("这条云端声线现在不能用。");
    expect(shownOptions(options, currentVoice({ selection: { provider: "voicestudio", voice: "雷塞" }, latestSeq: 1 }, [], options))).toBe(options);
  });

  it("keeps a rejected choice visible when it is missing from the refreshed catalog", () => {
    const options = adaptVoices(LIST);
    const deleted = opt("voicestudio", "deleted", true, "zh");
    expect(withFailedOption(options, deleted).at(-1)).toEqual({ ...deleted, available: false });
    expect(withFailedOption(options, options[0])).toBe(options);
  });

  it("holds the accepted switch when only unrelated events advanced the health cursor", () => {
    const previous = opt("voicestudio", "old");
    const option = opt("kokoro", "af_heart");
    const answer = { option, afterSeq: 10 };
    const health = { selection: previous, latestSeq: 11 };
    expect(currentVoice(health, [], [], answer)).toEqual({ key: option, option, seq: null });
    expect(currentVoice(health, [changed(12, previous)], [], answer)?.key).toMatchObject(previous);
  });
});

describe("why a voice cannot be chosen, and refused switches", () => {
  it("says the list's reason on the entry, and a refusal's reason wins", () => {
    expect(unavailableText(opt("voicestudio", "a"))).toBeNull();
    expect(unavailableText(opt("voicestudio", "a", false))).toBe("本机查不到这条声线，选不了。");
    expect(unavailableText(opt("voicestudio", "a"), "voice_unavailable")).toBe(SWITCH_CODES.voice_unavailable);
    expect(unavailableText(opt("voicestudio", "a"), "new_code")).toContain("new_code");
  });

  it("has a plain sentence for every 409 code of POST /voice/voice", () => {
    for (const code of ["voice_provider_unavailable", "unknown_voice", "voice_unavailable"]) {
      const failure = switchFailure(new ApiError("POST", "/voice/voice", 409, JSON.stringify({ code })));
      expect(failure).toEqual({ code, text: SWITCH_CODES[code], uncertain: false });
      expect(failure.text).not.toContain(code);
    }
    expect(switchFailure(new ApiError("POST", "/voice/voice", 500, "boom")).text).toBe("服务返回 500：boom");
    const timeout = switchFailure(new DOMException("timeout", "TimeoutError"));
    expect(timeout.uncertain).toBe(true);
  });

  it("explains a switch during a conversation by its engine", () => {
    expect(conversationNote({ active: false, engine: "local" })).toBeNull();
    expect(conversationNote({ active: true, engine: null })).toBeNull();
    expect(conversationNote({ active: true, engine: "local" })).toContain("下一句起");
    expect(conversationNote({ active: true, engine: "openai_realtime" })).toContain("云端声线");
  });

  it("does not claim the old voice stayed active when the server may have committed the switch", () => {
    for (const error of [
      new ApiError("POST", "/voice/voice", null, "socket closed"),
      new ApiError("POST", "/voice/voice", 502, "bad gateway"),
      new SyntaxError("invalid response"),
    ]) {
      expect(switchFailure(error).uncertain).toBe(true);
    }
  });
});

describe("the voice picker and a missing voice object", () => {
  beforeAll(() => {
    const storage = { getItem: () => null, setItem: () => undefined, removeItem: () => undefined };
    vi.stubGlobal("window", {
      location: { hash: "" }, localStorage: storage, innerWidth: 1440,
      addEventListener: () => undefined, removeEventListener: () => undefined,
    });
  });
  afterAll(() => vi.unstubAllGlobals());
  const health = (voice: unknown) => ({ mode: "live", latest_event_seq: 5, voice });
  const voiceBody = {
    dialogue: { available: true, backend: "ollama" }, wake: null, input: "none", input_reason: null,
    selection: { provider: "voicestudio", voice: "雷塞" },
    conversation: { active: false, engine: "local", idle_s: 90, max_s: 900, conversation_id: null, state: null, started_ms: null },
  };

  it("shows 「语音服务未就绪」 instead of throwing when /health.voice is null or missing", () => {
    for (const voice of [null, undefined]) {
      store.health = health(voice);
      const html = renderToStaticMarkup(<ChatDrawer open onClose={() => undefined} width={420} onResize={() => undefined} resizing={false} setResizing={() => undefined} />);
      expect(html).toContain("语音服务未就绪");
      expect(html).toContain("文字消息照常发送");
      expect(html).not.toContain("voice-trigger");
      expect(html).not.toContain("按住说话</");
    }
    store.health = health(voiceBody);
    const html = renderToStaticMarkup(<ChatDrawer open onClose={() => undefined} width={420} onResize={() => undefined} resizing={false} setResizing={() => undefined} />);
    expect(html).not.toContain("语音服务未就绪");
    expect(html).toContain("voice-trigger");
  });

  it("names the current voice and updates it from a voice_changed event", () => {
    store.health = health(voiceBody);
    store.events = [];
    expect(renderToStaticMarkup(<VoicePicker conversation={{ active: false, engine: null }} />)).toContain(">雷塞<");
    store.events = [changed(6, opt("kokoro", "af_heart", true, "en-us"))];
    expect(renderToStaticMarkup(<VoicePicker conversation={{ active: false, engine: null }} />)).toContain(">af_heart<");
    store.events = [];
  });

  it("shows a switch in flight and then 「已生效」 on the trigger", () => {
    store.health = health(voiceBody);
    voiceList.set({ options: adaptVoices(LIST), loading: false, error: null });
    receiptValue.set({ kind: "pending", key: { provider: "kokoro", voice: "af_heart" }, label: "af_heart" });
    expect(renderToStaticMarkup(<VoicePicker conversation={{ active: false, engine: null }} />)).toContain("切换中…");
    receiptValue.set({ kind: "done", key: { provider: "voicestudio", voice: "雷塞" }, label: "雷塞", at: 1 });
    expect(renderToStaticMarkup(<VoicePicker conversation={{ active: false, engine: null }} />)).toContain("已生效");
    receiptValue.set(null);
    refusedValue.set({});
  });
});

describe("conversation contract additions", () => {
  it("reads engine and limits from /health and uses them for end reasons", () => {
    const status = conversationStatus({ conversation: { active: true, conversation_id: "c", state: "listening", started_ms: 1, engine: "openai_realtime", idle_s: 90, max_s: 900 } })!;
    expect(status.engine).toBe("openai_realtime");
    expect(status.limits).toEqual({ idleS: 90, maxS: 900 });
    expect(endReasonText("idle", status.limits!)).toBe("90 秒没有人说话，已自动结束");
    expect(endReasonText("max_duration", status.limits!)).toBe("对话满 15 分钟，已自动结束");
    expect(endShort("idle", { idleS: 150, maxS: 600 })).toBe("2 分 30 秒无人说话");
    expect(limitsText()).toBe("60 秒没人说话或满 10 分钟会自动结束。");
    expect(spanText(600)).toBe("10 分钟");
    expect(conversationStatus({ conversation: { active: false, engine: "weird" } })?.engine).toBeNull();
  });

  it("takes the engine from the record, then the cost, then /health", () => {
    expect(conversationEngine(undefined, { costUsd: 0, engine: "openai_realtime" })).toBe("openai_realtime");
    expect(conversationEngine(undefined, { costUsd: 0.1, engine: null })).toBe("openai_realtime");
    expect(conversationEngine(undefined, { costUsd: 0, engine: null })).toBeNull();
    expect(conversationEngine({ conversation: { active: false, engine: "local" }, dialogue: { backend: "openai_realtime" } })).toBe("local");
    expect(START_CODES.kokoro_unavailable).toBeTruthy();
  });
});

describe("rule codes in words", () => {
  it("covers every rule code the service can set and keeps the code out of the text", () => {
    const codes = [
      "person_stale", "not_in_pause", "rejection_cooldown", "repeated_rejection_cooldown", "pause_too_short", "suggestion_spacing",
      "session_limit", "same_pause", "selfcheck_limit", "no_goal", "score_below_threshold", "environment_missing", "conversation_active",
      "goal_engaged", "goal_away", "goal_unknown", "state_engaged", "state_away", "state_unknown",
    ];
    for (const code of codes) {
      expect(RULE_LABELS[code], code).toBeTruthy();
      expect(ruleText(code)).not.toContain(code);
    }
    expect(ruleText("brand_new_rule")).toBe("被规则直接决定");
    expect(ruleText("constructor")).toBe("被规则直接决定");
  });

  it("translates a reason that repeats a rule code and preserves free-text explanations", () => {
    expect(decisionReason("conversation_active"))
      .toEqual({ text: "正在连续对话，提醒延后", title: "conversation_active" });
    expect(decisionReason("model")).toEqual({ text: "模型判断", title: "model" });
    expect(decisionReason("pause")).toEqual({ text: "停顿时评估", title: "pause" });
    expect(decisionReason("new_code")).toEqual({ text: "new_code" });
    expect(decisionReason("本段还没有拒绝过建议"))
      .toEqual({ text: "本段还没有拒绝过建议" });
  });
});
