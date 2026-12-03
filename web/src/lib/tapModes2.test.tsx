import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import type { StreamEvent } from "../api/types";
import {
  FOCUS_NOTE, TAP_KEEP, applyHealth, applyPanelResult, applyStreamEvents, emptyInteraction, freshChange, readPanelAnswer,
  tapEffectText, type InteractionState,
} from "./interactionMode";
import { ModeStatus, TapLine } from "../sections/InteractionMode";
import { DecisionDetail } from "../sections/DecisionDetail";
import { ModeMark } from "../sections/Decisions";
import { groupSuppressed, mergeAudits, omittedSummary, outputAuditOf, waitingOutputs } from "./outputs";
import { actionUpdatesFrom, adaptAction, applyActions, emptyActionState, groupActions } from "./actions";

const state = vi.hoisted(() => ({ actions: null as unknown }));
vi.mock("../store", async (original) => ({
  ...(await original<typeof import("../store")>()),
  useNow: () => 2_000,
  useStore: () => ({ actions: { phase: "ready", loaded: true, state: state.actions, hasMore: false }, loadMoreActions: () => undefined }),
}));
const { ActionLog } = await import("../sections/Actions");

const T = 1_800_000_000_000;
const ev = (seq: number, kind: string, data: Record<string, unknown>, ts = T + seq * 1000): StreamEvent => ({
  seq, ts_ms: ts, kind, turn_id: null, data,
});
const change = (seq: number, mode: string, source: string) => ev(seq, "interaction_mode_changed", { interaction_mode: mode, source });
const tap = (seq: number, kind: string, effect: string, extra: Record<string, unknown> = {}) =>
  ev(seq, "tap", { tap_id: `boot:${seq}`, kind, ts_ms: T + seq * 1000, device_ms: seq * 10, effect, ...extra });
const started = (seq: number, id: string, trigger: string | null) =>
  ev(seq, "voice_conversation", { conversation_id: id, started_ms: T + seq * 1000, phase: "started", trigger });
const ready = (mode = "focus", seq = 10, last: unknown = null): InteractionState =>
  applyHealth(emptyInteraction(), { interaction_mode: mode, latest_event_seq: seq, interaction_mode_last_change: last }, 0);

