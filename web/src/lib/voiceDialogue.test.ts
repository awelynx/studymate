import { describe, expect, it } from "vitest";
import { ApiError } from "../api/client";
import type { StreamEvent } from "../api/types";
import {
  ENDED_LINGER_MS, FOLLOWUP_WINDOW_MS, NOTICE_LINGER_MS, PTT_LIMIT_MS, PttController, STALL_MARGIN_MS, WORK_STALL_MS,
  applyStageEvent, applyStageQuery, dialogueHealth, emptyStage, isStalled, pttBlock, stageView, timingView, voiceFailure,
  voiceRounds, type StageState,
} from "./voiceDialogue";

const T = 1_800_000_000_000;
const ev = (seq: number, phase: string, extra: Record<string, unknown> = {}, ts = T + seq * 100): StreamEvent => ({
  seq, ts_ms: ts, kind: "voice_turn", turn_id: null,
  data: { voice_turn_id: "a1", chain_id: "a1", round: 1, trigger: "ptt", chat_turn_id: null, phase, ...extra },
});
const run = (events: StreamEvent[], at = T, state: StageState = emptyStage()) =>
  events.reduce((s, e) => applyStageEvent(s, e, at), state);

describe("stage machine", () => {
  it("walks every stage with a name, forward only", () => {
    const steps: [string, string, string | null][] = [
      ["started", "准备收音", null], ["listening", "正在听", null], ["captured", "识别中", null],
      ["transcribed", "思考中", "等模型的回答"], ["filler_started", "思考中", "板子在说垫话，等模型的回答"],
      ["first_sentence", "思考中", "板子在说垫话，等模型的回答"], ["synthesized", "思考中", "板子在说垫话，等模型的回答"],
      ["playback_started", "正在回答", null],
    ];
    let state = emptyStage();
    steps.forEach(([phase, label, detail], index) => {
      state = applyStageEvent(state, ev(index + 1, phase), T);
      const view = stageView(state, T);
      expect(view.label).toBe(label);
      if (detail) expect(view.detail).toBe(detail);
      expect(view.active).toBe(true);
    });
  });

  it("ignores repeated, older and backward events", () => {
    const state = run([ev(1, "started"), ev(2, "listening"), ev(4, "captured")]);
    expect(run([ev(4, "captured")], T, state)).toBe(state);
    expect(run([ev(3, "listening")], T, state).turn?.phase).toBe("captured");
    // A newer seq that goes back in the round's order does not move the bar either.
    expect(run([ev(5, "listening")], T, state).turn?.phase).toBe("captured");
  });

  it("follow-up round: 接着听 with the countdown and the round number", () => {
    const at = T + 50;
    const state = run([
      ev(1, "started"), ev(2, "ended", { timings: {} }),
      ev(3, "listening", { voice_turn_id: "b2", round: 2, trigger: "followup", followup_deadline_ms: T + 300 + FOLLOWUP_WINDOW_MS }),
    ], at);
    // Same clocks (offset 0): the deadline minus now.
    const view = stageView({ ...state, offset: 0 }, T + 300 + 2_000);
    expect(view).toMatchObject({ stage: "followup", label: "接着听", round: 2 });
    expect(view.remainingMs).toBe(FOLLOWUP_WINDOW_MS - 2_000);
    // A follow-up without a deadline uses the contract's 6 s window from its listening event.
    const plain = run([ev(3, "listening", { voice_turn_id: "b2", round: 2, trigger: "followup" })], at);
    expect(stageView({ ...plain, offset: 0 }, T + 300 + 1_000).remainingMs).toBe(FOLLOWUP_WINDOW_MS - 1_000);
  });

  it("ends: ended collapses, an empty round and an error linger with their reason", () => {
    const ended = run([ev(1, "started"), ev(2, "ended", { reason: null })]);
    expect(stageView(ended, T).stage).toBe("ended");
    expect(stageView(ended, T + ENDED_LINGER_MS).visible).toBe(false);
    const empty = run([ev(1, "started"), ev(2, "ended", { reason: "silence" })]);
    expect(stageView(empty, T + 2_000)).toMatchObject({ stage: "empty", detail: "没有听到说话", visible: true, active: false });
    const error = run([ev(1, "started"), ev(2, "error", { reason: "model_failed" })]);
    expect(stageView(error, T + 1_000)).toMatchObject({ stage: "error", detail: "语言模型出错", visible: true });
    expect(stageView(error, T + NOTICE_LINGER_MS).visible).toBe(false);
    expect(stageView(run([ev(1, "error", { reason: "brand_new" })]), T).detail).toBe("brand_new");
    // Nothing moves a finished round back.
    expect(run([ev(3, "playback_started")], T, error).turn?.phase).toBe("error");
  });

  it("interrupt: the new chain wins and the old chain's late cancelled event is ignored", () => {
    let state = run([ev(1, "started"), ev(2, "listening"), ev(3, "captured"), ev(4, "playback_started")]);
    state = run([ev(5, "started", { voice_turn_id: "c1", chain_id: "c1" })], T, state);
    state = run([ev(6, "cancelled", { reason: null })], T, state);
    expect(state.turn).toMatchObject({ chainId: "c1", phase: "started" });
    expect(stageView(state, T).label).toBe("准备收音");
  });

  it("truncated marks the round without moving it", () => {
    const state = run([ev(1, "playback_started"), ev(2, "truncated")]);
    expect(state.turn).toMatchObject({ phase: "playback_started", truncated: true });
  });

  it("stall: a listening press past 20 s + margin, a follow-up past its window, work past its limit", () => {
    const listening = run([ev(1, "listening")]).turn!;
    expect(isStalled(listening, T + PTT_LIMIT_MS + STALL_MARGIN_MS - 1)).toBe(false);
    expect(isStalled(listening, T + PTT_LIMIT_MS + STALL_MARGIN_MS + 1)).toBe(true);
    const followup = run([ev(1, "listening", { trigger: "followup", round: 2 })]).turn!;
    expect(isStalled(followup, T + FOLLOWUP_WINDOW_MS + STALL_MARGIN_MS + 1)).toBe(true);
    const thinking = run([ev(1, "transcribed")]).turn!;
    expect(isStalled(thinking, T + WORK_STALL_MS - 1)).toBe(false);
    expect(isStalled(thinking, T + WORK_STALL_MS + 1)).toBe(true);
    expect(isStalled(run([ev(1, "ended")]).turn, T + 10 * WORK_STALL_MS)).toBe(false);
  });

  it("stall confirmed gone: back to idle with 「没有收到后续状态」, then collapses", () => {
    const state = run([ev(1, "transcribed")]);
    const lost = applyStageQuery(state, null, { issuedAt: T + 50_000, receivedAt: T + 50_100, lost: true });
    expect(stageView(lost, T + 50_200)).toMatchObject({ stage: "lost", label: "没有收到后续状态", active: false, visible: true });
    expect(stageView(lost, T + 50_100 + NOTICE_LINGER_MS).visible).toBe(false);
    // An event that arrived after the query was sent is newer than its empty answer.
    const fresh = applyStageEvent(state, ev(2, "filler_started"), T + 50_050);
    expect(applyStageQuery(fresh, null, { issuedAt: T + 50_000, receivedAt: T + 50_100, lost: true }).turn?.phase).toBe("filler_started");
  });

  it("recover: GET /voice/turn restores the bar; older answers never replace newer state", () => {
    const snapshot = {
      voiceTurnId: "b2", chainId: "a1", round: 2, trigger: "followup", phase: "listening", phaseTs: T + 1_000,
      followupDeadline: T + 1_000 + FOLLOWUP_WINDOW_MS,
    };
    const restored = applyStageQuery(emptyStage(), snapshot, { issuedAt: T + 2_000, receivedAt: T + 2_000 });
    // Opened 2 s into the window: 4 s left, not a fresh 6 s from the query's arrival.
    expect(stageView(restored, T + 3_000)).toMatchObject({ stage: "followup", round: 2, remainingMs: FOLLOWUP_WINDOW_MS - 2_000 });
    // Events then continue from it.
    const next = applyStageEvent(restored, ev(30, "captured", { voice_turn_id: "b2", round: 2, trigger: "followup" }), T + 4_000);
    expect(stageView(next, T + 4_000).stage).toBe("recognizing");
    // The same answer arriving late never moves the bar back.
    expect(applyStageQuery(next, snapshot, { issuedAt: T + 3_500, receivedAt: T + 4_100 }).turn?.phase).toBe("captured");
    // The same position confirms the round is alive (re-arms the stall check).
    const confirmed = applyStageQuery(restored, snapshot, { issuedAt: T + 9_000, receivedAt: T + 9_000 });
    expect(confirmed.turn?.receivedAt).toBe(T + 9_000);
    // A lagging answer about the same round (earlier phase) still confirms it is alive, without moving it back.
    const lagging = applyStageQuery(next, snapshot, { issuedAt: T + 20_000, receivedAt: T + 20_000 });
    expect(lagging.turn).toMatchObject({ phase: "captured", receivedAt: T + 20_000 });
    // A finished round is not reopened by a snapshot of the same round.
    const ended = run([ev(40, "ended", { voice_turn_id: "b2", round: 2, trigger: "followup" })], T, restored);
    expect(applyStageQuery(ended, { ...snapshot, phase: "captured", phaseTs: T + 1_500 }, { issuedAt: T, receivedAt: T }).turn?.phase).toBe("ended");
    // An empty answer on load leaves an idle page idle.
    expect(applyStageQuery(emptyStage(), null, { issuedAt: T, receivedAt: T }).turn).toBeNull();
  });

  it("an unknown snapshot shape is not a round", () => {
    expect(dialogueHealth({ dialogue: { available: true, active: { phase: "listening" } } }).active).toBeNull();
  });
});

