import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import type { StreamEvent } from "../api/types";
import {
  FOCUS_NOTE, PANEL_HOLD_MS, ageOf, ageText, applyHealth, applyPanelResult, applyStreamEvents, changeText,
  HINT_FRESH_MS, emptyInteraction, focusOmits, freshChange, hintText, runModeText, type InteractionState,
} from "./interactionMode";
import { ModeMarkerView, ModeStatus, TapLine } from "../sections/InteractionMode";
import { DecisionDetail } from "../sections/DecisionDetail";
import { ModeMark } from "../sections/Decisions";

const T = 1_800_000_000_000;
const change = (seq: number, mode: string, source: string, ts = T + seq * 1000): StreamEvent => ({
  seq, ts_ms: ts, kind: "interaction_mode_changed", turn_id: null, data: { interaction_mode: mode, source },
});
const other = (seq: number, ts: number): StreamEvent => ({ seq, ts_ms: ts, kind: "state", turn_id: null, data: {} });
const ready = (mode = "focus", seq = 10): InteractionState => applyHealth(emptyInteraction(), { interaction_mode: mode, latest_event_seq: seq }, 0);

describe("interaction mode from /health", () => {
  it("reads the current mode and ignores an answer older than a change already applied", () => {
    let state = ready("focus", 10);
    expect(state.mode).toBe("focus");
    state = applyStreamEvents(state, [change(11, "buddy", "tap")], 100);
    expect(state.mode).toBe("buddy");
    // A poll that left before the event (latest_event_seq 10) must not switch it back.
    expect(applyHealth(state, { interaction_mode: "focus", latest_event_seq: 10 }, 200).mode).toBe("buddy");
    expect(applyHealth(state, { interaction_mode: "focus", latest_event_seq: 12 }, 200).mode).toBe("focus");
  });

  it("marks a service without the field as unsupported, and drops unknown values", () => {
    const state = applyHealth(emptyInteraction(), { latest_event_seq: 3 }, 0);
    expect(state).toMatchObject({ mode: null, unsupported: true });
    expect(applyHealth(emptyInteraction(), { interaction_mode: "live", latest_event_seq: 3 }, 0).mode).toBeNull();
  });
});

describe("interaction_mode_changed over SSE", () => {
  it("switches at once and names the source: tap, voice, panel", () => {
    let state = applyStreamEvents(ready(), [change(11, "buddy", "tap")], 500);
    expect(state.mode).toBe("buddy");
    expect(state.last).toMatchObject({ seq: 11, mode: "buddy", source: "tap", tsMs: T + 11_000, ageAtReceipt: 0, receivedAt: 500 });
    expect(changeText(state.last!)).toBe("拍了两下，切到陪伴");
    state = applyStreamEvents(state, [change(12, "focus", "voice")], 900);
    expect(changeText(state.last!)).toBe("语音切到专注");
    state = applyStreamEvents(state, [change(13, "buddy", "panel")], 900);
    expect(changeText(state.last!)).toBe("面板切到陪伴");
    // A mode change alone is not a tap: taps come only from `tap` events.
    expect(state.taps).toEqual([]);
  });

  it("dates a replayed change by the service clock, then counts on the page's own clock", () => {
    // Delivered after a reconnect: the change happened 7 s (service time) before the newest event in the page.
    const state = applyStreamEvents(ready(), [change(11, "buddy", "tap", T), other(12, T + 7_000)], 1_000);
    expect(state.last?.ageAtReceipt).toBe(7_000);
    expect(ageOf(state.last!, 4_000)).toBe(10_000);
    expect(ageText(ageOf(state.last!, 4_000)!)).toBe("10 秒前");
    expect(ageText(400)).toBe("刚刚");
  });

  it("ignores a page replayed twice and malformed events", () => {
    const once = applyStreamEvents(ready(), [change(11, "buddy", "tap")], 0);
    expect(applyStreamEvents(once, [change(11, "buddy", "tap")], 50)).toBe(once);
    const broken = { ...change(12, "sleep", "tap") };
    expect(applyStreamEvents(once, [broken], 60)).toBe(once);
    // An unknown source still switches the mode; it is just not named.
    const unnamed = applyStreamEvents(once, [change(13, "focus", "remote")], 70);
    expect(unnamed.mode).toBe("focus");
    expect(changeText(unnamed.last!)).toBe("切到专注");
  });

  it("records a change that /health already reflected, without moving the mode", () => {
    const fresh = applyHealth(emptyInteraction(), { interaction_mode: "focus", latest_event_seq: 20 }, 0);
    const state = applyStreamEvents(fresh, [change(15, "buddy", "tap"), change(18, "focus", "tap")], 10);
    expect(state.mode).toBe("focus");
    expect(state.last?.seq).toBe(18);
  });
});

