import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { own, has } from "./lookup";
import { OUTCOME_LABELS, actionName, errorText, summarizeActions, adaptAction } from "./actions";
import { label, CLASS_LABELS } from "./labels";
import { SIGNAL_STATUS, deviceStatusInfo } from "./devices";
import { applyVoiceEvent, feedbackSourceLabel, speechText, voiceFault, voiceHealthView, voiceView } from "./voice";
import { OutcomeText } from "../sections/Actions";
import { DecisionDetail } from "../sections/DecisionDetail";
import { VoiceLine } from "../sections/Decisions";

const NOW = 1_800_000_000_000;

describe("6. code lookups never reach the object prototype", () => {
  it("own/has only see the table's own keys", () => {
    expect(own(OUTCOME_LABELS, "__proto__")).toBeUndefined();
    expect(own(OUTCOME_LABELS, "constructor")).toBeUndefined();
    expect(own(OUTCOME_LABELS, "ok")).toBe("成功");
    expect(has(OUTCOME_LABELS, "toString")).toBe(false);
    expect(own(OUTCOME_LABELS, null)).toBeUndefined();
  });

  it("prototype-like codes are shown as sent everywhere text is looked up", () => {
    for (const code of ["__proto__", "constructor", "toString", "hasOwnProperty"]) {
      expect(actionName({ target: code, kind: code })).toBe(`${code} · ${code}`);
      expect(errorText(code)).toBe(code);
      expect(label(CLASS_LABELS, code)).toBe(code);
      expect(deviceStatusInfo(code).label).toBe(code);
      expect(feedbackSourceLabel(code)).toBe(code);
      expect(renderToStaticMarkup(<OutcomeText outcome={code} />)).toContain(code);
      expect(renderToStaticMarkup(<OutcomeText outcome={code} />)).not.toContain("[object Object]");
      expect(own(SIGNAL_STATUS, code)).toBeUndefined();
    }
    const v = voiceHealthView({ playback_enabled: false, input: "mac", recognition_model_ready: false, microphone_permission: "__proto__", input_reason: "__proto__" })!;
    expect(v.status?.text).toBe("收音不可用：__proto__");
    expect(JSON.stringify(v)).not.toContain("[object Object]");
    const w = applyVoiceEvent({}, 1, { phase: "__proto__", decision_id: "d", started_ms: NOW }, NOW);
    expect(w).toEqual({});
    const ended = applyVoiceEvent(applyVoiceEvent({}, 1, { phase: "started", decision_id: "d", started_ms: NOW }, NOW), 2,
      { phase: "ended", decision_id: "d", started_ms: NOW, reason: "__proto__" }, NOW).d;
    expect(voiceView(ended, NOW, false).text).toBe("收音结束：__proto__");
    const action = adaptAction({ action_id: "a", ts_ms: NOW, target: "oled", kind: "display", result: "__proto__" })!;
    expect(summarizeActions([action], NOW).total).toBe(1);
  });
});

