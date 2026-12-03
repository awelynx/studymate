import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import type { StreamEvent } from "../api/types";
import { ApiError } from "../api/client";
import {
  ageOf, applyHealth, applyPanelResult, applyStreamEvents, emptyInteraction, readPanelAnswer, tapEffectText, type InteractionState,
} from "./interactionMode";
import { AgedTime, ModeStatus, TapLine } from "../sections/InteractionMode";
import {
  actionUpdatesFrom, adaptActionPage, adaptGroupRecord, applyActions, emptyActionState, groupActions, groupRecordsOf,
  holdNewerActions, freezeActions,
} from "./actions";
import {
  EpochGuard, epochMismatchOf, firstGeneration, nextGeneration, type EpochReset,
} from "./epoch";
import { emptyLog, seedCursor, streamUrl } from "./events";
import { FOCUS_NOTE } from "./interactionMode";

const state = vi.hoisted(() => ({ actions: null as unknown }));
vi.mock("../store", async (original) => ({
  ...(await original<typeof import("../store")>()),
  useNow: () => 2_000,
  useStore: () => ({ actions: { phase: "ready", loaded: true, state: state.actions, hasMore: false }, loadMoreActions: () => undefined }),
}));
const { ActionLog } = await import("../sections/Actions");

const T = 1_800_000_000_000;
const E1 = "a6512ebd5a0c422f8ea5af54803de411";
const E2 = "f00dbabe00000000000000000000beef";
const ev = (seq: number, kind: string, data: Record<string, unknown>, epoch: string | undefined = E1): StreamEvent => ({
  epoch, seq, ts_ms: T + seq * 1000, kind, turn_id: null, data,
});
const change = (seq: number, mode: string, source: string) => ev(seq, "interaction_mode_changed", { interaction_mode: mode, source });
const tap = (seq: number, kind: string, effect: string, extra: Record<string, unknown> = {}) =>
  ev(seq, "tap", { tap_id: `boot:${seq}`, kind, ts_ms: T + seq * 1000, device_ms: seq * 10, effect, ...extra });
const conversation = (seq: number, id: string, phase: string) =>
  ev(seq, "voice_conversation", { conversation_id: id, phase, trigger: "tap" });
const ready = (mode = "focus", seq = 10): InteractionState =>
  applyHealth(emptyInteraction(), { interaction_mode: mode, epoch: E1, seq, now_ms: T + seq * 1000 } as never, 0);

describe("taps carry their own conversation_id and target_mode", () => {
  it("start and stop of one conversation name the same id as its voice_conversation events", () => {
    const state = applyStreamEvents(ready(), [
      conversation(11, "conv-7c1e9a", "started"), tap(12, "single", "conversation_start", { conversation_id: "conv-7c1e9a" }),
      conversation(13, "conv-7c1e9a", "ended"), tap(14, "single", "conversation_stop", { conversation_id: "conv-7c1e9a" }),
    ], 100);
    expect(state.taps.map((item) => [tapEffectText(item), item.conversationId])).toEqual([
      ["结束对话", "conv-7c1e9a"], ["开始对话", "conv-7c1e9a"],
    ]);
    const html = renderToStaticMarkup(<TapLine taps={state.taps} />);
    // The short id pairs the two rows; the full id is in the hover and the accessible name.
    expect(html.match(/class="tap-conv mono-soft"[^>]*>conv-7</g)).toHaveLength(2);
    expect(html).toContain("对话 conv-7c1e9a");
  });

  it("claims nothing by order: a start tap without the field names no conversation, whatever came before it", () => {
    const state = applyStreamEvents(ready(), [conversation(11, "conv-x", "started"), tap(12, "single", "conversation_start")], 0);
    expect(state.taps[0].conversationId).toBeNull();
    // An ignored tap never names one, even if the service sent the field.
    const ignored = applyStreamEvents(ready(), [tap(12, "single", "ignored", { reason: "voice_busy", conversation_id: "conv-x" })], 0);
    expect(ignored.taps[0].conversationId).toBeNull();
  });

  it("a double tap reads target_mode directly, not the neighbouring change event", () => {
    const direct = applyStreamEvents(ready(), [tap(12, "double", "mode_switch", { target_mode: "buddy" })], 0);
    expect(tapEffectText(direct.taps[0])).toBe("切到陪伴");
    // A preceding tap-source change no longer lends its mode to a tap without the field.
    const bare = applyStreamEvents(ready(), [change(11, "buddy", "tap"), tap(12, "double", "mode_switch")], 0);
    expect(tapEffectText(bare.taps[0])).toBe("切换模式");
    // An unknown value (there is no companion mode) is not shown as a mode.
    const odd = applyStreamEvents(ready(), [tap(12, "double", "mode_switch", { target_mode: "companion" })], 0);
    expect(tapEffectText(odd.taps[0])).toBe("切换模式");
  });

  it("each replayed double tap keeps its own target, in any delivery order", () => {
    const state = applyStreamEvents(ready("focus", 14), [
      tap(14, "double", "mode_switch", { target_mode: "focus" }), tap(12, "double", "mode_switch", { target_mode: "buddy" }),
      change(13, "focus", "tap"), change(11, "buddy", "tap"),
    ], 0);
    expect(state.taps.map(tapEffectText)).toEqual(["切到专注", "切到陪伴"]);
  });
});

