import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import {
  VOICE_END_MARGIN_MS, VOICE_RESULT_WAIT_MS, VOICE_WINDOW_MS, applyVoiceEvent, feedbackSourceLabel, voiceHealthView, voiceView,
  type VoiceWindows,
} from "./voice";
import { VoiceLine } from "../sections/Decisions";
import { DecisionDetail } from "../sections/DecisionDetail";
import { actionName, adaptAction, manualGroupOf, resultWaitMs } from "./actions";

const T = 1_800_000_000_000;
const started = { phase: "started", decision_id: "d1", started_ms: T };
const ended = (speech: boolean) => ({ phase: "ended", decision_id: "d1", started_ms: T, ended_ms: T + 2300, speech_detected: speech });
const result = (intent: string, transcript?: string) => ({ ...ended(true), phase: "result", intent, keywords: ["okay"], recognition_ms: 52, ...(transcript ? { transcript } : {}) });
const run = (events: [number, unknown][], at = T) => events.reduce<VoiceWindows>((w, [seq, data]) => applyVoiceEvent(w, seq, data, at), {});

describe("voice_window state machine", () => {
  it("started: listening with the time left, counting down", () => {
    const w = run([[1, started]]).d1;
    expect(voiceView(w, T + 1500, false)).toMatchObject({ state: "listening", text: "正在听…", remainingMs: VOICE_WINDOW_MS - 1500 });
    expect(voiceView(w, T + VOICE_WINDOW_MS + 100, false).remainingMs).toBe(0);
  });

  it("four results: accept, wait, unclear, nobody spoke", () => {
    expect(voiceView(run([[1, started], [2, ended(true)], [3, result("accept", "Okay, sure.")]]).d1, T, false))
      .toMatchObject({ state: "accept", transcript: "Okay, sure." });
    expect(voiceView(run([[1, started], [3, result("wait")]]).d1, T, false)).toMatchObject({ state: "wait", text: "语音回应：等一下（再等等）", transcript: null });
    expect(voiceView(run([[3, result("unknown", "The blue kettle hums.")]]).d1, T, false)).toMatchObject({ state: "unclear", transcript: "The blue kettle hums." });
    expect(voiceView(run([[1, started], [2, ended(false)]]).d1, T + 3000, false)).toMatchObject({ state: "silent", text: "没人说话" });
  });

  it("ended with speech and no result: recognizing, then 「没听清」 (recognition failed)", () => {
    const w = run([[1, started], [2, ended(true)]], T + 2300).d1;
    expect(voiceView(w, T + 2400, false).state).toBe("recognizing");
    expect(voiceView(w, T + 2300 + VOICE_RESULT_WAIT_MS + 1, false).state).toBe("unclear");
  });

  it("panel first: the window is closed, shown as answered on the panel", () => {
    expect(voiceView(run([[1, started], [2, ended(false)]]).d1, T, true)).toMatchObject({ state: "panel", text: "已用面板回应，停止收听" });
    expect(voiceView(run([[1, started]]).d1, T + 500, true).state).toBe("panel");
  });

  it("out of order and duplicates: a later phase is never undone, a repeat changes nothing", () => {
    const after = run([[3, result("accept")], [1, started], [2, ended(true)]]).d1;
    expect(after).toMatchObject({ stage: 2, intent: "accept", seq: 3 });
    const once = run([[1, started], [3, result("wait")]]);
    expect(applyVoiceEvent(once, 3, result("wait"), T)).toBe(once);
    expect(applyVoiceEvent(once, 2, ended(true), T)).toBe(once);
    // A replayed result (no transcript) keeps the transcript the live event carried.
    const live = run([[1, started], [3, result("accept", "Okay.")]]);
    expect(applyVoiceEvent(live, 4, result("accept"), T).d1.transcript).toBe("Okay.");
  });

  it("a later window for the same decision replaces the earlier one; an older one is ignored", () => {
    const first = run([[1, started], [2, ended(false)]]);
    const second = applyVoiceEvent(first, 5, { ...started, started_ms: T + 60_000 }, T + 60_000);
    expect(second.d1).toMatchObject({ startedMs: T + 60_000, stage: 0 });
    expect(applyVoiceEvent(second, 6, ended(true), T)).toBe(second);
  });

  it("started without an end: 「没有收到结果」 once the window and a margin have passed", () => {
    const w = run([[1, started]], T).d1;
    expect(voiceView(w, T + VOICE_WINDOW_MS + VOICE_END_MARGIN_MS, false).state).toBe("listening");
    expect(voiceView(w, T + VOICE_WINDOW_MS + VOICE_END_MARGIN_MS + 1, false)).toMatchObject({ state: "no_result", text: "收音没有收到结果" });
  });

  it("ignores events without decision, phase or start", () => {
    const none = {};
    expect(applyVoiceEvent(none, 1, { phase: "started", started_ms: T }, T)).toBe(none);
    expect(applyVoiceEvent(none, 1, { decision_id: "d", phase: "paused", started_ms: T }, T)).toBe(none);
  });

  it("the card line: listening with seconds left; transcript in 「」 with the not-saved note", () => {
    const listening = renderToStaticMarkup(<VoiceLine window={run([[1, started]]).d1} now={T + 2000} panelAnswered={false} />);
    expect(listening).toContain("正在听…");
    expect(listening).toContain("还剩 <span class=\"num\">4</span> 秒");
    const heard = renderToStaticMarkup(<VoiceLine window={run([[3, result("accept", "Okay, sure.")]]).d1} now={T} panelAnswered={false} />);
    expect(heard).toContain("转写：「Okay, sure.」");
    expect(heard).toContain("转写不保存，刷新后不再显示");
  });
});