describe("4. one fault rule for the local card and the status bar", () => {
  const mac = { playback_enabled: false, cache_ready: false, clips_ready: 0, clips_required: 8, input: "mac" };
  const rows = (view: ReturnType<typeof voiceHealthView>) => view!.rows.map((r) => [r.label, r.ready, r.text]);

  it("baseline or loading with the model not ready and permission not determined: neutral, no status-bar line", () => {
    for (const reason of ["baseline", "loading"]) {
      const view = voiceHealthView({ ...mac, recognition_model_ready: false, microphone_permission: "not_determined", input_reason: reason })!;
      expect(view.degraded).toBe(false);
      expect(view.status?.tone).toBe("muted");
      expect(view.rows.some((r) => r.ready === false)).toBe(false);
      expect(view.rows.find((r) => r.key === "mic")!.text).toBe("尚未请求授权");
      expect(view.rows.find((r) => r.key === "model")!.text).toBe(reason === "loading" ? "加载中" : "未就绪");
      expect(voiceFault({ ...mac, input_reason: reason })).toEqual({ input: null, playback: false });
    }
  });

  it("null with the model ready and permission not determined: no fault, the microphone row is neutral", () => {
    const view = voiceHealthView({ ...mac, recognition_model_ready: true, microphone_permission: "not_determined", input_reason: null })!;
    expect(view.degraded).toBe(false);
    expect(view.status).toBeNull();
    expect(rows(view)).toContainEqual(["麦克风", null, "尚未请求授权"]);
    expect(rows(view)).toContainEqual(["识别模型", true, "就绪"]);
  });

  it("each of the fault values: overall line, its row red, status bar", () => {
    const cases: [string, string, string][] = [
      ["unsupported_platform", "model", "这个系统不支持本机收音"],
      ["missing_voice_dependencies", "model", "缺少收音和识别依赖"],
      ["parakeet_cache_missing", "model", "本机没有识别模型缓存"],
      ["parakeet_load_failed", "model", "识别模型加载失败"],
      ["microphone_capture_failed", "mic", "麦克风采集失败"],
      ["recognition_failed", "model", "识别出错"],
      ["microphone_permission_denied", "mic", "麦克风权限被拒绝"],
    ];
    for (const [reason, key, text] of cases) {
      const view = voiceHealthView({ ...mac, recognition_model_ready: true, microphone_permission: "authorized", input_reason: reason })!;
      expect(view.status).toEqual({ text: `收音不可用：${text}`, tone: "bad" });
      expect(view.rows.find((r) => r.key === key)).toMatchObject({ ready: false, text: "不可用", reason: text });
      expect(view.degraded).toBe(true);
    }
  });

  it("disabled and input none are not faults", () => {
    expect(voiceFault({ ...mac, input: "none", input_reason: "disabled" })).toEqual({ input: null, playback: false });
    expect(voiceHealthView({ ...mac, input: "none", input_reason: "disabled" })!.degraded).toBe(false);
  });
});

describe("1-2. end reasons and the reply's length", () => {
  const window = (ended: Record<string, unknown>, result?: Record<string, unknown>) => {
    let w = applyVoiceEvent({}, 1, { phase: "started", window_id: "w", decision_id: "d", started_ms: NOW }, NOW);
    w = applyVoiceEvent(w, 2, { phase: "ended", window_id: "w", decision_id: "d", started_ms: NOW, ended_ms: NOW + 1500, ...ended }, NOW);
    if (result) w = applyVoiceEvent(w, 3, { phase: "result", window_id: "w", decision_id: "d", started_ms: NOW, ended_ms: NOW + 1500, ...result }, NOW);
    return w.d;
  };

  it("answered shows the result, with words and seconds", () => {
    const w = window({ reason: "answered", speech_detected: true, word_count: 2, speech_ms: 800 }, { intent: "wait", word_count: 2, speech_ms: 800, transcript: "Not now." });
    expect(voiceView(w, NOW + 1600, false)).toMatchObject({ state: "wait", speech: "2 个词，0.8 秒" });
    const html = renderToStaticMarkup(<VoiceLine window={w} now={NOW + 1600} panelAnswered={false} />);
    expect(html).toContain("2 个词，0.8 秒");
  });

  it("silence has no words; ambient is neutral; fields missing show nothing", () => {
    expect(voiceView(window({ reason: "silence", word_count: 0 }), NOW, false)).toMatchObject({ text: "没人说话", speech: null });
    expect(voiceView(window({ reason: "ambient", word_count: null, speech_ms: null }), NOW, false)).toMatchObject({ text: "旁边有人声，这次没有收听", tone: "muted" });
    expect(speechText(null, undefined)).toBeNull();
    expect(speechText(3, null)).toBe("3 个词");
  });

  it("the detail's 反馈 row shows words and seconds for spoken feedback only", () => {
    const base = { decision_id: "d", action: "suggest_break", feedback_answered: true, feedback: "accept", feedback_ts_ms: NOW };
    expect(renderToStaticMarkup(<DecisionDetail decision={{ ...base, feedback_source: "voice", feedback_word_count: 2, feedback_speech_ms: 800 }} />)).toContain("（2 个词，0.8 秒）");
    expect(renderToStaticMarkup(<DecisionDetail decision={{ ...base, feedback_source: "panel", feedback_word_count: null, feedback_speech_ms: null }} />)).not.toContain("个词");
  });
});
