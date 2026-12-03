import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import {
  DEFAULT_MANUAL_GROUP, actionsOf, adaptAction, adaptTriggerResult, applyActions, countsText, emptyActionState,
  SEND_REQUEST_ID, answerKind, groupRecords, isRequestId, manualGroupOf, newRequestId, requestRecords, summarizeActions, triggerBody, summaryTone, triggerSummary,
} from "./actions";
import { DEVICES_FAILING_TEXT, blockNotes, blockReason, devicesStatusFailing, groupReadiness, skipNote, targetReason } from "./trigger";
import { adaptDevices } from "./devices";
import { ActionMark } from "../sections/Decisions";
import { OutcomeText } from "../sections/Actions";
import { DecisionDetail } from "../sections/DecisionDetail";
import type { DecisionRecord } from "../api/types";

const NOW = 1_800_000_000_000;
const row = (id: string, target: string, kind: string, result: string | null, extra: Record<string, unknown> = {}) => ({
  action_id: id, ts_ms: NOW, target, kind, trigger: "manual", decision_id: null, group_id: "g1", result, error: null,
  duration_ms: result ? 10 : null, detail: "x", timeout_ms: 20_000, ...extra,
});
const rec = (...args: Parameters<typeof row>) => adaptAction(row(...args), null)!;

describe("5. what one trigger did, from the records", () => {
  const partial = [
    rec("a1", "oled", "display", "ok"),
    rec("a2", "servo", "gesture", "failed", { error: "busy" }),
    rec("a3", "speaker", "sound", "skipped", { error: "previous_action_failed" }),
  ];

  it("a 409 after a partly executed group is described from the records, never 「没有执行」", () => {
    const summary = triggerSummary({ group: true, records: partial, errorText: "主板正在执行上一个动作，稍后再试", unknown: false }, NOW);
    expect(summary).toEqual({ tone: "bad", title: "整组部分执行：1 成功，1 失败，1 跳过", executed: true });
  });

  it("any combination: 2 ok and 1 failed (the new rule keeps sending after a failure)", () => {
    const records = [rec("a1", "oled", "display", "ok"), rec("a2", "servo", "gesture", "failed", { error: "busy" }), rec("a3", "speaker", "sound", "ok")];
    expect(triggerSummary({ group: true, records, errorText: null, unknown: false }, NOW).title).toBe("整组部分执行：2 成功，1 失败");
  });

  it("a success body that contains failures or skips is not 「完成」", () => {
    const body = adaptTriggerResult({ group_id: "g1", min_interval_ms: 3000, actions: [row("a1", "oled", "display", "ok"), row("a2", "speaker", "sound", "skipped", { error: "not_initialized" })] });
    const summary = triggerSummary({ group: true, records: body.actions, errorText: null, unknown: false }, NOW);
    expect(summary.title).toBe("整组部分执行：1 成功，1 跳过");
    expect(summary.tone).toBe("muted");
  });

  it("all ok is 「整组完成」; a single output says its own result", () => {
    expect(triggerSummary({ group: true, records: [partial[0]], errorText: null, unknown: false }, NOW).title).toBe("整组完成：1 成功");
    expect(triggerSummary({ group: false, records: [partial[0]], errorText: null, unknown: false }, NOW).title).toBe("完成");
    expect(triggerSummary({ group: false, records: [rec("s", "speaker", "sound", "skipped", { error: "not_initialized" })], errorText: null, unknown: false }, NOW).title)
      .toBe("跳过（未初始化）");
    expect(triggerSummary({ group: false, records: [partial[1]], errorText: null, unknown: false }, NOW).title).toContain("失败（主板正忙");
  });

  it("only without records: 「没有执行」 with the reason, or 「结果不明」 when no answer arrived", () => {
    expect(triggerSummary({ group: true, records: [], errorText: "触发太频繁，服务要求稍等", unknown: false }, NOW))
      .toMatchObject({ tone: "bad", title: "没有执行，触发太频繁，服务要求稍等", executed: false });
    expect(triggerSummary({ group: true, records: [], errorText: "请求失败", unknown: true }, NOW).title).toContain("结果不明");
  });

  it("an unknown answer is attributed only by request_id: same targets, same time, another caller is never taken", () => {
    const candidates = [
      // Another caller's group with the same three targets, recorded just after ours was sent.
      rec("x1", "oled", "display", "ok", { group_id: "g-other" }), rec("x2", "servo", "gesture", "ok", { group_id: "g-other" }),
      rec("x3", "speaker", "sound", "ok", { group_id: "g-other" }),
    ];
    expect(requestRecords(candidates, "p-mine-1")).toEqual([]);
    expect(requestRecords(candidates, null)).toEqual([]);
    const mine = [rec("m1", "oled", "display", "ok", { group_id: "g-mine", request_id: "p-mine-1" }),
      rec("m2", "servo", "gesture", null, { group_id: "g-mine", request_id: "p-mine-1" }),
      adaptAction(row("m2", "servo", "gesture", "failed", { group_id: "g-mine", request_id: "p-mine-1", error: "busy" }), 40)!];
    expect(requestRecords([...candidates, ...mine], "p-mine-1").map((a) => [a.id, a.result])).toEqual([["m1", "ok"], ["m2", "failed"]]);
    // A malformed id never matches.
    expect(requestRecords([rec("z", "oled", "display", "ok", { request_id: "bad id!" })], "bad id!")).toEqual([]);
  });

  it("without matching records the line says only 「结果不明，请看动作记录」 (no conclusion, no group)", () => {
    expect(triggerSummary({ group: true, records: [], errorText: "请求失败", unknown: true }, NOW))
      .toEqual({ tone: "warn", title: "结果不明，请看动作记录", executed: false });
  });

  it("request_id: well formed, sent when the switch is on (on since the service accepts it)", () => {
    const id = newRequestId(() => 0.5, NOW);
    expect(isRequestId(id)).toBe(true);
    expect(id.length).toBeLessThanOrEqual(64);
    expect(newRequestId()).not.toBe(newRequestId());
    expect(SEND_REQUEST_ID).toBe(true);
    expect(triggerBody("all", id)).toEqual({ target: "all", request_id: id });
    expect(triggerBody("all", id, false)).toEqual({ target: "all" });
    expect(triggerBody("all", id, true)).toEqual({ target: "all", request_id: id });
    expect(triggerBody("all", "not valid!", true)).toEqual({ target: "all" });
    expect(adaptAction(row("a", "oled", "display", "ok", { request_id: id }))!.requestId).toBe(id);
    expect(adaptAction(row("a", "oled", "display", "ok"))!.requestId).toBeNull();
  });

  it("a 200 is read by its own group only", () => {
    const candidates = [rec("a", "oled", "display", "ok", { group_id: "g-ours" }), rec("b", "oled", "display", "ok", { group_id: "g-other" })];
    expect(groupRecords(candidates, "g-ours").map((a) => a.id)).toEqual(["a"]);
  });

  it("three ways to read an answer: answered, refused (explicit code), unknown", () => {
    expect(answerKind({ groupId: "g" }, null)).toBe("answered");
    expect(answerKind({ groupId: null }, null)).toBe("unknown");
    for (const code of ["board_offline", "board_unconfigured", "busy", "not_initialized", "rate_limited"]) {
      expect(answerKind(null, { code, status: code === "rate_limited" ? 429 : 409 })).toBe("refused");
    }
    expect(answerKind(null, { code: null, status: null })).toBe("unknown");
    expect(answerKind(null, { code: null, status: 502 })).toBe("unknown");
    expect(answerKind(null, { code: "busy", status: 503 })).toBe("unknown");
    expect(answerKind(null, { code: "something_new", status: 409 })).toBe("unknown");
  });

  it("an unknown answer without matching records says 「结果不明，请看动作记录」, never 「没有执行」", () => {
    expect(triggerSummary({ group: true, records: [], errorText: "请求失败", unknown: true }, NOW))
      .toMatchObject({ tone: "warn", title: "结果不明，请看动作记录", executed: false });
  });
});