describe("taps from the tap SSE", () => {
  it("a single tap that started a conversation says so and links the conversation the tap started", () => {
    const state = applyStreamEvents(ready(), [started(11, "conv-1", "tap"), tap(12, "single", "conversation_start", { conversation_id: "conv-1" })], 100);
    expect(state.taps).toHaveLength(1);
    expect(state.taps[0]).toMatchObject({ key: "boot:12", kind: "single", effect: "conversation_start", conversationId: "conv-1", tsMs: T + 12_000 });
    const html = renderToStaticMarkup(<TapLine taps={state.taps} />);
    expect(html).toContain(">单击<");
    expect(html).toContain(">开始对话<");
    expect(html).toContain(`dateTime="${new Date(T + 12_000).toISOString()}"`);
    expect(html).toContain("对话 conv-1");
  });

  it("a tap without conversation_id names none: no voice_conversation is claimed by order", () => {
    const state = applyStreamEvents(ready(), [started(11, "conv-p", "tap"), tap(12, "single", "conversation_start")], 0);
    expect(state.taps[0].conversationId).toBeNull();
  });

  it("a single tap that ended a conversation, and one that was refused", () => {
    const state = applyStreamEvents(ready(), [
      tap(11, "single", "conversation_stop"), tap(12, "single", "ignored", { reason: "voice_input_unavailable" }),
    ], 0);
    expect(state.taps.map((item) => tapEffectText(item))).toEqual(["没有反应：麦克风不可用", "结束对话"]);
    expect(renderToStaticMarkup(<TapLine taps={state.taps} />)).toContain("tap-ignored");
  });

  it("a double tap names the mode its preceding change switched to; the change itself is not a tap", () => {
    const state = applyStreamEvents(ready(), [change(11, "buddy", "tap"), tap(12, "double", "mode_switch", { target_mode: "buddy" })], 0);
    expect(state.mode).toBe("buddy");
    expect(state.taps).toHaveLength(1);
    expect(tapEffectText(state.taps[0])).toBe("切到陪伴");
    const html = renderToStaticMarkup(<TapLine taps={state.taps} />);
    expect(html).toContain(">双击<");
    expect(html).toContain(">切到陪伴<");
  });

  it("applies a delivery in seq order, once per tap_id, and keeps the last few", () => {
    // Delivered out of order: the change still precedes its tap.
    let state = applyStreamEvents(ready(), [tap(12, "double", "mode_switch", { target_mode: "buddy" }), change(11, "buddy", "tap")], 0);
    expect(tapEffectText(state.taps[0])).toBe("切到陪伴");
    const again = applyStreamEvents(state, [tap(12, "double", "mode_switch", { target_mode: "buddy" })], 10);
    expect(again).toBe(state);
    for (let seq = 13; seq < 13 + TAP_KEEP + 1; seq += 1) state = applyStreamEvents(state, [tap(seq, "single", "conversation_stop")], seq);
    expect(state.taps).toHaveLength(TAP_KEEP);
    expect(state.taps[0].key).toBe(`boot:${12 + TAP_KEEP + 1}`);
  });

  it("keeps the target of each replayed double tap after health has seen a later switch", () => {
    const latest = { seq: 13, source: "tap", ts_ms: T + 13_000 };
    const before = ready("focus", 14, latest);
    const earlier = applyStreamEvents(before, [change(11, "buddy", "tap")], 100);
    const state = applyStreamEvents(earlier, [tap(12, "double", "mode_switch", { target_mode: "buddy" }),
      change(13, "focus", "tap"), tap(14, "double", "mode_switch", { target_mode: "focus" })], 120);
    expect(state.taps.map(tapEffectText)).toEqual(["切到专注", "切到陪伴"]);
    expect(state.last).toBe(before.last);
    expect(state.mode).toBe("focus");
  });

  it("does not attach a replayed voice start to a later tap", () => {
    const voice = started(11, "old-conversation", "tap");
    const before = applyStreamEvents(ready(), [voice, tap(12, "single", "conversation_start", { conversation_id: "old-conversation" })], 100);
    const after = applyStreamEvents(before, [voice, tap(13, "single", "conversation_start", { conversation_id: "new-conversation" })], 120);
    expect(after.taps.map((item) => item.conversationId)).toEqual(["new-conversation", "old-conversation"]);
  });
});

describe("the last switch from /health on page load", () => {
  const last = { source: "tap", ts_ms: T - 60_000, seq: 7 };

  it("shows who switched and the service time, without announcing it", () => {
    const state = ready("buddy", 10, last);
    expect(state.last).toMatchObject({ seq: 7, mode: "buddy", source: "tap", tsMs: T - 60_000, ageAtReceipt: null, announce: false });
    expect(state.eventSeq).toBe(7);
    expect(freshChange(state.last, 1)).toBe(false);
    const html = renderToStaticMarkup(<ModeStatus pending={null} failure={null} change={state.last} loading={false}
      unavailable={false} current="buddy" />);
    expect(html).toContain("拍了两下，切到陪伴");
    expect(html).toContain(`dateTime="${new Date(T - 60_000).toISOString()}"`);
    expect(html).toContain("imode-last-quiet");
    expect(html).not.toContain("秒前");
  });

  it("is null when the service never switched", () => {
    expect(ready("focus", 10, null).last).toBeNull();
  });

  it("then takes later switches from SSE by seq, ignoring a replay of the same one", () => {
    let state = ready("buddy", 10, last);
    const replay = applyStreamEvents(state, [change(7, "buddy", "tap")], 5);
    expect(replay.last).toBe(state.last);
    state = applyStreamEvents(state, [change(12, "focus", "voice"), change(11, "buddy", "panel")], 6);
    expect(state.last).toMatchObject({ seq: 12, mode: "focus", source: "voice", announce: true });
    expect(state.mode).toBe("focus");
    // A later poll that still names seq 7 (an older answer) changes nothing.
    expect(applyHealth(state, { interaction_mode: "buddy", latest_event_seq: 10, interaction_mode_last_change: last }, 9)).toBe(state);
  });
});