describe("/health now_ms: how long ago the last switch was", () => {
  const last = { source: "voice", ts_ms: T - 5 * 60_000, seq: 7 };

  it("age = now_ms − ts_ms at load, then runs on the page's monotonic clock", () => {
    const loaded = applyHealth(emptyInteraction(),
      { interaction_mode: "buddy", epoch: E1, seq: 10, now_ms: T, interaction_mode_last_change: last } as never, 1_000);
    expect(loaded.last).toMatchObject({ ageAtReceipt: 5 * 60_000, receivedAt: 1_000, announce: false });
    expect(ageOf(loaded.last!, 1_000)).toBe(5 * 60_000);
    expect(ageOf(loaded.last!, 61_000)).toBe(6 * 60_000);
    const html = renderToStaticMarkup(<ModeStatus pending={null} failure={null} change={loaded.last} loading={false}
      unavailable={false} current="buddy" />);
    expect(html).toContain("语音切到陪伴");
    expect(html).toContain(`dateTime="${new Date(T - 5 * 60_000).toISOString()}"`);
    expect(html).toMatch(/ · \d+ 分 \d+ 秒前</);
  });

  it("never uses the browser clock: without now_ms only the service time shows", () => {
    vi.spyOn(Date, "now").mockReturnValue(T + 3_600_000);
    const loaded = applyHealth(emptyInteraction(), { interaction_mode: "buddy", latest_event_seq: 10, interaction_mode_last_change: last }, 0);
    expect(loaded.last?.ageAtReceipt).toBeNull();
    expect(renderToStaticMarkup(<AgedTime item={loaded.last!} />)).not.toContain("前");
    vi.restoreAllMocks();
  });

  it("a switch that happened after now_ms (clock skew in the snapshot) reads as just now, not negative", () => {
    const loaded = applyHealth(emptyInteraction(),
      { interaction_mode: "buddy", seq: 10, now_ms: T - 10, interaction_mode_last_change: { ...last, ts_ms: T } } as never, 0);
    expect(loaded.last?.ageAtReceipt).toBe(0);
  });

  it("reads seq before the compatibility field latest_event_seq", () => {
    const state = applyHealth(emptyInteraction(), { interaction_mode: "focus", seq: 20, latest_event_seq: 3 } as never, 0);
    expect(state.knownAt).toBe(20);
  });
});

const suppressedGroup = (overrides: Record<string, unknown> = {}) => ({
  group_id: "g-quiet", status: "suppressed", published_ms: T + 30_000, reason: "interaction_mode_focus, voice_disabled",
  decision_id: "d-focus", request_id: null,
  planned_outputs: ["gesture", "sound", "voice"], delivered_outputs: [],
  suppressed_outputs: [
    { kind: "gesture", reason: "interaction_mode_focus" }, { kind: "sound", reason: "interaction_mode_focus" },
    { kind: "voice", reason: "voice_disabled" },
  ],
  ...overrides,
});
const actionRow = (id: string, groupId: string, tsMs: number) => ({
  action_id: id, ts_ms: tsMs, target: "oled", kind: "display", trigger: "decision", decision_id: "d-2", group_id: groupId,
  result: "ok", planned_outputs: ["display"], delivered_outputs: ["display"], suppressed_outputs: [],
});