describe("9. a finished response record and stream copies", () => {
  it("replaces the stream's unfinished copy at once, but never a newer finished stream copy", () => {
    const sent = adaptAction(row("a", "servo", "gesture", null), 10)!;
    const response = rec("a", "servo", "gesture", "ok");
    let state = applyActions(applyActions(emptyActionState(), [sent]), [response]);
    expect(actionsOf(state)[0].result).toBe("ok");
    const end = adaptAction(row("a", "servo", "gesture", "failed", { error: "busy" }), 12)!;
    state = applyActions(applyActions(emptyActionState(), [end]), [response]);
    expect(actionsOf(state)[0]).toMatchObject({ result: "failed", seq: 12 });
  });
});

describe("6. the 「整组提醒」 plan and which outputs it skips", () => {
  const signals = (statuses: Record<string, string>) => adaptDevices({
    devices: [{ device_id: "main", status: "online" }],
    signals: Object.entries(statuses).map(([id, status]) => ({ signal_id: id, device_id: "main", placeholder: false, status, summary: {} })),
  }).signals;

  it("reads manual_group from the config, falls back to screen, raise hand, chime", () => {
    expect(manualGroupOf({ manual_group: [{ target: "oled", kind: "display" }, { target: "speaker", kind: "voice" }] }))
      .toEqual({ plan: [{ target: "oled", kind: "display" }, { target: "speaker", kind: "voice" }], fromService: true });
    expect(manualGroupOf({ video_preview_url: null })).toEqual({ plan: DEFAULT_MANUAL_GROUP, fromService: false });
    expect(manualGroupOf(null).plan).toHaveLength(3);
  });

  it("one output not ready: the group stays usable and says what will be skipped; its own button is disabled", () => {
    const rows = signals({ oled: "ready", servo: "not_initialized", speaker: "ready" });
    expect(targetReason("all", rows)).toBeNull();
    expect(skipNote(groupReadiness(DEFAULT_MANUAL_GROUP, rows))).toBe("舵机未就绪，将跳过");
    expect(targetReason("servo", rows)).toContain("未初始化");
    expect(targetReason("oled", rows)).toBeNull();
  });

  it("every planned output not ready: the group is disabled with the reason", () => {
    const rows = signals({ oled: "not_initialized", servo: "not_initialized", speaker: "unavailable" });
    expect(targetReason("all", rows)).toBe("屏幕未初始化、舵机未初始化、扬声器不可用，整组不可用。");
    expect(skipNote(groupReadiness(DEFAULT_MANUAL_GROUP, rows))).toBeNull();
  });

  it("follows the plan: a voice item on the speaker is skipped with it", () => {
    const plan = [...DEFAULT_MANUAL_GROUP, { target: "speaker", kind: "voice" }];
    const readiness = groupReadiness(plan, signals({ oled: "ready", servo: "ready", speaker: "not_initialized" }));
    expect(readiness.skipped).toHaveLength(2);
    expect(skipNote(readiness)).toBe("扬声器未就绪，将跳过");
  });

  it("a skipped output shows why in place", () => {
    expect(renderToStaticMarkup(<OutcomeText outcome="skipped" error="not_initialized" />)).toContain("跳过（未初始化）");
  });
});

