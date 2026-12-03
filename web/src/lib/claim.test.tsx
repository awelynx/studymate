import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import {
  DEFAULT_MANUAL_GROUP, RESULT_MARGIN_MS, actionsOf, adaptAction, adaptTriggerResult, applyActions, claimIncomplete, claimRecords,
  claimSummary, emptyActionState, type ActionRecord,
} from "./actions";
import { voiceHealthView } from "./voice";

const NOW = 1_800_000_000_000;
const ID = "p-mine-1";
const row = (id: string, target: string, kind: string, result: string | null, seq: number | null, extra: Record<string, unknown> = {}) =>
  adaptAction({ action_id: id, ts_ms: NOW + 100, target, kind, trigger: "manual", group_id: "g-mine", result, error: null,
    duration_ms: result ? 10 : null, detail: "x", timeout_ms: 20_000, request_id: ID, ...extra }, seq)!;
const add = (state: ReturnType<typeof emptyActionState>, ...records: ActionRecord[]) => applyActions(state, records);
const summary = (kind: "answered" | "refused" | "unknown", records: ActionRecord[], now = NOW + 1000) =>
  claimSummary({ kind, group: true, records, errorText: kind === "refused" ? "触发太频繁，服务要求稍等" : null, plan: DEFAULT_MANUAL_GROUP, since: NOW }, now);

describe("claiming a click's records by request_id", () => {
  it("records that arrive one by one appear one by one; 「已知 N 项」 until the group is complete", () => {
    let state = add(emptyActionState(), row("o", "oled", "display", null, 10));
    let records = claimRecords(state.entries, ID);
    expect(records.map((a) => a.id)).toEqual(["o"]);
    expect(summary("unknown", records).title).toBe("整组（已知 1 项）：1 执行中");
    state = add(state, row("o", "oled", "display", "ok", 11), row("s", "servo", "gesture", null, 12));
    records = claimRecords(state.entries, ID);
    expect(summary("unknown", records).title).toBe("整组（已知 2 项）：1 成功，1 执行中");
    state = add(state, row("s", "servo", "gesture", "ok", 13), row("p", "speaker", "sound", "ok", 14));
    records = claimRecords(state.entries, ID);
    expect(records.map((a) => [a.id, a.result])).toEqual([["o", "ok"], ["s", "ok"], ["p", "ok"]]);
    expect(summary("unknown", records).title).toBe("整组完成：3 成功");
  });

  it("an unknown answer turns into the real results as soon as tagged records exist", () => {
    expect(summary("unknown", []).title).toBe("结果不明，请看动作记录");
    const state = add(emptyActionState(), row("o", "oled", "display", "ok", 1), row("s", "servo", "gesture", "failed", 2, { error: "busy" }), row("p", "speaker", "sound", "ok", 3));
    expect(summary("unknown", claimRecords(state.entries, ID)).title).toBe("整组部分执行：2 成功，1 失败");
  });

  it("the 200 answer and the log merge by action_id: the newer copy wins, nothing is doubled", () => {
    const response = adaptTriggerResult({ group_id: "g-mine", min_interval_ms: 3000, actions: [
      { action_id: "o", ts_ms: NOW + 100, target: "oled", kind: "display", trigger: "manual", group_id: "g-mine", result: "ok", request_id: ID },
      { action_id: "s", ts_ms: NOW + 200, target: "servo", kind: "gesture", trigger: "manual", group_id: "g-mine", result: "ok", request_id: ID },
    ] });
    // The stream has the screen's running copy and a third action the answer does not list.
    const state = add(emptyActionState(), row("o", "oled", "display", null, 10), row("p", "speaker", "sound", "ok", 12));
    const merged = claimRecords(state.entries, ID, response.actions);
    expect(merged.map((a) => [a.id, a.result])).toEqual([["o", "ok"], ["p", "ok"], ["s", "ok"]]);
    // A newer finished stream copy is not replaced by the answer's.
    const newer = add(emptyActionState(), row("o", "oled", "display", "failed", 20, { error: "busy" }));
    expect(claimRecords(newer.entries, ID, response.actions).find((a) => a.id === "o")!.result).toBe("failed");
  });

  it("another caller's request_id (or none) is never claimed", () => {
    const state = add(emptyActionState(),
      row("x1", "oled", "display", "ok", 1, { request_id: "other-caller-1", group_id: "g-other" }),
      row("x2", "servo", "gesture", "ok", 2, { request_id: null, group_id: "g-auto" }));
    expect(claimRecords(state.entries, ID)).toEqual([]);
    expect(summary("unknown", claimRecords(state.entries, ID)).title).toBe("结果不明，请看动作记录");
  });

  it("a later click replaces the earlier: its records are claimed only under its own id", () => {
    const state = add(emptyActionState(), row("o1", "oled", "display", "ok", 1), row("o2", "oled", "display", "ok", 2, { request_id: "p-next-2", group_id: "g2" }));
    expect(claimRecords(state.entries, "p-next-2").map((a) => a.id)).toEqual(["o2"]);
    expect(claimRecords(state.entries, ID).map((a) => a.id)).toEqual(["o1"]);
  });

  it("a refusal without records is 「没有执行」; records that appear anyway take over", () => {
    expect(summary("refused", []).title).toBe("没有执行，触发太频繁，服务要求稍等");
    const state = add(emptyActionState(), row("o", "oled", "display", "ok", 1));
    expect(summary("refused", claimRecords(state.entries, ID)).title).toBe("整组（已知 1 项）：1 成功");
  });

  it("missing items are not invented: 「已知」 only while the plan's deadlines are still open", () => {
    const one = [row("o", "oled", "display", "ok", 1)];
    const window = 3 * 20_000 + RESULT_MARGIN_MS;
    expect(claimIncomplete(one, DEFAULT_MANUAL_GROUP, NOW, NOW + window)).toBe(true);
    expect(claimIncomplete(one, DEFAULT_MANUAL_GROUP, NOW, NOW + window + 1)).toBe(false);
    expect(summary("unknown", one, NOW + window + 1).title).toBe("整组完成：1 成功");
    expect(actionsOf(add(emptyActionState(), ...one))).toHaveLength(1);
  });
});

describe("small items", () => {
  it("voice section data does not depend on perception: the view is built from /health alone", () => {
    expect(voiceHealthView({ playback_enabled: false, input: "mac", recognition_model_ready: true, microphone_permission: "authorized", input_reason: null })!.off).toBe(false);
  });

  it("an answered card's words and speech time come from the feedback record (survive a reload)", async () => {
    const { speechText } = await import("./voice");
    expect(speechText(2, 800)).toBe("2 个词，0.8 秒");
    expect(renderToStaticMarkup(<span>{speechText(null, null)}</span>)).toBe("<span></span>");
  });
});