describe("the panel's POST answer with changed and seq", () => {
  it("reads the answer", () => {
    expect(readPanelAnswer({ interaction_mode: "buddy", changed: true, seq: 11 }, "focus")).toEqual({ mode: "buddy", changed: true, seq: 11, epoch: null });
    expect(readPanelAnswer({}, "focus")).toEqual({ mode: "focus", changed: null, seq: null, epoch: null });
  });

  it("a change shows at once under its SSE seq; its event adds the service time without a second hint", () => {
    let state = applyPanelResult(ready("focus", 10), { mode: "buddy", changed: true, seq: 11 }, 10, 1_000);
    expect(state.mode).toBe("buddy");
    expect(state.last).toMatchObject({ seq: 11, source: "panel", tsMs: null, shownAt: 1_000 });
    // A poll read before the switch cannot undo it: the answer's seq is newer.
    expect(applyHealth(state, { interaction_mode: "focus", latest_event_seq: 10 }, 1_100)).toBe(state);
    state = applyStreamEvents(state, [change(11, "buddy", "panel")], 1_500);
    expect(state.last).toMatchObject({ seq: 11, tsMs: T + 11_000, shownAt: 1_000 });
    expect(state.eventSeq).toBe(11);
  });

  it("an answer for a switch the stream already delivered, or one older than a newer switch, changes nothing", () => {
    const viaStream = applyStreamEvents(ready(), [change(11, "buddy", "panel")], 500);
    expect(applyPanelResult(viaStream, { mode: "buddy", changed: true, seq: 11 }, 10, 600)).toBe(viaStream);
    const newer = applyStreamEvents(ready(), [change(11, "buddy", "panel"), change(12, "focus", "voice")], 500);
    expect(applyPanelResult(newer, { mode: "buddy", changed: true, seq: 11 }, 10, 600)).toBe(newer);
  });

  it("changed false is no switch: the mode is confirmed as of seq, the last switch stays and nothing is announced", () => {
    const before = ready("buddy", 10, { source: "voice", ts_ms: T, seq: 4 });
    const state = applyPanelResult(before, { mode: "focus", changed: false, seq: 13 }, 10, 2_000);
    expect(state.mode).toBe("focus");
    expect(state.knownAt).toBe(13);
    expect(state.last).toBe(before.last);
    const html = renderToStaticMarkup(<ModeStatus pending={null} failure={null} change={state.last} loading={false}
      unavailable={false} current="focus" already="focus" />);
    expect(html).toContain("已经是专注");
    expect(html).not.toContain("imode-hint");
    // Same cursor as the /health read that showed the stale mode: the answer is the later reading and wins.
    const stale = ready("buddy", 13);
    expect(applyPanelResult(stale, { mode: "focus", changed: false, seq: 13 }, 13, 2_000).mode).toBe("focus");
    expect(html).toContain("没有切换");
    // An answer older than what the page knows does not move the mode.
    expect(applyPanelResult(state, { mode: "buddy", changed: false, seq: 12 }, 10, 2_100)).toBe(state);
  });

  it("an in-flight health reply at the same cursor does not undo an unchanged POST receipt", () => {
    const staleHealth = { interaction_mode: "buddy", latest_event_seq: 13 };
    const state = applyPanelResult(ready("buddy", 13), { mode: "focus", changed: false, seq: 13 }, 13, 2_000);
    expect(applyHealth(state, staleHealth, 2_100)).toBe(state);
    expect(applyHealth(state, { ...staleHealth, latest_event_seq: 14 }, 2_200).mode).toBe("buddy");
  });
});

const audited = {
  decision_id: "d1", session_id: "s1", ts_ms: T, mode: "live", candidate: "entered_pause", action: "suggest_break",
  variant: "short_rest", reason: "已连续学习 30 分钟", emitted: true, interaction_mode: "focus",
  planned_outputs: ["voice", "display", "gesture", "sound"],
  delivered_outputs: ["display"],
  suppressed_outputs: [
    { kind: "sound", reason: "interaction_mode_focus" }, { kind: "gesture", reason: "interaction_mode_focus" },
    { kind: "voice", reason: "interaction_mode_focus" }, { kind: "voice", reason: "interaction_mode_focus" },
  ],
};