describe("rounds and timings", () => {
  it("collects rounds with their chat turn and final timings", () => {
    const rounds = voiceRounds([
      ev(1, "started"), ev(2, "listening"), ev(3, "transcribed", { chat_turn_id: 7 }),
      ev(4, "ended", { chat_turn_id: 7, reason: null, timings: { finished_ms: T + 900 } }),
      ev(5, "started", { voice_turn_id: "x", chain_id: "x" }), ev(6, "ended", { voice_turn_id: "x", chain_id: "x", reason: "silence", timings: {} }),
    ]);
    expect(rounds.get("a1")).toMatchObject({ chatTurnId: 7, startedTs: T + 100, final: { phase: "ended" } });
    expect(rounds.get("x")).toMatchObject({ chatTurnId: null, final: { reason: "silence" } });
  });

  it("reads timings relative to the press, with missing steps as null", () => {
    const view = timingView({
      capture_ended_ms: T + 2_000, recognition_elapsed_ms: 300, filler_started_ms: T + 2_500, first_sentence_ms: T + 3_100,
      synthesized_ms: [T + 3_400, T + 4_000], playback_started_ms: T + 3_600, finished_ms: T + 6_000,
    }, T);
    const row = (key: string) => view.rows.find((r) => r.key === key)!;
    expect(row("capture")).toMatchObject({ start: 0, end: 2_000, duration: 2_000 });
    expect(row("recognition")).toMatchObject({ start: 2_000, end: 2_300, duration: 300 });
    expect(row("filler")).toMatchObject({ start: 2_300, end: 2_500, duration: 200 });
    expect(row("first_sentence")).toMatchObject({ start: 2_300, end: 3_100, duration: 800 });
    expect(row("synthesis")).toMatchObject({ start: 3_100, end: 3_400, duration: 300 });
    expect(row("synthesis_2")).toMatchObject({ label: "第 2 句", start: 3_400, end: 4_000 });
    expect(row("playback")).toMatchObject({ start: 3_400, end: 3_600 });
    expect(row("finish")).toMatchObject({ start: 3_600, end: 6_000 });
    expect(view).toMatchObject({ originNote: "起止相对按下（服务收到按下的时刻）", total: 6_000, toAnswer: 1_600, toAnswerLabel: "松开到开口" });
  });

  it("missing steps (fixed command, no filler, no press event) show as null", () => {
    const view = timingView({ capture_ended_ms: T + 1_000, recognition_elapsed_ms: 200, finished_ms: T + 2_000, synthesized_ms: "bad" }, null);
    expect(view.originNote).toContain("收音结束");
    expect(view.rows.find((r) => r.key === "capture")).toMatchObject({ start: null, end: 0, duration: null });
    expect(view.rows.find((r) => r.key === "filler")).toMatchObject({ end: null, duration: null });
    expect(view.rows.find((r) => r.key === "synthesis")).toMatchObject({ start: null, end: null, duration: null });
    expect(view).toMatchObject({ total: 1_000, toAnswer: null });
    expect(timingView({}, null)).toMatchObject({ originNote: "—", total: null, toAnswer: null });
  });
});