describe("the panel's own switch, from a service without seq in the answer", () => {
  const legacy = (mode: "focus" | "buddy") => ({ mode, changed: null, seq: null });
  it("shows the answer at once and holds against an older poll until its event arrives", () => {
    let state = applyPanelResult(ready("focus", 10), legacy("buddy"), 10, 1_000);
    expect(state.mode).toBe("buddy");
    expect(state.last).toMatchObject({ source: "panel", tsMs: null });
    // A poll answered with the old mode, but its event cursor already passed (other events), within the hold.
    expect(applyHealth(state, { interaction_mode: "focus", latest_event_seq: 11 }, 2_000).mode).toBe("buddy");
    // After the hold, the service's answer wins: the page does not keep a mode the service does not have.
    expect(applyHealth(state, { interaction_mode: "focus", latest_event_seq: 11 }, 1_000 + PANEL_HOLD_MS).mode).toBe("focus");
    // Its event then carries the service time and ends the hold.
    state = applyStreamEvents(state, [change(12, "buddy", "panel")], 1_100);
    expect(state.last).toMatchObject({ seq: 12, source: "panel", tsMs: T + 12_000 });
    expect(state.holdUntil).toBeNull();
  });

  it("is not a switch when the mode was already set (the service publishes nothing)", () => {
    const state = ready("buddy");
    expect(applyPanelResult(state, legacy("buddy"), 10, 0)).toBe(state);
  });

  it("keeps a newer switch when a panel answer arrives after it", () => {
    const state = applyStreamEvents(ready(), [change(11, "buddy", "panel"), change(12, "focus", "voice")], 1_000);
    expect(applyPanelResult(state, legacy("buddy"), 10, 1_500)).toBe(state);
    expect(state.last).toMatchObject({ mode: "focus", source: "voice" });
  });

  it("adds the service time to a confirmed panel switch without restarting its hint", () => {
    const panel = applyPanelResult(ready(), legacy("buddy"), 10, 1_000);
    const confirmed = applyStreamEvents(panel, [change(11, "buddy", "panel")], 2_500);
    expect(confirmed.last).toMatchObject({ seq: 11, tsMs: T + 11_000, receivedAt: 2_500, shownAt: 1_000 });
    const voice = applyStreamEvents(confirmed, [change(12, "focus", "voice")], 3_000);
    expect(voice.last).toMatchObject({ seq: 12, shownAt: 3_000 });
  });
});

describe("the switch's status line", () => {
  const base = { pending: null, failure: null, change: null, loading: false, unavailable: false, current: "focus" as const };
  it("says what is happening: in progress, failed, the last switch, or nothing yet", () => {
    expect(renderToStaticMarkup(<ModeStatus {...base} pending="buddy" />)).toContain("正在切到陪伴");
    const failed = renderToStaticMarkup(<ModeStatus {...base} failure={{ target: "buddy", text: "POST /interaction-mode 返回 503：down" }} />);
    expect(failed).toContain("没切到陪伴，仍是专注");
    expect(failed).toContain("text-bad");
    expect(renderToStaticMarkup(<ModeStatus {...base} />)).toContain("服务还没有记录过切换");
    expect(renderToStaticMarkup(<ModeStatus {...base} unavailable />)).toContain("服务没有提供交互模式");
    const last = applyStreamEvents(ready(), [change(11, "buddy", "tap")], 0).last;
    const html = renderToStaticMarkup(<ModeStatus {...base} current="buddy" change={last} />);
    expect(html).toContain("拍了两下，切到陪伴");
    expect(html).toContain("<time");
  });
});