describe("group-level entries for groups that sent nothing", () => {
  it("GET /dashboard/actions lists them among the actions; they become group records, not action rows", () => {
    const page = adaptActionPage({
      as_of_seq: 40, next_cursor: "1800000030000.3.group",
      actions: [suppressedGroup(), actionRow("a1", "g-2", T + 20_000)],
    });
    expect(page.actions.map((a) => a.id)).toEqual(["a1"]);
    expect(page.groups).toHaveLength(1);
    expect(page.groups[0]).toMatchObject({
      id: "group:g-quiet", groupId: "g-quiet", seq: 40, tsMs: T + 30_000, decisionId: "d-focus",
      reasons: ["interaction_mode_focus", "voice_disabled"],
    });
    // The cursor is passed back as given, group suffix included.
    expect(page.nextCursor).toBe("1800000030000.3.group");
  });

  it("the action_group SSE adds the entry; a replay of it or of an older copy changes nothing", () => {
    const event = ev(41, "action_group", suppressedGroup());
    const updates = actionUpdatesFrom([event, ev(42, "decision", { decision_id: "d-focus", actions: [] })]);
    expect(updates.actions).toEqual([]);
    expect(updates.groups.map((g) => g.groupId)).toEqual(["g-quiet"]);
    const once = applyActions(emptyActionState(), updates.actions, updates.groups);
    expect(groupRecordsOf(once)).toHaveLength(1);
    expect(applyActions(once, [], actionUpdatesFrom([event]).groups)).toBe(once);
    expect(applyActions(once, [], [adaptGroupRecord(suppressedGroup(), 30)!])).toBe(once);
  });

  it("ignores rows that are not suppressed group entries", () => {
    expect(adaptGroupRecord({ ...suppressedGroup(), status: "ok" }, 1)).toBeNull();
    expect(adaptGroupRecord({ ...suppressedGroup(), published_ms: undefined }, 1)).toBeNull();
    expect(adaptGroupRecord(actionRow("a1", "g", T), 1)).toBeNull();
  });

  it("the log shows every group from its own records: one row for the silent group, with what was planned and why", () => {
    state.actions = applyActions(emptyActionState(), adaptActionPage({ as_of_seq: 40, actions: [actionRow("a1", "g-2", T + 20_000)] }).actions,
      actionUpdatesFrom([ev(41, "action_group", suppressedGroup())]).groups);
    const html = renderToStaticMarkup(<ActionLog />);
    expect(html).toContain("group-suppressed");
    expect(html).toContain("整组没有下发");
    expect(html).toContain("本来要发 举手、提示音、语音");
    expect(html).toContain(`省掉：举手、提示音 · ${FOCUS_NOTE}；语音 · 语音播报关闭`);
    expect(html).toContain("在监控页打开决策 d-focus");
    // Newest first: the silent group (published later) comes before the delivered one.
    expect(html.indexOf("整组没有下发")).toBeLessThan(html.indexOf("action-a1"));
    expect(html).toContain("显示 <span class=\"num\">2</span> / <span class=\"num\">2</span> 条");
  });

  it("an empty plan names its reason code", () => {
    state.actions = applyActions(emptyActionState(), [], [adaptGroupRecord(suppressedGroup({
      reason: "no_planned_outputs", planned_outputs: [], suppressed_outputs: [], decision_id: null, request_id: "p-1",
    }), 5)!]);
    const html = renderToStaticMarkup(<ActionLog />);
    expect(html).toContain("没有下发：动作组没有配置任何通道");
    expect(html).toContain("没有通道");
    expect(html).toContain(">手动<");
  });

  it("a group entry next to action rows of the same group joins that group instead of adding a second one", () => {
    const rows = adaptActionPage({ as_of_seq: 9, actions: [actionRow("a9", "g-quiet", T)] }).actions;
    const [group, ...rest] = groupActions(rows, [adaptGroupRecord(suppressedGroup(), 9)!]);
    expect(rest).toEqual([]);
    expect(group.items).toHaveLength(1);
    expect(group.suppressed?.groupId).toBe("g-quiet");
    expect(group.audit?.suppressed.map((item) => item.kind)).toEqual(["gesture", "sound", "voice"]);
  });

  it("a silent group is held back like a new action while the reader is in the list", () => {
    const record = adaptGroupRecord(suppressedGroup(), 41)!;
    const cutoff = freezeActions([{ id: "a1", tsMs: T + 20_000 }]);
    expect(holdNewerActions([record], cutoff)).toEqual({ shown: [], held: 1 });
  });
});