describe("reasons", () => {
  const conflict = (code: string) => new ApiError("POST", "/voice/turn/start", 409, JSON.stringify({ code }));

  it("maps every contract code to a sentence and shows unknown codes as they are", () => {
    expect(voiceFailure(conflict("voice_dialogue_disabled")).text).toContain("语音对话未开启");
    expect(voiceFailure(conflict("voice_input_unavailable")).text).toContain("收音不可用");
    expect(voiceFailure(conflict("voicestudio_unavailable")).text).toContain("语音合成后端没有启动");
    expect(voiceFailure(conflict("microphone_permission_denied")).text).toContain("麦克风权限被拒绝");
    expect(voiceFailure(conflict("selftest_active")).text).toBe("正在做声学自检，稍后再试");
    expect(voiceFailure(conflict("chat_busy")).text).toBe("文字对话进行中，结束后才能说话");
    expect(voiceFailure(conflict("voice_busy")).text).toBe("语音对话进行中，结束后再发送");
    expect(voiceFailure(conflict("no_active_turn"))).toMatchObject({ code: "no_active_turn" });
    expect(voiceFailure(conflict("mystery_code"))).toEqual({ code: "mystery_code", text: "mystery_code" });
  });

  it("other shapes show status and text", () => {
    expect(voiceFailure(new ApiError("POST", "/voice/turn/start", 404, "Not Found"))).toEqual({ code: null, text: "返回 404：Not Found" });
    expect(voiceFailure(new ApiError("POST", "/voice/turn/start", null, "网络错误")).code).toBeNull();
  });

  it("health: disabled with the reason beside the control; the text conversation blocks too", () => {
    expect(pttBlock(dialogueHealth({ dialogue: { available: false, reason: "disabled", backend: "none", model: null, active: null } }), false))
      .toMatchObject({ code: "disabled", text: "语音对话未开启（服务配置 voice_llm 为 none）" });
    expect(pttBlock(dialogueHealth({ dialogue: { available: false, reason: "starting" } }), false)?.text).toContain("启动中");
    expect(pttBlock(dialogueHealth({ dialogue: { available: false, reason: "new_reason" } }), false)?.text).toBe("new_reason");
    expect(pttBlock(dialogueHealth({ dialogue: { available: false, reason: null } }), false)?.text).toBe("语音对话暂不可用");
    expect(pttBlock(dialogueHealth({}), false)?.text).toContain("旧版服务");
    expect(pttBlock(dialogueHealth({ dialogue: { available: true, reason: null } }), true)).toMatchObject({ code: "chat_busy" });
    expect(pttBlock(dialogueHealth({ dialogue: { available: true, reason: null } }), false)).toBeNull();
    expect(pttBlock(null, false)?.text).toBe("还没有读到服务状态");
  });
});

