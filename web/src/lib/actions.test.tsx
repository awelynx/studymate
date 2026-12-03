import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { ApiError } from "../api/client";
import {
  ACTION_TIMEOUT_MS, RESULT_MARGIN_MS, actionName, detailLine, resultWaitMs, actionsForDecision, actionsOf, actuatorParts, adaptAction, adaptActionEvent,
  adaptActionPage, adaptActuatorSummary, adaptTriggerResult, applyActions, emptyActionState, errorText, filterActions,
  formatMs, freezeActions, groupActions, holdNewerActions, outcomeOf, summarizeActions, triggerErrorOf,
} from "./actions";
import { adaptDevices, isAbnormal, isStale, rowState, signalAge } from "./devices";
import { clearDecisionRequest, decisionRequest, hrefForDecision, parseHash } from "./route";
import { DecisionDetail } from "../sections/DecisionDetail";

const NOW = 1_800_000_000_000;

const wire = (extra: Record<string, unknown> = {}) => ({
  action_id: "a1", ts_ms: NOW - 5000, target: "oled", kind: "display", trigger: "decision", decision_id: "d1",
  group_id: "g1", result: "ok", error: null, duration_ms: 420, detail: "该休息了", timeout_ms: 20_000, ...extra,
});

describe("adaptAction", () => {
  it("reads every field and keeps the raw row", () => {
    const action = adaptAction(wire(), 7)!;
    expect(action).toMatchObject({
      id: "a1", seq: 7, tsMs: NOW - 5000, target: "oled", kind: "display", trigger: "decision", decisionId: "d1",
      groupId: "g1", result: "ok", error: null, durationMs: 420, detail: "该休息了", timeoutMs: 20_000,
    });
    expect(action.raw).toEqual(wire());
  });

  it("drops rows without id, time or target; null for missing optional fields", () => {
    expect(adaptAction({ ts_ms: 1, target: "oled" })).toBeNull();
    expect(adaptAction({ action_id: "x", target: "oled" })).toBeNull();
    expect(adaptAction({ action_id: "x", ts_ms: 1 })).toBeNull();
    const bare = adaptAction({ action_id: "x", ts_ms: 1, target: "servo" })!;
    for (const key of ["kind", "trigger", "decisionId", "groupId", "result", "error", "durationMs", "detail", "timeoutMs"] as const) {
      expect(bare[key]).toBeNull();
    }
  });

  it("accepts the older draft where kind named the output", () => {
    expect(adaptAction({ action_id: "x", ts_ms: 1, kind: "speaker" })).toMatchObject({ target: "speaker", kind: null });
  });

  it("names actions as 目标 · 类型 and keeps unknown codes", () => {
    expect(actionName({ target: "speaker", kind: "voice" })).toBe("扬声器 · 语音");
    expect(actionName({ target: "servo", kind: "gesture" })).toBe("舵机 · 举手");
    expect(actionName({ target: "oled", kind: null })).toBe("屏幕");
    expect(actionName({ target: "lamp", kind: "blink" })).toBe("lamp · blink");
  });

  it("explains busy and expired, other errors as sent", () => {
    expect(errorText("busy")).toContain("正忙");
    expect(errorText("expired")).toContain("过期");
    expect(errorText("i2c_nack")).toBe("i2c_nack");
    expect(errorText(null)).toBeNull();
  });

  it("formats durations", () => {
    expect(formatMs(420)).toBe("420 ms");
    expect(formatMs(1530)).toBe("1.5 秒");
    expect(formatMs(null)).toBe("—");
  });
});

describe("pages and events", () => {
  it("reads a page with as_of_seq and cursor; every row is current at as_of_seq", () => {
    const page = adaptActionPage({ as_of_seq: 40, actions: [wire(), { bad: true }], next_cursor: "c2" });
    expect(page.asOfSeq).toBe(40);
    expect(page.nextCursor).toBe("c2");
    expect(page.actions).toHaveLength(1);
    expect(page.actions[0].seq).toBe(40);
  });

  it("accepts a bare array", () => {
    expect(adaptActionPage([wire()]).actions).toHaveLength(1);
  });

  it("reads the stream event as the row or {action: row}", () => {
    expect(adaptActionEvent(9, wire())).toMatchObject({ id: "a1", seq: 9 });
    expect(adaptActionEvent(9, { action: wire() })).toMatchObject({ id: "a1", seq: 9 });
    expect(adaptActionEvent(9, { nothing: 1 })).toBeNull();
  });
});

