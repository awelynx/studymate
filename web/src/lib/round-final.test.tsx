import { afterEach, describe, expect, it, vi } from "vitest";
import { DEFAULT_MANUAL_GROUP, GROUP_DEADLINE_CAP_MS, GROUP_ITEM_MS, SINGLE_DEADLINE_MS, adaptAction, answerKind, triggerDeadlineMs, triggerSummary } from "./actions";
import { cooldownLeftMs, lockReducer, lockedState } from "./trigger";
import { INPUT_REASONS, VOICE_WINDOW_MS, applyVoiceEvent, voiceHealthView, voiceView } from "./voice";
import { resultRecords, withDeadline } from "../sections/Actions";

const NOW = 1_800_000_000_000;
const rec = (id: string, extra: Record<string, unknown> = {}) => adaptAction({
  action_id: id, ts_ms: NOW, target: "oled", kind: "display", trigger: "manual", group_id: "g", result: "ok", timeout_ms: 20_000, ...extra,
}, null)!;

describe("1. nothing from other callers while a request is in flight", () => {
  it("shows no actions while in flight; afterwards only the request's own records, in their newest copy", () => {
    const other = rec("other");
    expect(resultRecords(true, [other], { other })).toEqual([]);
    expect(resultRecords(true, null, { other })).toEqual([]);
    const mine = rec("mine", { result: null });
    expect(resultRecords(false, [mine], { mine: rec("mine"), other })).toEqual([rec("mine")]);
  });

  it("a refusal stays 「没有执行」 even if another caller's actions exist", () => {
    expect(answerKind(null, { code: "rate_limited", status: 429 })).toBe("refused");
    expect(triggerSummary({ group: true, records: [], errorText: "触发太频繁，服务要求稍等", unknown: false }, NOW).title).toBe("没有执行，触发太频繁，服务要求稍等");
  });
});