describe("hold-to-talk", () => {
  /** A fake service: records calls and lets the test answer each request when it wants. */
  function fake() {
    const calls: string[] = [];
    const answers: { kind: string; resolve: (id: string) => void; reject: (error: unknown) => void }[] = [];
    let inflight = 0;
    let maxInflight = 0;
    let clock = T;
    let next = 0;
    const send = (kind: "start" | "stop", id?: string) => {
      calls.push(kind === "start" ? "start" : `stop:${id ?? "-"}`);
      inflight += 1;
      maxInflight = Math.max(maxInflight, inflight);
      return new Promise<string | null>((resolve, reject) => {
        answers.push({
          kind,
          resolve: (value) => { inflight -= 1; resolve(value); },
          reject: (error) => { inflight -= 1; reject(error); },
        });
      });
    };
    const controller = new PttController(send, () => clock);
    const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
    return {
      calls, controller, tick, max: () => maxInflight,
      advance: (ms: number) => { clock += ms; },
      async answer(value?: string | Error) {
        await tick();
        const pending = answers.shift()!;
        if (value instanceof Error) pending.reject(value);
        else pending.resolve(value ?? `id${(next += 1)}`);
        await tick();
      },
    };
  }

  it("press then release: start, then stop with the start's id", async () => {
    const f = fake();
    expect(f.controller.press("mouse")).toBe(true);
    expect(f.controller.get()).toMatchObject({ pressed: true, turnId: null });
    await f.answer("p1");
    expect(f.controller.get().turnId).toBe("p1");
    f.advance(1_500);
    f.controller.release();
    expect(f.controller.get().pressed).toBe(false);
    await f.answer("p1");
    expect(f.calls).toEqual(["start", "stop:p1"]);
    expect(f.controller.get().hintAt).toBeNull();
  });

  it("key repeat and a second pointer are ignored while held", async () => {
    const f = fake();
    f.controller.press("keyboard");
    expect(f.controller.press("keyboard")).toBe(false);
    expect(f.controller.press("touch")).toBe(false);
    await f.answer();
    f.controller.release();
    f.controller.release();
    await f.answer();
    expect(f.calls).toEqual(["start", "stop:id1"]);
  });

  it("released before start answered: the stop follows the start, in order, never concurrent", async () => {
    const f = fake();
    f.controller.press("touch");
    f.advance(100);
    f.controller.release();
    await f.tick();
    expect(f.calls).toEqual(["start"]);
    await f.answer("p9");
    expect(f.calls).toEqual(["start", "stop:p9"]);
    await f.answer("p9");
    expect(f.max()).toBe(1);
    // Very short: the hint shows, not an error.
    expect(f.controller.get()).toMatchObject({ error: null, hintAt: T + 100 });
  });

  it("rapid presses queue: start, stop, start, stop — one request at a time", async () => {
    const f = fake();
    f.controller.press("mouse");
    f.controller.release();
    f.controller.press("mouse");
    f.controller.release();
    for (let i = 0; i < 4; i += 1) await f.answer(`p${Math.floor(i / 2)}`);
    expect(f.calls).toEqual(["start", "stop:p0", "start", "stop:p1"]);
    expect(f.max()).toBe(1);
  });

  it("start refused: no stop, the reason shows where the control is", async () => {
    const f = fake();
    f.controller.press("mouse");
    await f.answer(new ApiError("POST", "/voice/turn/start", 409, JSON.stringify({ code: "voicestudio_unavailable" })));
    expect(f.controller.get()).toMatchObject({ pressed: false, error: { code: "voicestudio_unavailable" } });
    f.controller.release();
    await f.tick();
    expect(f.calls).toEqual(["start"]);
  });

  it("start without an answer (network): a stop without id still ends whatever the service may have opened", async () => {
    const f = fake();
    f.controller.press("mouse");
    await f.answer(new ApiError("POST", "/voice/turn/start", null, "timeout"));
    f.controller.release();
    await f.answer("x");
    expect(f.calls).toEqual(["start", "stop:-"]);
  });

  it("stop answered no_active_turn (the service ended at 20 s) is harmless", async () => {
    const f = fake();
    f.controller.press("pen");
    await f.answer("p1");
    f.advance(PTT_LIMIT_MS + 2_000);
    f.controller.release();
    await f.answer(new ApiError("POST", "/voice/turn/stop", 409, JSON.stringify({ code: "no_active_turn" })));
    expect(f.controller.get().error).toBeNull();
    expect(f.calls).toEqual(["start", "stop:p1"]);
  });

  it("interrupt: a press during a round is a new start flagged as interrupting", async () => {
    const f = fake();
    f.controller.press("mouse", true);
    expect(f.controller.get().interrupting).toBe(true);
    await f.answer("n1");
    f.controller.release();
    await f.answer("n1");
    expect(f.calls).toEqual(["start", "stop:n1"]);
  });
});

// ---------------------------------------------------------------------------------------------------------------
// Second round: release paths, phase-driven press display, countdown, trigger copy, cloud fields, subtitles, wake

import {
  ClockOffset, WakeSwitch, bindPageReleases, followupRemaining, joinSegments, latestWake, listeningSince, pressPhase,
  cloudShare, micPlace, roundRecord, spendLevel, timingView as timings, formatCloudAmount, wakeHealth, wakeReasonText, withOffset,
  type ReleaseCause,
} from "./voiceDialogue";