describe("applyActions: one row per action_id, newer seq wins", () => {
  const sent = adaptAction(wire({ result: null, duration_ms: null }), 10)!;
  const done = adaptAction(wire({ result: "failed", error: "busy" }), 11)!;

  it("updates the sent row in place when its end arrives", () => {
    let state = applyActions(emptyActionState(), [sent]);
    expect(outcomeOf(actionsOf(state)[0], NOW)).toBe("running");
    state = applyActions(state, [done]);
    expect(actionsOf(state)).toHaveLength(1);
    expect(actionsOf(state)[0]).toMatchObject({ result: "failed", error: "busy", seq: 11 });
  });

  it("ignores an older copy and never goes back from finished to running", () => {
    const state = applyActions(emptyActionState(), [done]);
    expect(applyActions(state, [sent])).toBe(state);
    // Even a later seq without a result does not undo the end.
    expect(applyActions(state, [{ ...sent, seq: 50 }])).toBe(state);
  });

  it("a GET page older than the stream does not overwrite it; a newer one does", () => {
    const state = applyActions(emptyActionState(), [done]);
    expect(applyActions(state, adaptActionPage({ as_of_seq: 10, actions: [wire({ result: "ok" })] }).actions)).toBe(state);
    const next = applyActions(state, adaptActionPage({ as_of_seq: 12, actions: [wire({ result: "ok" })] }).actions);
    expect(actionsOf(next)[0].result).toBe("ok");
  });

  it("trigger-response copies (no seq) only fill gaps", () => {
    const response = adaptTriggerResult({ group_id: "g9", actions: [wire({ action_id: "m1", result: null })], min_interval_ms: 3000 });
    expect(response).toMatchObject({ groupId: "g9", minIntervalMs: 3000 });
    const fromStream = adaptAction(wire({ action_id: "m1", result: "ok" }), 20)!;
    const state = applyActions(emptyActionState(), [fromStream]);
    expect(applyActions(state, response.actions)).toBe(state);
    const filled = applyActions(emptyActionState(), response.actions);
    expect(actionsOf(filled)[0].seq).toBeNull();
    expect(actionsOf(applyActions(filled, [fromStream]))[0].result).toBe("ok");
  });

  it("a running action becomes 「未收到结果」 after its own timeout_ms plus a margin", () => {
    const running = { result: null, tsMs: NOW, timeoutMs: 12_000, kind: "display" };
    expect(outcomeOf(running, NOW + 12_000 + RESULT_MARGIN_MS)).toBe("running");
    expect(outcomeOf(running, NOW + 12_000 + RESULT_MARGIN_MS + 1)).toBe("no_result");
  });

  it("without timeout_ms it falls back to the service deadline per kind: 20 s, voice 30 s", () => {
    expect(resultWaitMs({ timeoutMs: null, kind: "sound" })).toBe(ACTION_TIMEOUT_MS.sound + RESULT_MARGIN_MS);
    expect(resultWaitMs({ timeoutMs: null, kind: "voice" })).toBe(30_000 + RESULT_MARGIN_MS);
    expect(resultWaitMs({ timeoutMs: null, kind: null })).toBe(30_000 + RESULT_MARGIN_MS);
    const voice = { result: null, tsMs: NOW, timeoutMs: null, kind: "voice" };
    expect(outcomeOf(voice, NOW + 25_001)).toBe("running");
    expect(outcomeOf(voice, NOW + 35_001)).toBe("no_result");
  });

  it("shows the screen's two lines on one line in tables", () => {
    expect(detailLine("Short break?\n2-5 min")).toBe("Short break? / 2-5 min");
    expect(detailLine(null)).toBeNull();
  });
});