describe("output channels of a decision", () => {
  it("reads the three fields in channel order, de-duplicated; empty arrays mean no breakdown", () => {
    const audit = outputAuditOf(audited)!;
    expect(audit.planned).toEqual(["display", "gesture", "sound", "voice"]);
    expect(audit.suppressed.map((item) => item.kind)).toEqual(["gesture", "sound", "voice"]);
    expect(groupSuppressed(audit.suppressed).map((group) => [group.reason, group.kinds])).toEqual([
      ["interaction_mode_focus", ["gesture", "sound", "voice"]],
    ]);
    expect(omittedSummary(audit.suppressed)).toBe(`省掉：举手、提示音、语音 · ${FOCUS_NOTE}`);
    expect(outputAuditOf({ planned_outputs: [], delivered_outputs: [], suppressed_outputs: [] })).toBeNull();
    expect(waitingOutputs({ planned: ["display", "voice"], delivered: ["display"], suppressed: [] })).toEqual(["voice"]);
  });

  it("the detail lists planned, delivered and omitted channels with each reason", () => {
    const html = renderToStaticMarkup(<DecisionDetail decision={audited} />);
    expect(html).toContain("提醒通道");
    expect(html).toContain("<dt>本来要发</dt>");
    expect(html).toContain("<dt>实际发出</dt>");
    expect(html).toContain("<dt>省掉</dt>");
    expect(html).toContain(FOCUS_NOTE);
    // One row for the three channels; the heading carries the reason, so the row repeats neither it nor the code.
    expect(html.match(/<li /g)).toHaveLength(1);
    expect(html.split(FOCUS_NOTE)).toHaveLength(4); // heading, the row's hover and its screen-reader text; no visible repeat
    expect(html).not.toContain("outputs-reason");
    expect(html).not.toMatch(/>interaction_mode_focus</);
    expect(html).toContain(`title="举手、提示音、语音 · ${FOCUS_NOTE}（原因代码 interaction_mode_focus）"`);
    expect(html).toContain('<span class="sr-only">');
    expect(html).not.toContain("早于通道明细");
  });

  it("names other reasons and says nothing about focus when focus was not the reason", () => {
    const html = renderToStaticMarkup(<DecisionDetail decision={{
      ...audited, interaction_mode: "buddy", delivered_outputs: ["display", "gesture", "sound"],
      suppressed_outputs: [{ kind: "voice", reason: "voice_disabled" }],
    }} />);
    expect(html).toContain("· 语音播报关闭");
    expect(html).not.toContain(FOCUS_NOTE);
  });

  it("groups by reason, and names an unknown reason 「其他原因」 with its code only in hover", () => {
    const html = renderToStaticMarkup(<DecisionDetail decision={{
      ...audited, interaction_mode: "buddy", delivered_outputs: ["display"],
      suppressed_outputs: [
        { kind: "gesture", reason: "board_offline" }, { kind: "sound", reason: "board_offline" },
        { kind: "voice", reason: "quiet_hours" },
      ],
    }} />);
    expect(html.match(/<li /g)).toHaveLength(2);
    expect(html).toContain("· 主板离线");
    expect(html).toContain("· 其他原因");
    expect(html).toContain('title="语音 · 其他原因（原因代码 quiet_hours）"');
    expect(html).not.toMatch(/>quiet_hours</);
  });

  it("the list mark adds the omitted channels only when suppressed_outputs is not empty", () => {
    const mark = (d: Record<string, unknown>) => renderToStaticMarkup(<ModeMark mode={d.interaction_mode as string} audit={outputAuditOf(d)} />);
    expect(mark(audited)).toContain(`作出决策时是专注模式。省掉：举手、提示音、语音 · ${FOCUS_NOTE}`);
    // A focus reminder that left nothing out (or an older record) gets no note.
    expect(mark({ ...audited, suppressed_outputs: [] })).not.toContain(FOCUS_NOTE);
    expect(mark({ ...audited, suppressed_outputs: [] })).not.toContain("省掉");
    expect(mark({ interaction_mode: "focus", mode: "live", action: "suggest_break" })).not.toContain(FOCUS_NOTE);
    // Buddy with voice switched off still says what was left out.
    expect(mark({ interaction_mode: "buddy", suppressed_outputs: [{ kind: "voice", reason: "voice_disabled" }] }))
      .toContain("省掉：语音 · 语音播报关闭");
    // Mixed reasons name each one.
    expect(mark({ interaction_mode: "focus", suppressed_outputs: [
      { kind: "gesture", reason: "interaction_mode_focus" }, { kind: "voice", reason: "voice_cache_missing" },
    ] })).toContain(`省掉：举手 · ${FOCUS_NOTE}；语音 · 这句语音没有缓存`);
    // In the hover-only mark an unknown reason keeps its code.
    expect(mark({ interaction_mode: "buddy", suppressed_outputs: [{ kind: "voice", reason: "quiet_hours" }] }))
      .toContain("省掉：语音 · 其他原因（原因代码 quiet_hours）");
  });
});