describe("every way a press ends sends a stop", () => {
  class Doc extends EventTarget { visibilityState = "visible"; }
  const pressAndAnswer = async (c: PttController) => {
    c.press("keyboard");
    await new Promise((r) => setTimeout(r, 0));
  };

  it("page events: window blur, hidden page, hash change, back/forward, pagehide (keepalive)", async () => {
    const causes: [string, (win: EventTarget, doc: Doc) => void, ReleaseCause][] = [
      ["blur", (w) => w.dispatchEvent(new Event("blur")), "window-blur"],
      ["hidden", (_, d) => { d.visibilityState = "hidden"; d.dispatchEvent(new Event("visibilitychange")); }, "hidden"],
      ["hashchange", (w) => w.dispatchEvent(new Event("hashchange")), "route"],
      ["popstate", (w) => w.dispatchEvent(new Event("popstate")), "route"],
      ["pagehide", (w) => w.dispatchEvent(new Event("pagehide")), "pagehide"],
    ];
    for (const [name, fire, cause] of causes) {
      const calls: string[] = [];
      const urgent: (string | undefined)[] = [];
      const c = new PttController(async (kind, id) => { calls.push(kind === "start" ? "start" : `stop:${id}`); return "p1"; }, Date.now,
        (id) => urgent.push(id));
      const win = new EventTarget();
      const doc = new Doc();
      const unbind = bindPageReleases(win, doc, (why) => c.release(why));
      await pressAndAnswer(c);
      fire(win, doc);
      await c.settled();
      expect(c.causes, name).toEqual([cause]);
      if (cause === "pagehide") {
        expect(urgent, name).toEqual(["p1"]);
        expect(calls, name).toEqual(["start"]);
      } else {
        expect(calls, name).toEqual(["start", "stop:p1"]);
      }
      unbind();
      // After unbinding nothing reacts any more.
      c.press("keyboard");
      win.dispatchEvent(new Event("hashchange"));
      expect(c.get().pressed).toBe(true);
    }
  });

  it("control causes all go through the same path and stop once", async () => {
    for (const cause of ["pointerup", "pointercancel", "lostpointercapture", "blur", "escape", "keyup", "drawer-closed", "disabled", "unmount"] as ReleaseCause[]) {
      const calls: string[] = [];
      const c = new PttController(async (kind, id) => { calls.push(kind === "start" ? "start" : `stop:${id}`); return "p1"; });
      await pressAndAnswer(c);
      c.release(cause);
      c.release("unmount");
      await c.settled();
      expect(calls, cause).toEqual(["start", "stop:p1"]);
    }
  });

  it("pagehide before start answered: keepalive stop without id", () => {
    const urgent: (string | undefined)[] = [];
    const c = new PttController(() => new Promise(() => undefined), Date.now, (id) => urgent.push(id));
    c.press("mouse");
    c.release("pagehide");
    expect(urgent).toEqual([undefined]);
  });
});

describe("press display follows the service's phase", () => {
  const vtev = (seq: number, phase: string, ts: number) => ev(seq, phase, { voice_turn_id: "p1", chain_id: "p1" }, ts);

  it("preparing until listening, listening, then captured; timer from the service's listening start", () => {
    let state = emptyStage();
    expect(pressPhase(state, null)).toBe("waiting");
    state = applyStageEvent(state, vtev(1, "started", T), T + 40);
    expect(pressPhase(state, "p1")).toBe("preparing");
    // The board finishes its clip first: listening 5 s later.
    state = withOffset(applyStageEvent(state, vtev(2, "listening", T + 5_000), T + 5_040), 40);
    expect(pressPhase(state, "p1")).toBe("listening");
    expect(listeningSince(state.turn, state.offset)).toBe(T + 5_040);
    state = applyStageEvent(state, vtev(3, "captured", T + 25_000), T + 25_040);
    expect(pressPhase(state, "p1")).toBe("captured");
    // Another round on the stage is not this press.
    expect(pressPhase(state, "other")).toBe("preparing");
  });

  it("status-bar stage: started is 准备收音 (no 在听 before listening)", () => {
    expect(stageView(run([vtev(1, "started", T)]), T).stage).toBe("preparing");
    expect(stageView(run([vtev(1, "started", T), vtev(2, "listening", T + 10)]), T).stage).toBe("listening");
  });
});

describe("follow-up countdown from the deadline", () => {
  it("page opened 3 s into the window: 3 s left, with or without a clock offset", () => {
    const start = T;
    const snapshot = { voiceTurnId: "f", chainId: "c", round: 2, trigger: "followup", phase: "listening", phaseTs: start, followupDeadline: start + 6_000 };
    // Page clock 800 ms ahead of the service.
    const skew = 800;
    const opened = start + 3_000 + skew;
    let state = applyStageQuery(emptyStage(), snapshot, { issuedAt: opened, receivedAt: opened });
    // Without an offset the page clock is used and the result is clamped to the window.
    expect(followupRemaining(state.turn!, opened, null)).toBe(6_000 - 3_000 - skew);
    state = withOffset(state, skew + 20);
    expect(Math.abs(followupRemaining(state.turn!, opened, state.offset)! - 3_000)).toBeLessThanOrEqual(300);
    // Never more than the window, never below zero.
    expect(followupRemaining(state.turn!, start - 50_000, null)).toBe(6_000);
    expect(followupRemaining(state.turn!, start + 60_000, state.offset)).toBe(0);
  });

  it("ClockOffset keeps the smallest delay", () => {
    const clock = new ClockOffset(3);
    expect(clock.value).toBeNull();
    clock.add(1_000, 1_250);
    clock.add(2_000, 2_030);
    clock.add(3_000, 3_400);
    expect(clock.value).toBe(30);
  });
});

