import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import type { StreamEvent } from "../api/types";
import { ApiError, api } from "../api/client";
import {
  EFFECT_CODES, PREVIEW_CODES, UNAVAILABLE_REASONS, adaptEffect, adaptVoices, answerCursor, canSelectVoice, cloudGroupNote,
  currentEffect, currentVoice, effectFailure, effectNote, mergeEffectReading, placeGroups, previewActionId, previewFailure, selectable,
  unavailableText, voiceSubtitle, type VoiceOption,
} from "./voices";
import {
  adaptPage, adaptRecord, endReasonText, endShort, startedWith,
} from "./conversation";
import { applyStreamEvents, changeText, emptyInteraction, hintText } from "./interactionMode";

/**
 * Voices, second round (contract 「声线和试听」「语音变声」「连续语音对话」): unavailable reasons, the cloud group, ordered
 * switch answers, the board preview, the voice effect, per-conversation limits and voice mode switches. Only mocks:
 * nothing here reaches a service, a board or a speaker, and nothing plays audio.
 */

const store = vi.hoisted(() => ({ health: null as unknown, events: [] as unknown[] }));
vi.mock("../store", async (original) => ({
  ...(await original<typeof import("../store")>()),
  useNow: () => 2_000,
  useStore: () => ({
    health: { value: store.health, error: null, loading: false }, log: { events: store.events }, connection: { status: "open" },
    refreshHealth: async () => null, acceptAnswer: () => true, notify: () => undefined, resolve: () => undefined,
  }),
}));
// The popover renders open so its content can be read without a DOM.
vi.mock("../components/usePopover", () => ({
  usePopover: () => ({ open: true, setOpen: () => undefined, toggle: () => undefined, close: () => undefined, root: { current: null }, trigger: { current: null } }),
}));
const { VoicePicker, voiceList, previewValue, effectValue, receiptValue } = await import("../sections/VoicePicker");

const LIST = { voices: [
  { provider: "voicestudio", voice: "雷塞", label: "雷塞", language: "zh", available: true, unavailable_reason: null },
  { provider: "voicestudio", voice: "旧声线", label: "旧声线", language: "zh", available: false, unavailable_reason: "voice_deleted" },
  { provider: "voicestudio", voice: "坏声线", label: "坏声线", language: "zh", available: false, unavailable_reason: "synthesis_failed" },
  { provider: "kokoro", voice: "af_heart", label: "af_heart", language: "en-us", available: false, unavailable_reason: "model_missing" },
  { provider: "openai", voice: "marin", label: "Marin", language: "en", available: false, unavailable_reason: "cloud_engine_disabled" },
  { provider: "openai", voice: "cedar", label: "Cedar", language: "en", available: false, unavailable_reason: "cloud_engine_disabled" },
] };
const changed = (seq: number, option: Partial<VoiceOption>): StreamEvent =>
  ({ seq, ts_ms: seq, kind: "voice_changed", turn_id: null, data: { ...option } });
const opt = (provider: string, voice: string): VoiceOption => ({ provider, voice, label: voice, language: null, available: true });

describe("why a voice is unavailable", () => {
  it("reads unavailable_reason and has one plain sentence for each contract reason", () => {
    const options = adaptVoices(LIST);
    expect(options.map((item) => item.unavailableReason)).toEqual([
      null, "voice_deleted", "synthesis_failed", "model_missing", "cloud_engine_disabled", "cloud_engine_disabled",
    ]);
    for (const reason of ["model_missing", "engine_unreachable", "voice_deleted", "synthesis_failed", "cloud_engine_disabled"]) {
      const text = unavailableText({ ...opt("voicestudio", "x"), available: false, unavailableReason: reason });
      expect(text, reason).toBe(UNAVAILABLE_REASONS[reason]);
      expect(text).not.toContain(reason);
    }
    expect(unavailableText({ ...opt("kokoro", "x"), available: false, unavailableReason: "brand_new" })).toContain("brand_new");
    // An available entry never carries a reason, even if a service sent one.
    expect(adaptVoices({ voices: [{ provider: "kokoro", voice: "a", available: true, unavailable_reason: "model_missing" }] })[0].unavailableReason).toBeNull();
  });

  it("lets a voice whose last synthesis failed be chosen and previewed again; the others are greyed", () => {
    const [ok, deleted, failed, missing, cloud] = adaptVoices(LIST);
    expect([ok, deleted, failed, missing, cloud].map(selectable)).toEqual([true, false, true, false, false]);
    expect(canSelectVoice(failed, failed)).toBe(true);
    expect(canSelectVoice(ok, ok)).toBe(false);
    expect(canSelectVoice(deleted, deleted)).toBe(false);
  });
});