describe("8. endpoint trouble around the trigger block", () => {
  it("action log unavailable: a note, the block stays usable", () => {
    expect(blockNotes({ actionsPhase: "unavailable", devicesLoaded: true, main: undefined, signals: [] }))
      .toEqual(["动作记录暂时读取不到，触发后可能看不到结果。"]);
  });

  it("2. the last device read failed: locked even with cached data", () => {
    const main = adaptDevices({ devices: [{ device_id: "main", status: "online" }], signals: [] }).devices[0];
    const base = { actionsPhase: "ready", devicesLoaded: true, main, signals: [] };
    for (const phase of ["unavailable", "error", "missing"]) {
      expect(devicesStatusFailing({ ...base, devicesPhase: phase })).toBe(true);
      expect(blockReason({ ...base, devicesPhase: phase })).toBe(DEVICES_FAILING_TEXT);
    }
    expect(blockReason({ ...base, devicesLoaded: false, devicesPhase: "unavailable" })).toBe(DEVICES_FAILING_TEXT);
    expect(blockReason({ ...base, devicesLoaded: false, devicesPhase: "loading" })).toBe("正在读取设备状态。");
    expect(devicesStatusFailing({ ...base, devicesPhase: "ready" })).toBe(false);
  });

  it("2. stream down and devices not confirmed for more than two polls: locked; fresh or stream open: not", () => {
    const base = { actionsPhase: "ready", devicesLoaded: true, devicesPhase: "ready", main: undefined, signals: [], now: NOW };
    expect(devicesStatusFailing({ ...base, streamOpen: false, devicesUpdatedAt: NOW - 10_001 })).toBe(true);
    expect(devicesStatusFailing({ ...base, streamOpen: false, devicesUpdatedAt: NOW - 9_000 })).toBe(false);
    expect(devicesStatusFailing({ ...base, streamOpen: true, devicesUpdatedAt: NOW - 60_000 })).toBe(false);
  });
});

describe("7. the decision row marker and the detail title", () => {
  const decision = (results: [string, string | null][]) => ({
    decision_id: "d1", emitted: true, action: "suggest_break",
    actions: results.map(([result, error], i) => row(`a${i}`, ["oled", "servo", "speaker"][i], ["display", "gesture", "sound"][i], result, { error, trigger: "decision", decision_id: "d1" })),
  }) as unknown as DecisionRecord;

  it("counts only ok as success; a failure is a red square, skips are named", () => {
    const html = renderToStaticMarkup(<ActionMark decision={decision([["ok", null], ["failed", "busy"], ["skipped", "previous_action_failed"]])} now={NOW} />);
    expect(html).toContain("am-bad");
    expect(html).toContain("om-failed");
    expect(html).toContain("1/3");
    expect(html).toContain("发出 3 个动作：1 成功，1 失败，1 跳过");
  });

  it("only skips (no failure): a neutral mark", () => {
    const html = renderToStaticMarkup(<ActionMark decision={decision([["ok", null], ["skipped", "not_initialized"]])} now={NOW} />);
    expect(html).toContain("am-muted");
    expect(html).toContain("om-skipped");
    expect(html).toContain("1/2");
  });

  it("all ok: green, the plain count", () => {
    const html = renderToStaticMarkup(<ActionMark decision={decision([["ok", null], ["ok", null]])} now={NOW} />);
    expect(html).toContain("am-ok");
    expect(html).toContain("发出 2 个动作：2 成功");
  });

  it("the detail title spells out the counts", () => {
    const html = renderToStaticMarkup(<DecisionDetail decision={decision([["ok", null], ["failed", "busy"], ["skipped", "previous_action_failed"]]) as never} now={NOW} />);
    expect(html).toContain("1 成功，1 失败，1 跳过");
  });

  it("counts helpers", () => {
    const s = summarizeActions([rec("a", "oled", "display", "timeout"), rec("b", "oled", "display", "skipped")], NOW);
    expect(countsText(s)).toBe("1 超时，1 跳过");
    expect(summaryTone(s)).toBe("bad");
  });
});