describe("timing copy by trigger, cloud rows and cost", () => {
  const t = { capture_ended_ms: T + 2_000, playback_started_ms: T + 3_000, finished_ms: T + 5_000 };
  it("ptt, followup, wake and anything else", () => {
    expect(timings(t, T, "ptt")).toMatchObject({ toAnswerLabel: "松开到开口", originNote: "起止相对按下（服务收到按下的时刻）" });
    expect(timings(t, T, "ptt").rows[0].span).toBe("按下 → 收音结束");
    const followup = timings(t, T, "followup");
    expect(followup).toMatchObject({ toAnswerLabel: "收音结束到开口", originNote: "起止相对接话窗口开始", toAnswer: 1_000 });
    expect(followup.rows[0].span).toBe("接话窗口开始 → 收音结束");
    expect(timings(t, T, "wake").rows[0].span).toBe("唤醒 → 收音结束");
    expect(timings(t, T, "mystery").rows[0].span).toBe("开始收音 → 收音结束");
    expect(timings(t, T, "mystery").originNote).toBe("起止相对开始收音");
  });

  it("OpenAI rounds get their own rows; the cost is carried", () => {
    const view = timings({
      capture_ended_ms: T + 1_000, connecting_ms: T + 1_010, submitted_ms: T + 1_400, transcribed_ms: T + 2_500, first_audio_ms: T + 2_000,
      playback_started_ms: T + 2_100, response_audio_done_ms: T + 3_000, finished_ms: T + 6_000,
    }, T, "ptt", 0.0123);
    const row = (key: string) => view.rows.find((r) => r.key === key)!;
    expect(row("connect")).toMatchObject({ start: 1_010, end: 1_400, duration: 390 });
    expect(row("first_audio")).toMatchObject({ duration: 600 });
    expect(row("transcript")).toMatchObject({ duration: 1_100 });
    expect(row("filler")).toMatchObject({ end: null, duration: null });
    expect(view.estimatedUsd).toBe(0.0123);
    expect(formatCloudAmount(0.0123, 4)).toBe("$0.0123");
    expect(formatCloudAmount(null)).toBe("—");
    // Not connecting (already connected): the connect row stays empty.
    expect(timings({ capture_ended_ms: T, submitted_ms: T + 5, finished_ms: T + 9 }, null).rows.find((r) => r.key === "connect")!.duration).toBeNull();
  });
});

describe("cloud health fields and reasons", () => {
  const cloud = (extra: Record<string, unknown> = {}) => dialogueHealth({ dialogue: {
    available: true, reason: null, backend: "openai_realtime", provider: "openai", cloud_audio: true,
    cloud_today_estimated_usd: 0.4, cloud_daily_usd_cap: 2, ...extra,
  } });
  it("reads provider, cloud_audio, spend and cap", () => {
    expect(cloud()).toMatchObject({ provider: "openai", cloudAudio: true, todayUsd: 0.4, capUsd: 2 });
    expect(spendLevel(cloud())).toBe("ok");
    expect(spendLevel(cloud({ cloud_today_estimated_usd: 1.7 }))).toBe("near");
    expect(spendLevel(cloud({ cloud_today_estimated_usd: 2 }))).toBe("reached");
    expect(spendLevel(cloud({ cloud_today_estimated_usd: null }))).toBe("unknown");
    expect(dialogueHealth({ dialogue: { available: true, provider: "local", cloud_audio: false } })).toMatchObject({ cloudAudio: false, todayUsd: null });
  });
  it("new reasons and their tone; off by configuration is neutral", () => {
    const block = (reason: string) => pttBlock(dialogueHealth({ dialogue: { available: false, reason } }), false)!;
    expect(block("cloud_cap_reached")).toMatchObject({ text: "今天的云端对话估算花费已到上限，明天恢复", tone: "bad" });
    expect(block("openai_key_missing")).toMatchObject({ tone: "bad" });
    expect(block("openai_key_missing").text).not.toMatch(/sk-/);
    expect(block("disabled").tone).toBe("muted");
    expect(block("starting").tone).toBe("muted");
    expect(block("voicestudio_unavailable").tone).toBe("bad");
  });
  it("connecting stage, tool marks and a late OpenAI transcript", () => {
    let state = run([ev(1, "started"), ev(2, "listening"), ev(3, "captured"), ev(4, "connecting")]);
    expect(stageView(state, T, { cloud: true })).toMatchObject({ stage: "connecting", label: "连接中" });
    state = run([ev(5, "submitted"), ev(6, "first_audio"), ev(7, "tool_called", { tool: "today_sessions" }), ev(8, "transcribed", { text: "hi" })], T, state);
    expect(state.turn?.phase).toBe("first_audio");
    expect(stageView(state, T, { cloud: true }).detail).toContain("today_sessions");
    state = run([ev(9, "playback_started", { text: "Sure." }), ev(10, "response_audio_done")], T, state);
    expect(stageView(state, T, { cloud: true }).stage).toBe("answering");
    expect(stageView(run([ev(1, "captured")]), T, { cloud: true }).label).toBe("提交中");
  });
});