describe("the cloud group", () => {
  it("puts OpenAI voices in 云端 after the local engines", () => {
    const groups = placeGroups(adaptVoices(LIST));
    expect(groups.map((group) => group.place)).toEqual(["local", "cloud"]);
    expect(groups[0].providers.map(([provider]) => provider)).toEqual(["voicestudio", "kokoro"]);
    expect(groups[1].providers.map(([provider, items]) => [provider, items.length])).toEqual([["openai", 2]]);
    expect(placeGroups(adaptVoices(LIST).slice(0, 1)).map((group) => group.place)).toEqual(["local"]);
  });

  it("says why the whole group is grey when the cloud engine is off, and when it applies when on", () => {
    const options = adaptVoices(LIST);
    expect(cloudGroupNote(options)).toContain("云端引擎没开");
    const on = options.map((item) => (item.provider === "openai" ? { ...item, available: true, unavailableReason: null } : item));
    expect(cloudGroupNote(on)).toContain("从下一段云端对话起生效");
    expect(voiceSubtitle({ provider: "openai", voice: "marin" })).toContain("提醒播报和本机回复仍用最近一次选的本机声线");
  });
});

describe("switch answers carry epoch and seq", () => {
  const options = adaptVoices(LIST);
  const health = (seq: number, voice = "雷塞") => ({ selection: { provider: "voicestudio", voice }, latestSeq: seq, epoch: "E1" });
  const answer = (seq: number, epoch = "E1") => ({ option: opt("openai", "marin"), afterSeq: null, seq, epoch });

  it("reads the cursor of an answer", () => {
    expect(answerCursor({ seq: 7, epoch: "E1" })).toEqual({ seq: 7, epoch: "E1" });
    expect(answerCursor({ seq: -1, epoch: "" })).toEqual({ seq: null, epoch: null });
    expect(answerCursor(null)).toEqual({ seq: null, epoch: null });
  });

  it("orders the answer with /health and voice_changed by seq, like the interaction mode", () => {
    // Newer than health: the answer.
    expect(currentVoice(health(11), [], options, answer(12))?.key.voice).toBe("marin");
    // A health read at the same cursor is the same state read earlier: the answer wins the tie.
    expect(currentVoice(health(12), [], options, answer(12))?.key.voice).toBe("marin");
    // A health read after it is newer.
    expect(currentVoice(health(13, "旧声线"), [], options, answer(12))?.key.voice).toBe("旧声线");
    // The answer's own event, then a later change from another client.
    expect(currentVoice(health(11), [changed(12, opt("openai", "marin"))], options, answer(12))?.seq).toBe(12);
    expect(currentVoice(health(11), [changed(12, opt("openai", "marin")), changed(13, opt("kokoro", "af_heart"))], options, answer(12))?.key.voice)
      .toBe("af_heart");
    // An answer that arrives after a later event does not take it back.
    expect(currentVoice(health(11), [changed(14, opt("kokoro", "af_heart"))], options, answer(12))?.key.voice).toBe("af_heart");
    // An answer from another epoch is not compared at all.
    expect(currentVoice(health(3), [], options, answer(12, "E0"))?.key.voice).toBe("雷塞");
  });
});