describe("groups, filter and holding new rows", () => {
  const rows = [
    adaptAction(wire({ action_id: "a1", ts_ms: NOW - 3000, target: "speaker", kind: "sound" }), 1)!,
    adaptAction(wire({ action_id: "a2", ts_ms: NOW - 3000, target: "oled" }), 1)!,
    adaptAction(wire({ action_id: "a3", ts_ms: NOW - 2900, target: "servo", kind: "gesture", result: "timeout" }), 1)!,
    adaptAction(wire({ action_id: "m1", ts_ms: NOW - 1000, trigger: "manual", decision_id: null, group_id: "g2" }), 1)!,
    adaptAction(wire({ action_id: "x1", ts_ms: NOW - 9000, group_id: null, decision_id: null }), 1)!,
  ];
  const state = applyActions(emptyActionState(), rows);

  it("groups by group_id, newest group first, items by time then 屏幕/舵机/扬声器", () => {
    const groups = groupActions(actionsOf(state));
    expect(groups.map((g) => g.key)).toEqual(["g:g2", "g:g1", "a:x1"]);
    expect(groups[1].items.map((a) => a.id)).toEqual(["a2", "a1", "a3"]);
    expect(groups[1]).toMatchObject({ trigger: "decision", decisionId: "d1" });
    expect(groups[0]).toMatchObject({ trigger: "manual", decisionId: null });
  });

  it("「只看失败」 keeps failed, timed-out and unanswered rows only", () => {
    const failing = filterActions(actionsOf(state), { problemsOnly: true }, NOW);
    expect(failing.map((a) => a.id)).toEqual(["a3"]);
    expect(summarizeActions(groupActions(actionsOf(state))[1].items, NOW)).toMatchObject({ total: 3, ok: 2, timeout: 1, problems: 1, running: 0 });
  });

  it("holds actions that arrive while reading; updates of shown rows and older pages still show", () => {
    const shown = actionsOf(state);
    const cutoff = freezeActions(shown);
    const later = applyActions(state, [
      adaptAction(wire({ action_id: "n1", ts_ms: NOW, group_id: "g3" }), 2)!,
      adaptAction(wire({ action_id: "a3", ts_ms: NOW - 2900, target: "servo", kind: "gesture", result: "ok" }), 2)!,
      adaptAction(wire({ action_id: "old", ts_ms: NOW - 60_000, group_id: null }), 2)!,
    ]);
    const { shown: visible, held } = holdNewerActions(actionsOf(later), cutoff);
    expect(held).toBe(1);
    expect(visible.map((a) => a.id)).not.toContain("n1");
    expect(visible.find((a) => a.id === "a3")!.result).toBe("ok");
    expect(visible.map((a) => a.id)).toContain("old");
    expect(holdNewerActions(actionsOf(later), null).held).toBe(0);
  });
});

describe("actions of a decision", () => {
  it("is null when the decision has no actions field", () => {
    expect(actionsForDecision({ decision_id: "d9" })).toBeNull();
  });

  it("reads the decision's own actions array, in order", () => {
    const decision = { decision_id: "d1", actions: [wire({ action_id: "a2", ts_ms: NOW, target: "servo", kind: "gesture", result: null }), wire({ result: "ok" })] };
    const list = actionsForDecision(decision)!;
    expect(list.map((a) => [a.id, a.result])).toEqual([["a1", "ok"], ["a2", null]]);
  });

  it("the detail shows the 「动作」 block only when there are actions", () => {
    const base = { decision_id: "d1", action: "suggest_break", emitted: true };
    expect(renderToStaticMarkup(<DecisionDetail decision={base} />)).not.toContain("动作 <");
    expect(renderToStaticMarkup(<DecisionDetail decision={{ ...base, actions: [] }} />)).not.toContain("action-mini");
    const html = renderToStaticMarkup(<DecisionDetail decision={{ ...base, actions: [wire(), wire({ action_id: "a2", target: "speaker", kind: "sound", result: "failed", error: "busy" })] }} now={NOW} />);
    expect(html).toContain("action-mini");
    expect(html).toContain("屏幕 · 显示");
    expect(html).toContain("扬声器 · 提示音");
    expect(html).toContain("1 成功，1 失败");
    expect(html).toContain("主板正忙");
  });
});