describe("subtitles and stored timings", () => {
  it("transcript and played segments per round; segments join without breaking words", () => {
    const rounds = voiceRounds([
      ev(1, "started"), ev(2, "listening"), ev(3, "captured"),
      ev(4, "transcribed", { chat_turn_id: 5, text: "What next?" }),
      ev(5, "playback_started", { chat_turn_id: 5, text: "Finish the problems." }),
      ev(6, "playback_started", { chat_turn_id: 5, text: "Then rest." }),
      ev(7, "playback_started", { chat_turn_id: 5, text: "" }),
    ]);
    const round = rounds.get("a1")!;
    expect(round).toMatchObject({ captured: true, transcript: "What next?", segments: ["Finish the problems.", "Then rest."] });
    expect(joinSegments(round.segments)).toBe("Finish the problems. Then rest.");
    // OpenAI deltas carry their own spacing; a delta in mid-sentence is joined as is.
    expect(joinSegments(["Finish the", " two problems", " first."])).toBe("Finish the two problems first.");
    expect(joinSegments(["你好。", "再见。"])).toBe("你好。 再见。".replace(" ", " "));
  });

  it("history first, live events as fallback", () => {
    const live = voiceRounds([ev(1, "started"), ev(2, "ended", { reason: null, timings: { finished_ms: T + 9 }, estimated_usd: 0.5 })]).get("a1")!;
    const stored = roundRecord({ voice_turn_id: "a1", trigger: "followup", timings: { finished_ms: T + 99 }, reason: "x", estimated_usd: 0.01 }, live);
    expect(stored).toMatchObject({ fromHistory: true, trigger: "followup", reason: "x", estimatedUsd: 0.01, timings: { finished_ms: T + 99 } });
    expect(roundRecord({ reply: "old record" }, live)).toMatchObject({ fromHistory: false, estimatedUsd: 0.5 });
    // After a reload: history only, no live origin.
    expect(roundRecord({ trigger: "ptt", timings: { capture_ended_ms: T }, estimated_usd: null }, null)).toMatchObject({ originTs: null, fromHistory: true });
    expect(roundRecord({ reply: "old" }, null)).toBeNull();
  });
});

describe("wake word", () => {
  it("reads /health.voice.wake and the latest voice_wake event", () => {
    expect(wakeHealth({}).known).toBe(false);
    const listening = wakeHealth({ wake: { enabled: true, state: "listening", reason: null, phrase: "hey minion", today_count: 2 } });
    expect(listening).toMatchObject({ known: true, standby: true, paused: false, available: true, phrase: "Hey Minion", todayCount: 2 });
    expect(wakeHealth({ wake: { enabled: false, state: "paused", reason: "disabled" } })).toMatchObject({ standby: false, paused: false, enabled: false });
    expect(wakeHealth({ wake: { enabled: true, state: "paused", reason: "playback_active" } })).toMatchObject({ paused: true, standby: false });
    expect(wakeHealth({ wake: { enabled: true, state: "unavailable", reason: "wake_model_missing" } })).toMatchObject({ available: false, standby: false });
    expect(wakeReasonText("cooldown")).toBe("刚结束一轮对话，稍后恢复");
    expect(wakeReasonText("voice_dialogue_disabled")).toContain("语音对话未开启");
    expect(wakeReasonText("brand_new")).toBe("brand_new");
    const wakeEvent = (seq: number, data: Record<string, unknown>): StreamEvent => ({ seq, ts_ms: T + seq, kind: "voice_wake", turn_id: null, data });
    expect(latestWake([wakeEvent(1, { voice_turn_id: "w", phrase: "hey minion", today_count: 3 })]))
      .toMatchObject({ kind: "detected", text: "检测到唤醒词「Hey Minion」", todayCount: 3 });
    expect(latestWake([wakeEvent(2, { phase: "brand_new" })])?.text).toBe("brand_new");
    expect(latestWake([])).toBeNull();
  });

  it("what goes to OpenAI and where the microphone is", () => {
    expect(cloudShare({ provider: "openai", cloudAudio: true })).toBe("audio");
    expect(cloudShare({ provider: "openai", cloudAudio: false })).toBe("text");
    expect(cloudShare({ provider: "local", cloudAudio: false })).toBeNull();
    expect(cloudShare(null)).toBeNull();
    expect(micPlace({ input: "board" })).toBe("board");
    expect(micPlace({ input: "mac" })).toBe("local");
  });

  it("wake rounds: timings copy and the chime row", () => {
    const view = timings({ wake_chime_started_ms: T + 100, wake_chime_finished_ms: T + 260, capture_ended_ms: T + 3_000, finished_ms: T + 5_000 }, T, "wake");
    expect(view.rows[0].span).toBe("唤醒 → 收音结束");
    expect(view.rows.find((r) => r.key === "chime")).toMatchObject({ start: 100, end: 260, duration: 160 });
  });

  it("switch: one request at a time, the answer shows, failures say why and change nothing", async () => {
    let answer: (value: unknown) => void = () => undefined;
    let fail: (error: unknown) => void = () => undefined;
    const sent: boolean[] = [];
    let clock = T;
    const sw = new WakeSwitch((enabled) => { sent.push(enabled); return new Promise((res, rej) => { answer = res; fail = rej; }); }, () => clock);
    const first = sw.toggle(true);
    expect(sw.get()).toMatchObject({ pending: true, confirmed: null });
    void sw.toggle(false);
    expect(sent).toEqual([true]);
    answer({ enabled: true, state: "listening", reason: null, phrase: "hey minion", today_count: 0 });
    await first;
    expect(sw.get()).toMatchObject({ pending: false, confirmed: { standby: true } });
    // A health within 1.5 s may predate the change; a later one replaces the answer.
    sw.settle();
    expect(sw.get().confirmed).not.toBeNull();
    clock += 2_000;
    sw.settle();
    expect(sw.get().confirmed).toBeNull();
    const second = sw.toggle(false);
    fail(new ApiError("POST", "/voice/wake", 409, JSON.stringify({ code: "voice_input_unavailable" })));
    await second;
    expect(sw.get()).toMatchObject({ pending: false, confirmed: null, error: { code: "voice_input_unavailable", text: "收音不可用" } });
  });
});