describe("the board preview", () => {
  it("names every refusal in words, the offline board first", () => {
    const offline = previewFailure(new ApiError("POST", "/voice/preview", 409, JSON.stringify({ code: "board_offline" })));
    expect(offline).toEqual({ code: "board_offline", text: PREVIEW_CODES.board_offline, uncertain: false });
    expect(offline.text).toContain("主板离线，没有出声");
    for (const code of [...Object.keys(PREVIEW_CODES), "unknown_voice", "voice_provider_unavailable", "cloud_engine_disabled"]) {
      const failure = previewFailure(new ApiError("POST", "/voice/preview", 409, JSON.stringify({ code })));
      expect(failure.text, code).not.toContain(code);
      expect(failure.uncertain).toBe(false);
    }
    expect(previewFailure(new ApiError("POST", "/voice/preview", 409, JSON.stringify({ code: "odd" }))).text).toContain("odd");
    expect(previewFailure(new ApiError("POST", "/voice/preview", null, "socket")).uncertain).toBe(true);
    expect(previewFailure(new DOMException("timeout", "TimeoutError")).text).toContain("不确定主板有没有出声");
    expect(previewActionId({ provider: "voicestudio", voice: "雷塞", action_id: "a-9", result: "ok" })).toBe("a-9");
  });

  it("POSTs the entry to /voice/preview and plays nothing in the browser", async () => {
    const calls: { url: string; init: RequestInit }[] = [];
    const audio = vi.fn();
    vi.stubGlobal("Audio", audio);
    vi.stubGlobal("fetch", async (url: string, init: RequestInit) => {
      calls.push({ url, init });
      return new Response(JSON.stringify({ provider: "voicestudio", voice: "雷塞", action_id: "a-1", result: "ok" }),
        { status: 200, headers: { "content-type": "application/json" } });
    });
    try {
      const body = await api.previewVoice("voicestudio", "雷塞");
      expect(previewActionId(body)).toBe("a-1");
      expect(calls).toHaveLength(1);
      expect(calls[0].url).toBe("/voice/preview");
      expect(calls[0].init.method).toBe("POST");
      expect(JSON.parse(String(calls[0].init.body))).toEqual({ provider: "voicestudio", voice: "雷塞" });
      expect(audio).not.toHaveBeenCalled();
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

describe("the voice effect", () => {
  const event = (seq: number, preset: string): StreamEvent => ({ seq, ts_ms: seq, kind: "voice_effect_changed", turn_id: null, data: { preset } });

  it("reads the snapshot and orders events after it", () => {
    const answer = adaptEffect({ preset: "light", epoch: "E1", seq: 10 })!;
    expect(answer).toEqual({ preset: "light", seq: 10, epoch: "E1" });
    expect(adaptEffect({ preset: "loud" })).toBeNull();
    expect(currentEffect(answer, [], "E1")?.preset).toBe("light");
    expect(currentEffect(answer, [event(9, "strong")], "E1")?.preset).toBe("light");
    expect(currentEffect(answer, [event(10, "light")], "E1")?.preset).toBe("light");
    expect(currentEffect(answer, [event(11, "strong")], "E1")?.preset).toBe("strong");
    expect(currentEffect(answer, [event(11, "bogus")], "E1")?.preset).toBe("light");
    expect(currentEffect(answer, [], "E2")).toBeNull();
    expect(currentEffect(null, [event(3, "medium")], "E1")?.preset).toBe("medium");
  });

  it("keeps the newer effect reading regardless of reply order and takes the write on equal cursors", () => {
    const read = adaptEffect({ preset: "strong", epoch: "E1", seq: 10 })!;
    const write = adaptEffect({ preset: "light", epoch: "E1", seq: 9 })!;
    expect(mergeEffectReading(read, write, "write")).toBe(read);
    expect(mergeEffectReading(write, read, "read")).toBe(read);
    const sameCursor = { ...write, seq: read.seq };
    expect(mergeEffectReading(read, sameCursor, "write")).toBe(sameCursor);
    expect(mergeEffectReading(sameCursor, read, "read")).toBe(sameCursor);
    const restarted = { ...write, epoch: "E2", seq: 1 };
    expect(mergeEffectReading(read, restarted, "read")).toBe(restarted);
  });

  it("explains when a change is heard and why it was refused", () => {
    expect(effectNote(true)).toContain("从下一句起生效");
    expect(effectNote(true)).toContain("已经合成或在播放的句子按原来的档位说完");
    expect(effectNote(false)).toContain("从下一句起生效");
    expect(effectFailure(new ApiError("POST", "/voice/effect", 409, JSON.stringify({ code: "voice_effect_unavailable" }))))
      .toBe(EFFECT_CODES.voice_effect_unavailable);
    expect(effectFailure(new ApiError("POST", "/voice/effect", null, "x"))).toContain("不确定");
  });
});

describe("the voice popover", () => {
  beforeAll(() => {
    const storage = { getItem: () => null, setItem: () => undefined, removeItem: () => undefined };
    vi.stubGlobal("window", {
      location: { hash: "" }, localStorage: storage, innerWidth: 1440,
      addEventListener: () => undefined, removeEventListener: () => undefined,
    });
  });
  afterAll(() => vi.unstubAllGlobals());
  beforeEach(() => {
    store.health = { mode: "live", epoch: "E1", latest_event_seq: 5, voice: { selection: { provider: "voicestudio", voice: "雷塞" } } };
    store.events = [];
    voiceList.set({ options: adaptVoices(LIST), loading: false, error: null });
    effectValue.set({ answer: { preset: "medium", seq: 5, epoch: "E1" }, loading: false, error: null, unsupported: false, pending: null, failure: null });
    previewValue.set(null);
    receiptValue.set(null);
  });
  const render = (active = false) => renderToStaticMarkup(<VoicePicker conversation={{ active, engine: active ? "local" : null }} />);

  it("shows the four effect presets beside the voices, the current one checked, and when a change is heard", () => {
    const html = render();
    expect(html).toContain('aria-labelledby="voice-effect-label"');
    for (const label of [">原声<", ">轻<", ">中<", ">强<"]) expect(html).toContain(label);
    expect(html).toMatch(/aria-checked="true" data-value="medium"/);
    expect(html).toContain("变声中");
    expect(html).toContain("从下一句起生效");
    expect(render(true)).toContain("对话进行中换档，从下一句起生效");
    effectValue.set({ ...effectValue.get(), unsupported: true });
    expect(render()).not.toContain("voice-effect-label");
  });

  it("warns that a preview makes the real board speak, and groups 本机 and 云端", () => {
    const html = render();
    expect(html).toContain("会让真实主板出声");
    expect(html).toContain("真实的主板扬声器");
    expect(html).toContain("浏览器里不放声音");
    expect(html.indexOf(">本机")).toBeLessThan(html.indexOf(">云端"));
    expect(html).toContain("云端引擎没开");
    // The group says it once; the rows do not repeat it.
    expect(html).not.toContain(UNAVAILABLE_REASONS.cloud_engine_disabled);
    expect(html).toContain(UNAVAILABLE_REASONS.voice_deleted);
    expect(html).not.toContain("<audio");
  });

  it("shows the preview in flight, the board's receipt and an offline refusal on the row", () => {
    previewValue.set({ kind: "pending", key: { provider: "voicestudio", voice: "雷塞" } });
    expect(render()).toContain("播放中");
    previewValue.set({ kind: "done", key: { provider: "voicestudio", voice: "雷塞" }, actionId: "a-1" });
    expect(render()).toContain("主板已播完 “Ready when you are.”");
    previewValue.set({ kind: "failed", key: { provider: "voicestudio", voice: "雷塞" }, code: "board_offline", text: PREVIEW_CODES.board_offline, uncertain: false });
    const html = render();
    expect(html).toContain("试听没有成功。");
    expect(html).toContain("主板离线，没有出声");
    expect(html).toContain('title="原因 board_offline"');
  });

  it("disables previews during a conversation and says so once", () => {
    previewValue.set({ kind: "pending", key: { provider: "voicestudio", voice: "雷塞" } });
    const html = render(true);
    expect(html).toContain("连续对话进行中不能试听");
    expect(html.match(/class="voice-preview(?: busy)?"[^>]*disabled=""/g)?.length)
      .toBe(html.match(/class="voice-preview(?: busy)?"/g)?.length);
    expect(html).toMatch(/class="voice-preview busy" disabled=""/);
  });
});

describe("a conversation's own limits", () => {
  const started = (id: string, data: Record<string, unknown>): StreamEvent =>
    ({ seq: 1, ts_ms: 1, kind: "voice_conversation", turn_id: null, data: { conversation_id: id, phase: "started", started_ms: 1, ...data } });

  it("reads engine, idle_s and max_s from the started event and the record", () => {
    expect(startedWith([started("c1", { engine: "openai_realtime", idle_s: 45, max_s: 300, trigger: "voice" })], "c1"))
      .toEqual({ engine: "openai_realtime", limits: { idleS: 45, maxS: 300 } });
    // Events from before the upgrade have nulls.
    expect(startedWith([started("c1", { engine: null, idle_s: null, max_s: null })], "c1")).toEqual({ engine: null, limits: null });
    expect(startedWith([], "c1")).toBeNull();
    expect(adaptRecord({ conversation_id: "c", engine: "local", idle_s: 30, max_s: 120, started_ms: 1, turn_count: 0 })?.limits)
      .toEqual({ idleS: 30, maxS: 120 });
  });

  it("explains each history row with its own limits, and an old record without a number", () => {
    const page = adaptPage({ as_of_seq: 9, conversations: [
      { conversation_id: "new", engine: "local", idle_s: 45, max_s: 300, started_ms: 1, ended_ms: 2, end_reason: "idle", turn_count: 1, cost_usd_estimate: 0 },
      { conversation_id: "old", engine: "local", idle_s: null, max_s: null, started_ms: 1, ended_ms: 2, end_reason: "max_duration", turn_count: 1, cost_usd_estimate: 0 },
    ] });
    expect(endShort(page.conversations[0].endReason, page.conversations[0].limits)).toBe("45 秒无人说话");
    expect(endShort(page.conversations[1].endReason, page.conversations[1].limits)).toBe("到时长上限");
    expect(endReasonText("idle", null)).toBe("长时间没有人说话，已自动结束");
    expect(endReasonText("max_duration", { idleS: 45, maxS: 300 })).toBe("对话满 5 分钟，已自动结束");
  });
});

describe("a mode switched by voice", () => {
  it("shows 「语音切到专注 / 陪伴」 in the status bar hint and beside the session, like a tap", () => {
    const event = (seq: number, mode: string): StreamEvent =>
      ({ seq, ts_ms: seq, kind: "interaction_mode_changed", turn_id: null, data: { interaction_mode: mode, source: "voice" } });
    const state = applyStreamEvents({ ...emptyInteraction(), mode: "buddy", knownAt: 1 }, [event(2, "focus")], 0);
    expect(state.mode).toBe("focus");
    expect(changeText(state.last!)).toBe("语音切到专注");
    expect(hintText(state.last!)).toBe("语音切到专注");
    const back = applyStreamEvents(state, [event(3, "buddy")], 10);
    expect(hintText(back.last!)).toBe("语音切到陪伴");
  });
});