describe("output rows in the signal table", () => {
  const answer = (mainStatus: string, actuator: Record<string, unknown>) => adaptDevices({
    as_of_seq: 5,
    devices: [{ device_id: "main", status: mainStatus }],
    signals: [{
      signal_id: "oled", device_id: "main", placeholder: false, status: "ready", stale_after_s: null, ts_ms: NOW - 100_000,
      summary: { last_kind: "display", last_result: "ok", last_ts_ms: NOW - 100_000 }, ...actuator,
    }],
  });

  it("reads the last action summary and counts as 「实测」 without data_origin", () => {
    const oled = answer("online", {}).signals.find((s) => s.id === "oled")!;
    expect(oled.placeholder).toBe(false);
    expect(oled.actuator).toEqual({ lastKind: "display", lastResult: "ok", lastTsMs: NOW - 100_000 });
    expect(oled.origin).toBe("real");
  });

  it("is never stale and has no data age", () => {
    const oled = answer("online", {}).signals.find((s) => s.id === "oled")!;
    expect(isStale(oled, NOW + 3_600_000)).toBe(false);
    expect(signalAge(oled, NOW)).toBeNull();
  });

  it("ready and busy are normal; error and not_initialized count as abnormal", () => {
    const main = answer("online", {}).devices[0];
    for (const [status, state, abnormal] of [["ready", "ok", false], ["busy", "busy", false], ["error", "abnormal", true], ["not_initialized", "abnormal", true]] as const) {
      const oled = answer("online", { status }).signals.find((s) => s.id === "oled")!;
      expect(rowState(oled, main)).toBe(state);
      expect(isAbnormal(oled, main, NOW)).toBe(abnormal);
    }
  });

  it("unavailable or an offline board: shown as unavailable, the last action kept as 「上次」", () => {
    const model = answer("offline", { status: "unavailable" });
    const oled = model.signals.find((s) => s.id === "oled")!;
    expect(rowState(oled, model.devices[0])).toBe("offline");
    expect(oled.actuator?.lastKind).toBe("display");
    expect(isAbnormal(oled, model.devices[0], NOW)).toBe(true);
  });

  it("button stays a placeholder", () => {
    const button = answer("online", {}).signals.find((s) => s.id === "button")!;
    expect(button.placeholder).toBe(true);
    expect(button.actuator).toBeNull();
  });

  it("describes the last action with its content from the log", () => {
    const summary = adaptActuatorSummary({ last_kind: "display", last_result: "ok", last_ts_ms: NOW - 5000 });
    const state = applyActions(emptyActionState(), [adaptAction(wire(), 1)!]);
    expect(actuatorParts("oled", summary, state)).toEqual({ what: "显示「该休息了」", outcome: "ok" });
    expect(actuatorParts("oled", summary, emptyActionState())).toEqual({ what: "显示", outcome: "ok" });
    expect(actuatorParts("oled", adaptActuatorSummary(null), state)).toBeNull();
    const twoLines = applyActions(emptyActionState(), [adaptAction(wire({ detail: "Short break?\n2-5 min" }), 1)!]);
    expect(actuatorParts("oled", summary, twoLines)!.what).toBe("显示「Short break? / 2-5 min」");
  });
});

describe("trigger errors", () => {
  const error = (status: number, body: unknown) => new ApiError("POST", "/dashboard/actions/test", status, typeof body === "string" ? body : JSON.stringify(body));

  it("reads the code from {detail: {code}} and gives a Chinese line", () => {
    expect(triggerErrorOf(error(409, { code: "busy", message: "busy" }))).toMatchObject({ code: "busy", text: expect.stringContaining("上一个动作") });
    expect(triggerErrorOf(error(503, { code: "board_offline" })).text).toContain("主板离线");
    expect(triggerErrorOf(error(409, "board_unconfigured")).text).toContain("没有配置主板");
    expect(triggerErrorOf(error(409, { code: "not_initialized" })).text).toContain("没有初始化成功");
  });

  it("rate_limited carries retry_after_ms", () => {
    expect(triggerErrorOf(error(429, { code: "rate_limited", retry_after_ms: 1800 }))).toMatchObject({ code: "rate_limited", retryAfterMs: 1800 });
  });

  it("404 says the endpoint is missing; unknown codes use the message", () => {
    expect(triggerErrorOf(error(404, "Not Found")).text).toContain("还没有提供手动触发接口");
    expect(triggerErrorOf(error(500, { code: "weird", message: "板子说不行" })).text).toBe("板子说不行");
    expect(triggerErrorOf(error(409, { code: "servo_write_failed" })).text).toContain("舵机");
    expect(triggerErrorOf(error(409, { code: "new_code" })).text).toBe("动作没有成功（new_code）");
  });

  it("the contract's codes each have a line: 409 board_unconfigured/board_offline/busy/not_initialized, 429, 504", () => {
    for (const [status, code] of [[409, "board_unconfigured"], [409, "board_offline"], [409, "busy"], [409, "not_initialized"], [429, "rate_limited"], [504, "timeout"]] as const) {
      const failure = triggerErrorOf(new ApiError("POST", "/dashboard/actions/test", status, JSON.stringify({ code })));
      expect(failure.code).toBe(code);
      expect(failure.text).not.toContain("POST");
    }
  });
});

describe("decision link", () => {
  it("round-trips the decision id on the home page only", () => {
    expect(decisionRequest(hrefForDecision("d/1 x"))).toBe("d/1 x");
    expect(parseHash(hrefForDecision("d1")).page).toBe("home");
    expect(decisionRequest("#/devices?decision=d1")).toBeNull();
    expect(decisionRequest("#/")).toBeNull();
    expect(typeof clearDecisionRequest).toBe("function");
  });
});