describe("transcripts are never persisted", () => {
  it("handling events and rendering writes nothing to web storage", () => {
    const writes: string[] = [];
    const storage = { setItem: (k: string) => writes.push(k), getItem: () => null, removeItem: () => undefined, clear: () => undefined, key: () => null, length: 0 };
    const g = globalThis as unknown as Record<string, unknown>;
    const saved = [g.localStorage, g.sessionStorage];
    g.localStorage = storage; g.sessionStorage = storage;
    try {
      const w = run([[1, started], [3, result("accept", "A synthetic sentence for the test.")]]);
      renderToStaticMarkup(<VoiceLine window={w.d1} now={T} panelAnswered={false} />);
    } finally {
      [g.localStorage, g.sessionStorage] = saved;
    }
    expect(writes).toEqual([]);
  });

});

describe("feedback source", () => {
  it("labels voice and panel; nothing for older records", () => {
    expect(feedbackSourceLabel("voice")).toBe("语音");
    expect(feedbackSourceLabel("panel")).toBe("面板");
    expect(feedbackSourceLabel(null)).toBeNull();
    expect(feedbackSourceLabel(undefined)).toBeNull();
  });

  it("the detail's 反馈 row names the source", () => {
    const base = { decision_id: "d", action: "suggest_break", feedback_answered: true, feedback: "accept", feedback_ts_ms: T };
    expect(renderToStaticMarkup(<DecisionDetail decision={{ ...base, feedback_source: "voice" }} />)).toContain("accept</span> · 语音");
    expect(renderToStaticMarkup(<DecisionDetail decision={{ ...base, feedback_source: "panel" }} />)).toContain("· 面板");
    expect(renderToStaticMarkup(<DecisionDetail decision={base} />)).not.toMatch(/· (语音|面板)/);
  });
});

describe("/health.voice", () => {
  const ready = {
    playback_enabled: true, cache_ready: true, clips_ready: 8, clips_required: 8, input: "mac",
    recognition_model_ready: true, microphone_permission: "authorized", input_reason: null,
  };

  it("all ready: four ready rows, not degraded", () => {
    const view = voiceHealthView(ready)!;
    expect(view.off).toBe(false);
    expect(view.rows.map((r) => [r.label, r.ready, r.text])).toEqual([
      ["播报缓存", true, "齐全（8/8 条）"], ["收音来源", true, "本机麦克风（mac）"], ["识别模型", true, "就绪"], ["麦克风", true, "已授权"],
    ]);
    expect(view.degraded).toBe(false);
  });

  it("partly unavailable: reasons from the service, degraded", () => {
    const view = voiceHealthView({ ...ready, cache_ready: false, clips_ready: 6, recognition_model_ready: false, input_reason: "parakeet_cache_missing", microphone_permission: "denied" })!;
    expect(view.rows.map((r) => [r.label, r.ready, r.reason])).toEqual([
      ["播报缓存", false, "缺的提示语播报时会跳过；运行 sm voice build 补齐"],
      ["收音来源", true, null],
      ["识别模型", false, "本机没有识别模型缓存"],
      // Denied permission alone does not raise a fault; only microphone_permission_denied as the reason does.
      ["麦克风", null, null],
    ]);
    expect(view.degraded).toBe(true);
  });

  it("all off folds into one line; no field means no section", () => {
    expect(voiceHealthView({ ...ready, playback_enabled: false, input: "none", recognition_model_ready: false, microphone_permission: "unavailable", input_reason: "disabled" })!.off).toBe(true);
    expect(voiceHealthView(undefined)).toBeNull();
  });

  it("playback only: input rows neutral, not degraded when the cache is complete", () => {
    const view = voiceHealthView({ ...ready, input: "none", recognition_model_ready: false, microphone_permission: "unavailable", input_reason: "disabled" })!;
    expect(view.off).toBe(false);
    expect(view.rows.slice(1).every((r) => r.ready === null)).toBe(true);
    expect(view.degraded).toBe(false);
  });
});

describe("voice actions (regression)", () => {
  it("「扬声器 · 语音」 waits its own 30 s timeout; the manual group lists the voice item", () => {
    const voice = adaptAction({ action_id: "v", ts_ms: T, target: "speaker", kind: "voice", trigger: "decision", group_id: "g", result: null, detail: "Would you like a short break?", timeout_ms: 30_000 })!;
    expect(actionName(voice)).toBe("扬声器 · 语音");
    expect(resultWaitMs(voice)).toBe(30_000 + 5_000);
    const plan = manualGroupOf({ manual_group: [{ target: "oled", kind: "display" }, { target: "speaker", kind: "sound" }, { target: "speaker", kind: "voice" }] }).plan;
    expect(plan.map((item) => actionName(item))).toEqual(["屏幕 · 显示", "扬声器 · 提示音", "扬声器 · 语音"]);
  });
});