describe("taps under the accelerometer", () => {
  it("keeps its line when empty", () => {
    expect(renderToStaticMarkup(<TapLine taps={[]} />)).toContain("单击玩偶开始或结束对话，双击切换专注和陪伴");
  });
});

describe("the mode in decisions", () => {
  const decision = {
    decision_id: "d1", session_id: "s1", ts_ms: T, mode: "live", candidate: "entered_pause", action: "suggest_break",
    variant: "short_rest", reason: "已连续学习 30 分钟", emitted: true, interaction_mode: "focus",
  };

  it("marks each row with the mode it was made in, and nothing for older records", () => {
    expect(renderToStaticMarkup(<ModeMark mode="focus" />)).toContain("专注");
    expect(renderToStaticMarkup(<ModeMark mode="buddy" />)).toContain("陪伴");
    expect(renderToStaticMarkup(<ModeMark mode={null} />)).toBe("");
  });

  it("an older focus reminder without output fields keeps the general note in the detail", () => {
    const html = renderToStaticMarkup(<DecisionDetail decision={decision} />);
    expect(html).toContain("交互模式");
    expect(html).toContain(FOCUS_NOTE);
    expect(html).toContain("早于通道明细");
    expect(focusOmits({ ...decision, action: "silent" })).toBe(false);
    expect(focusOmits({ ...decision, mode: "baseline" })).toBe(false);
  });

  it("leaves the note out for buddy, quiet, shadow and older decisions", () => {
    expect(renderToStaticMarkup(<DecisionDetail decision={{ ...decision, interaction_mode: "buddy" }} />)).not.toContain(FOCUS_NOTE);
    const old = renderToStaticMarkup(<DecisionDetail decision={{ ...decision, interaction_mode: null }} />);
    expect(old).not.toContain(FOCUS_NOTE);
    expect(old).toContain("未记录");
  });
});

describe("the mode marker in the status bar", () => {
  it("shows the current mode with its icon, and the last switch only in its label", () => {
    const html = renderToStaticMarkup(<ModeMarkerView mode="focus" hint={null} last={null} />);
    expect(html).toContain("imode-flag-focus");
    expect(html).toContain("<svg");
    expect(html).toContain(">专注<");
    expect(html).not.toContain("imode-hint");
  });

  it("drops a hint with the source and service time for a fresh switch", () => {
    const last = applyStreamEvents(ready(), [change(11, "buddy", "tap")], 0).last!;
    const html = renderToStaticMarkup(<ModeMarkerView mode="buddy" hint={last} last={last} />);
    expect(html).toContain(">陪伴<");
    expect(html).toContain("imode-hint");
    expect(html).toContain("拍了两下");
    expect(html).toContain(`dateTime="${new Date(T + 11_000).toISOString()}"`);
    expect(html).toContain("最近一次：拍了两下，切到陪伴");
  });

  it("announces only recent switches; a replayed old one changes the word without a hint", () => {
    const fresh = applyStreamEvents(ready(), [change(11, "buddy", "voice")], 1_000).last!;
    expect(freshChange(fresh, 2_000)).toBe(true);
    expect(freshChange(fresh, 1_000 + HINT_FRESH_MS)).toBe(false);
    expect(freshChange(null, 0)).toBe(false);
    expect(hintText(fresh)).toBe("语音切到陪伴");
  });
});

describe("run mode and interaction mode in a decision", () => {
  it("labels the service's mode 「运行模式」 in words, apart from 「交互模式」", () => {
    expect(runModeText("live")).toBe("正常提醒");
    expect(runModeText("baseline")).toContain("影子模式");
    expect(runModeText("other")).toBe("未知运行模式");
    expect(runModeText(undefined)).toBeNull();
    const html = renderToStaticMarkup(<DecisionDetail decision={{
      decision_id: "d1", mode: "baseline", interaction_mode: "buddy", action: "suggest_break",
    }} />);
    expect(html).toContain("<dt>运行模式</dt>");
    expect(html).toContain("影子模式");
    expect(html).toContain("<dt>交互模式</dt>");
    expect(html).not.toContain("<dt>mode</dt>");
  });
});