describe("3. the panel's own deadlines", () => {
  afterEach(() => vi.useRealTimers());

  it("single 10 s; a group 6 s per planned item, at most 25 s", () => {
    expect([SINGLE_DEADLINE_MS, GROUP_ITEM_MS, GROUP_DEADLINE_CAP_MS]).toEqual([10_000, 6_000, 25_000]);
    expect(triggerDeadlineMs(false, [{ target: "oled", kind: "display" }])).toBe(10_000);
    expect(triggerDeadlineMs(true, DEFAULT_MANUAL_GROUP)).toBe(18_000);
    expect(triggerDeadlineMs(true, [...DEFAULT_MANUAL_GROUP, { target: "speaker", kind: "voice" }])).toBe(24_000);
    expect(triggerDeadlineMs(true, [...DEFAULT_MANUAL_GROUP, ...DEFAULT_MANUAL_GROUP])).toBe(25_000);
  });

  it("aborts a request that never answers; the abort reads as an unknown answer", async () => {
    vi.useFakeTimers();
    const hanging = withDeadline(1000, (signal) => new Promise<never>((_, reject) => signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")))));
    const settled = hanging.then(() => "answered", (error: Error) => error.name);
    await vi.advanceTimersByTimeAsync(999);
    vi.advanceTimersByTime(1);
    expect(await settled).toBe("AbortError");
    expect(answerKind(null, { code: null, status: null })).toBe("unknown");
    expect(triggerSummary({ group: true, records: [], errorText: null, unknown: true }, NOW).title).toBe("结果不明，请看动作记录");
  });

  it("an answer before the deadline is passed through and the timer is cleared", async () => {
    vi.useFakeTimers();
    await expect(withDeadline(1000, async () => "ok")).resolves.toBe("ok");
    expect(vi.getTimerCount()).toBe(0);
  });
});

describe("4. cooldown never shows more than its length", () => {
  it("clamps what is left to the cooldown's own length", () => {
    let state = lockReducer(lockedState(), { type: "unlock", now: NOW });
    state = lockReducer(state, { type: "start", target: "oled", now: NOW });
    state = lockReducer(state, { type: "finish", now: NOW, cooldownMs: 3000 });
    expect(cooldownLeftMs(state, NOW - 250)).toBe(3000);
    expect(cooldownLeftMs(state, NOW + 2900)).toBe(100);
  });
});

describe("6. listening never shows more than the window", () => {
  it("a start a little in the page's future still shows at most 6 s", () => {
    const w = applyVoiceEvent({}, 1, { phase: "started", decision_id: "d", started_ms: NOW + 900 }, NOW).d;
    expect(voiceView(w, NOW, false).remainingMs).toBe(VOICE_WINDOW_MS);
  });

  it("uses the end reason from the service; unknown reasons as sent", () => {
    const end = (reason: string, extra: Record<string, unknown> = {}) =>
      applyVoiceEvent(applyVoiceEvent({}, 1, { phase: "started", decision_id: "d", started_ms: NOW }, NOW), 2,
        { phase: "ended", decision_id: "d", started_ms: NOW, ended_ms: NOW + 2000, speech_detected: reason !== "silence", reason, ...extra }, NOW).d;
    expect(voiceView(end("panel"), NOW, false).text).toBe("已用面板回应，停止收听");
    expect(voiceView(end("silence"), NOW, false).text).toBe("没人说话");
    expect(voiceView(end("ambient"), NOW, false)).toMatchObject({ text: "旁边有人声，这次没有收听", tone: "muted" });
    expect(voiceView(end("unknown"), NOW, false).text).toBe("语音回应：没听清");
    expect(voiceView(end("error", { error: "Microphone capture failed." }), NOW, false).text).toBe("收听出错：Microphone capture failed.");
    expect(voiceView(end("answered"), NOW + 2100, false).state).toBe("recognizing");
    expect(voiceView(end("some_future_reason"), NOW, false).text).toBe("收音结束：some_future_reason");
  });
});

describe("2. voice input health follows input_reason", () => {
  const base = {
    playback_enabled: true, cache_ready: true, clips_ready: 8, clips_required: 8, input: "mac",
    recognition_model_ready: true, microphone_permission: "authorized", input_reason: null,
  };
  const row = (view: ReturnType<typeof voiceHealthView>, key: string) => view!.rows.find((r) => r.key === key)!;

  it("recognition_failed: overall line, the model row is no longer ready, status bar line", () => {
    const view = voiceHealthView({ ...base, input_reason: "recognition_failed" })!;
    expect(view.status).toEqual({ text: "收音不可用：识别出错", tone: "bad" });
    expect(row(view, "model")).toMatchObject({ ready: false, text: "不可用", reason: "识别出错" });
    expect(row(view, "mic").ready).toBe(true);
    expect(view.degraded).toBe(true);
  });

  it("microphone_capture_failed marks the microphone row", () => {
    const view = voiceHealthView({ ...base, input_reason: "microphone_capture_failed" })!;
    expect(row(view, "mic")).toMatchObject({ ready: false, text: "不可用", reason: "麦克风采集失败" });
    expect(row(view, "model").ready).toBe(true);
  });

  it("baseline is neutral, not a fault; loading is in progress", () => {
    const baseline = voiceHealthView({ ...base, input_reason: "baseline" })!;
    expect(baseline.status).toEqual({ text: "基线模式不收音", tone: "muted" });
    expect(baseline.degraded).toBe(false);
    const loading = voiceHealthView({ ...base, recognition_model_ready: false, input_reason: "loading" })!;
    expect(loading.status).toEqual({ text: "识别模型加载中", tone: "muted" });
    expect(row(loading, "model")).toMatchObject({ ready: null, text: "加载中" });
    expect(loading.degraded).toBe(false);
  });

  it("an unknown reason is a fault shown as its code", () => {
    const view = voiceHealthView({ ...base, input_reason: "new_reason_code" })!;
    expect(view.status).toEqual({ text: "收音不可用：new_reason_code", tone: "bad" });
    expect(view.degraded).toBe(true);
  });

  it("every value in the contract has a Chinese line", () => {
    for (const reason of ["disabled", "baseline", "loading", "unsupported_platform", "missing_voice_dependencies", "parakeet_cache_missing",
      "parakeet_load_failed", "microphone_permission_denied", "microphone_capture_failed", "recognition_failed"]) {
      expect(INPUT_REASONS[reason]).toMatch(/[一-龥]/);
    }
  });

  it("null with everything ready: no overall line", () => {
    expect(voiceHealthView(base)!.status).toBeNull();
  });
});