describe("omitted channels in the action log", () => {
  const action = (id: string, seq: number, suppressed: unknown[]) => adaptAction({
    action_id: id, ts_ms: T, target: "oled", kind: "display", trigger: "decision", decision_id: "d1", group_id: "g1",
    result: "ok", planned_outputs: ["display", "gesture", "voice"], delivered_outputs: ["display"], suppressed_outputs: suppressed,
  }, seq)!;

  it("merges the group's copies (a stream snapshot may predate later channels)", () => {
    const [group] = groupActions([
      action("a1", 5, [{ kind: "gesture", reason: "interaction_mode_focus" }]),
      action("a2", 6, [{ kind: "gesture", reason: "interaction_mode_focus" }, { kind: "voice", reason: "interaction_mode_focus" }]),
    ]);
    expect(group.audit?.suppressed.map((item) => item.kind)).toEqual(["gesture", "voice"]);
    expect(mergeAudits([null, null])).toBeNull();
  });

  it("reads its own records only: decision events no longer patch the action log", () => {
    const original = action("a1", 5, []);
    const updated = action("a1", 6, [{ kind: "voice", reason: "interaction_mode_focus" }]);
    const before = applyActions(emptyActionState(), [original]);
    const fromDecision = actionUpdatesFrom([ev(6, "decision", { ...audited, actions: [updated.raw] })]);
    expect(fromDecision).toEqual({ actions: [], groups: [] });
    expect(applyActions(before, fromDecision.actions, fromDecision.groups)).toBe(before);
    // A newer action_result copy still carries the group's final audit; an older replay does not undo it.
    const after = applyActions(before, actionUpdatesFrom([ev(6, "action_result", updated.raw as Record<string, unknown>)]).actions);
    const oldReplay = ev(5, "action_result", original.raw as Record<string, unknown>);
    expect(applyActions(after, actionUpdatesFrom([oldReplay]).actions)).toBe(after);
    expect(after.entries.a1.audit?.suppressed).toEqual([{ kind: "voice", reason: "interaction_mode_focus" }]);
  });

  it("shows a 「省掉」 line under the group", () => {
    state.actions = applyActions(emptyActionState(), [
      action("a1", 5, [{ kind: "gesture", reason: "interaction_mode_focus" }, { kind: "voice", reason: "interaction_mode_focus" }]),
    ]);
    const html = renderToStaticMarkup(<ActionLog />);
    expect(html).toContain("action-omitted");
    expect(html).toContain(`省掉：举手、语音 · ${FOCUS_NOTE}`);
    expect(html).toContain("原因代码 interaction_mode_focus"); // hover only
    state.actions = applyActions(emptyActionState(), [action("a1", 5, [])]);
    expect(renderToStaticMarkup(<ActionLog />)).not.toContain("action-omitted");
  });
});