describe("epoch: a new service generation starts the page over", () => {
  it("the stream URL carries the epoch the cursor belongs to", () => {
    expect(streamUrl(seedCursor(emptyLog(), 40), E1)).toBe(`/events/stream?after=40&epoch=${E1}`);
    expect(streamUrl(emptyLog(), null)).toBe("/events/stream?after=latest");
  });

  it("reads the stream's 409 epoch_mismatch body", () => {
    const body = JSON.stringify({ code: "epoch_mismatch", epoch: E2, seq: 3 });
    expect(epochMismatchOf(new ApiError("GET", "/events/stream", 409, body))).toEqual({ epoch: E2, seq: 3 });
    expect(epochMismatchOf(new ApiError("GET", "/events/stream", 409, "turn does not exist"))).toBeUndefined();
    expect(epochMismatchOf(new ApiError("GET", "/events/stream", 500, body))).toBeUndefined();
  });

  it("learns the epoch from the first answer and ends the generation once, on the first different one", () => {
    const resets: Omit<EpochReset, "at">[] = [];
    const guard = new EpochGuard(null, (reset) => resets.push(reset));
    expect(guard.see(undefined, "health")).toBe(false); // an older service: nothing to compare
    expect(guard.see(E1, "health")).toBe(false);
    expect(guard.epoch).toBe(E1);
    expect(guard.seeEvents([ev(5, "tap", {})])).toBe(false);
    expect(guard.seeEvents([ev(6, "tap", {}), ev(1, "state", {}, E2)])).toBe(true);
    expect(resets).toEqual([{ from: E1, to: E2, why: "stream", resumeAfter: 0 }]);
    // Everything after that is dropped without a second reset.
    expect(guard.see(E1, "health")).toBe(true);
    expect(guard.seeEvents([ev(7, "tap", {})])).toBe(true);
    expect(resets).toHaveLength(1);
  });

  it("a mode POST answer from another generation is not compared by seq", () => {
    const resets: Omit<EpochReset, "at">[] = [];
    const guard = new EpochGuard(E1, (reset) => resets.push(reset));
    const answer = readPanelAnswer({ interaction_mode: "buddy", changed: true, epoch: E2, seq: 2 }, "buddy");
    expect(answer.epoch).toBe(E2);
    expect(guard.see(answer.epoch, "answer", answer.seq, answer.changed === true)).toBe(true);
    expect(resets[0]).toEqual({ from: E1, to: E2, why: "answer", resumeAfter: 1 });
    // Same generation: compared by seq as before.
    expect(applyPanelResult(ready("focus", 10), { ...answer, epoch: E1, seq: 11 }, 10, 0).mode).toBe("buddy");
  });

  it("a 409 for the stale cursor ends the generation even without the new epoch in the body", () => {
    const resets: Omit<EpochReset, "at">[] = [];
    const guard = new EpochGuard(E1, (reset) => resets.push(reset));
    expect(guard.rejected(new ApiError("GET", "/events/stream", 503, "down"))).toBe(false);
    expect(guard.rejected(new ApiError("GET", "/events/stream", 409, JSON.stringify({ code: "epoch_mismatch" })))).toBe(true);
    expect(resets).toEqual([{ from: E1, to: null, why: "rejected", resumeAfter: null }]);
  });

  it("the next generation is a fresh store key that starts from the new epoch and keeps why", () => {
    const next = nextGeneration(firstGeneration(), { from: E1, to: E2, why: "health", resumeAfter: 3 }, 123);
    expect(next).toEqual({
      key: 1, epoch: E2, reset: { from: E1, to: E2, why: "health", resumeAfter: 3, at: 123 }, interruptedEnrollment: null,
    });
    // The fresh store's guard knows E2: a late frame of E1 does not count as the new generation's epoch.
    const resets: unknown[] = [];
    const guard = new EpochGuard(next.epoch, (reset) => resets.push(reset));
    expect(guard.seeEvents([ev(900, "tap", {}, E1)])).toBe(true);
  });

  it("uses the cursor from the first new health snapshot or rejection", () => {
    const healthReset = vi.fn();
    const health = new EpochGuard(E1, healthReset);
    expect(health.see(E2, "health", 3)).toBe(true);
    expect(health.see(E2, "health", 5)).toBe(true);
    expect(healthReset).toHaveBeenCalledTimes(1);
    expect(healthReset).toHaveBeenCalledWith({ from: E1, to: E2, why: "health", resumeAfter: 3 });

    const rejection = vi.fn();
    const stream = new EpochGuard(E1, rejection);
    const detail = JSON.stringify({ code: "epoch_mismatch", epoch: E2, seq: 0 });
    expect(stream.rejected(new ApiError("GET", "/events/stream", 409, detail))).toBe(true);
    expect(rejection).toHaveBeenCalledTimes(1);
    expect(rejection).toHaveBeenCalledWith({ from: E1, to: E2, why: "rejected", resumeAfter: 0 });
  });
});