// ---------------------------------------------------------------------------------------------------------------
// Final round: started_ms, cloud increments, wake 409, board microphone and camera telemetry

import { voiceHealthView } from "./voice";
import { adaptCamera } from "./devices";

describe("started_ms is the origin, live and after a reload", () => {
  const timingsWithStart = { started_ms: T, capture_ended_ms: T + 2_000, playback_started_ms: T + 3_000, finished_ms: T + 6_000 };
  it("same total and a capture row before and after a reload", () => {
    const live = voiceRounds([
      ev(1, "started", {}, T + 40), ev(2, "ended", { reason: null, timings: timingsWithStart }, T + 6_000),
    ]).get("a1")!;
    const before = roundRecord(null, live)!;
    const after = roundRecord({ trigger: "ptt", timings: timingsWithStart, reason: null, estimated_usd: null }, null)!;
    const viewBefore = timings(before.timings, before.originTs, before.trigger);
    const viewAfter = timings(after.timings, after.originTs, after.trigger);
    expect(viewBefore.total).toBe(6_000);
    expect(viewAfter.total).toBe(6_000);
    expect(viewAfter.rows[0]).toMatchObject({ start: 0, end: 2_000, duration: 2_000 });
    expect(viewAfter.originNote).toBe("起止相对按下（服务收到按下的时刻）");
  });
  it("older records without started_ms keep the fallback", () => {
    const old = roundRecord({ trigger: "ptt", timings: { capture_ended_ms: T, finished_ms: T + 1_000 } }, null)!;
    const view = timings(old.timings, old.originTs, old.trigger);
    expect(view.rows[0]).toMatchObject({ start: null, duration: null });
    expect(view.originNote).toContain("收音结束");
  });
});

describe("reply increments by mode", () => {
  it("OpenAI increments are concatenated as they are; local sentences get a space", () => {
    expect(joinSegments(["Sure. What", " is the derivative", " of x squared?"], true)).toBe("Sure. What is the derivative of x squared?");
    // A cloud boundary right after punctuation keeps the service's whitespace, nothing is added.
    expect(joinSegments(["Dr.", "Smith said hi."], true)).toBe("Dr.Smith said hi.");
    expect(joinSegments(["Finish the problems.", "Then rest."], false)).toBe("Finish the problems. Then rest.");
  });
});

describe("wake switch failures", () => {
  it("409 codes have Chinese text; unknown codes as they are; success uses the answer", async () => {
    for (const [code, text] of [["wake_unavailable", "唤醒所需的依赖或语音对话不可用"], ["voice_input_unavailable", "收音不可用"], ["brand_new", "brand_new"]]) {
      const sw = new WakeSwitch(async () => { throw new ApiError("POST", "/voice/wake", 409, JSON.stringify({ code })); });
      await sw.toggle(true);
      expect(sw.get().error).toEqual({ code, text });
      expect(sw.get().confirmed).toBeNull();
    }
    const ok = new WakeSwitch(async () => ({ enabled: true, state: "listening", reason: null, phrase: "hey minion", today_count: 1 }));
    await ok.toggle(true);
    expect(ok.get().confirmed).toMatchObject({ standby: true, todayCount: 1 });
    expect(wakeReasonText("wake_recognizer_unavailable")).toContain("Parakeet");
  });
});

describe("board microphone and camera telemetry", () => {
  it("health: board input shows the board microphone connection, board faults on that row", () => {
    const view = voiceHealthView({ input: "board", input_reason: null, board_mic_connected: true, microphone_permission: "unavailable", playback_enabled: false })!;
    expect(view.rows.find((r) => r.key === "input")?.text).toBe("摄像头板麦克风（board）");
    expect(view.rows.find((r) => r.key === "mic")).toMatchObject({ label: "摄像头板麦克风", ready: true, text: "已连接" });
    const offline = voiceHealthView({ input: "board", input_reason: "board_mic_offline", board_mic_connected: false, playback_enabled: false })!;
    expect(offline.rows.find((r) => r.key === "mic")).toMatchObject({ ready: false, text: "不可用", reason: "连不上摄像头板麦克风" });
    expect(offline.status).toMatchObject({ tone: "bad" });
  });
  it("device row camera object", () => {
    expect(adaptCamera(null)).toBeNull();
    expect(adaptCamera({ mic_ok: true, mic_sample_rate: 16000, chip_temp_c: 41.5, reset_reason: "power_on" }))
      .toMatchObject({ micOk: true, micSampleRate: 16000, chipTempC: 41.5, resetReason: "power_on", audioPort: null, micHasListener: null });
  });
});
