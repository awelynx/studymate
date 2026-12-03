import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { ApiError } from "../api/client";
import { adaptAction, answerKind, claimSummary, triggerErrorOf, type TriggerSummary } from "./actions";
import { adaptDevices } from "./devices";
import { cooldownLeftMs, lockReducer, lockedState } from "./trigger";
import {
  DEFAULT_PARAMS, buttonReason, charLabel, checkLine, cooldownText, displayReason, lineProblem, paramsBody, receiptOf,
  type ButtonState, type ReceiptInput,
} from "./manualControl";

// ManualTrigger reads the store; a plain object stands in (no requests, nothing reaches a board).
const store = vi.hoisted(() => ({ config: { value: null as Record<string, unknown> | null, error: null as string | null } }));
vi.mock("../store", () => ({
  useNow: () => 1_800_000_000_000,
  useStore: () => ({
    actions: { phase: "ready", state: { entries: {} } },
    addActions: () => undefined,
    config: { value: store.config.value, error: store.config.error },
    connection: { status: "open", since: 0 },
  }),
}));
const { ManualTrigger, OledPreview } = await import("../sections/Actions");

describe("screen text is checked in place", () => {
  it("counts characters as the service does (code points) and flags lines over 16", () => {
    expect(checkLine("Short break?")).toEqual({ count: 12, over: 0, foreign: [], ok: true });
    expect(checkLine("x".repeat(16)).ok).toBe(true);
    const long = checkLine("x".repeat(18));
    expect(long).toMatchObject({ count: 18, over: 2, ok: false });
    expect(lineProblem(long)).toBe("超出 2 个字符");
  });

  it("names the characters the screen cannot show, once each, and says what is allowed", () => {
    const check = checkLine("休息一下，休息");
    expect(check.foreign).toEqual(["休", "息", "一", "下", "，"]);
    expect(lineProblem(check)).toBe("「休」「息」「一」「下」 等 5 个字符屏幕显示不了，只能用英文字母、数字、空格和半角符号");
    expect(lineProblem(checkLine("Break？"))).toContain("「？」屏幕显示不了");
  });

  it("shows invisible characters by code point (full-width space, tab)", () => {
    expect(charLabel("　")).toBe("U+3000");
    expect(charLabel("\t")).toBe("U+0009");
    expect(lineProblem(checkLine("a　b"))).toContain("U+3000");
  });

  it("an emoji counts as one character, like the service", () => {
    expect(checkLine("ok 👍")).toMatchObject({ count: 4, foreign: ["👍"] });
  });

  it("both problems on one line are both said", () => {
    expect(lineProblem(checkLine(`${"x".repeat(16)}好`))).toBe("「好」屏幕显示不了，只能用英文字母、数字、空格和半角符号；超出 1 个字符");
  });

  it("the screen button's reason names the line", () => {
    expect(displayReason(["Hello", "World"])).toBeNull();
    expect(displayReason(["", ""])).toBeNull();
    expect(displayReason(["你好", "ok"])).toBe("第 1 行有屏幕显示不了的字符");
    expect(displayReason(["ok", "y".repeat(17)])).toBe("第 2 行超过 16 个字符");
    expect(displayReason(["你好", "y".repeat(17)])).toBe("第 1 行有屏幕显示不了的字符；第 2 行超过 16 个字符");
    expect(displayReason([`${"y".repeat(16)}好`, "ok"])).toBe("第 1 行有屏幕显示不了的字符且超过 16 个字符");
  });
});

describe("parameters per output", () => {
  it("each single output sends only its own parameters; 「整组提醒」 sends none", () => {
    expect(paramsBody("oled", DEFAULT_PARAMS)).toEqual({ display: { lines: ["Short break?", "2-5 min"], hold_s: 20 } });
    expect(paramsBody("servo", { ...DEFAULT_PARAMS, gestureSeconds: 0.5 })).toEqual({ gesture: { name: "raise_hand", hold_s: 0.5 } });
    expect(paramsBody("speaker", { ...DEFAULT_PARAMS, volumePercent: 35 })).toEqual({ sound: { name: "chime", volume: 0.35 } });
    expect(paramsBody("all", DEFAULT_PARAMS)).toEqual({});
  });
});

describe("why a button is disabled, written next to it", () => {
  const label = (target: string) => ({ oled: "屏幕", servo: "舵机", speaker: "扬声器", all: "整组提醒" })[target] ?? target;
  const open: ButtonState = { target: "oled", unlocked: true, blocked: false, running: null, coolingMs: 0, outputWhy: null, paramWhy: null };

  it("free to press: no reason", () => {
    expect(buttonReason(open, label)).toBeNull();
  });

  it("locked, running and cooling each have their own words", () => {
    expect(buttonReason({ ...open, unlocked: false }, label)).toBe("先打开「解锁」");
    expect(buttonReason({ ...open, running: "oled" }, label)).toBe("正在执行…");
    expect(buttonReason({ ...open, running: "all" }, label)).toBe("等整组提醒执行完");
    expect(buttonReason({ ...open, coolingMs: 1200 }, label)).toBe("冷却中");
    expect(buttonReason({ ...open, blocked: true }, label)).toBe("主板暂不可用，原因见上方");
  });

  it("lasting reasons win: an output not ready or bad text stays the reason after unlocking", () => {
    expect(buttonReason({ ...open, unlocked: false, outputWhy: "这个输出在主板上未初始化。" }, label)).toBe("这个输出在主板上未初始化");
    expect(buttonReason({ ...open, coolingMs: 500, paramWhy: "第 1 行有屏幕显示不了的字符" }, label)).toBe("第 1 行有屏幕显示不了的字符");
  });
});

describe("cooldown", () => {
  const T = 5_000_000;
  it("the local interval after a 200 counts down from min_interval_ms", () => {
    let state = lockReducer(lockedState(), { type: "unlock", now: T });
    state = lockReducer(state, { type: "start", target: "servo", now: T });
    state = lockReducer(state, { type: "finish", now: T + 100, cooldownMs: 3000 });
    expect(cooldownLeftMs(state, T + 1100)).toBe(2000);
    expect(cooldownText("interval", cooldownLeftMs(state, T + 1100), state.cooldownMs)).toBe("冷却中，两次触发至少间隔 3 秒，2.0 秒后可再触发");
    expect(cooldownLeftMs(state, T + 3100)).toBe(0);
  });

  it("a 429 waits for retry_after_ms and says the service asked for it", () => {
    const failure = triggerErrorOf(new ApiError("POST", "/dashboard/actions/test", 429, JSON.stringify({ code: "rate_limited", retry_after_ms: 2400 })));
    expect(failure).toMatchObject({ code: "rate_limited", retryAfterMs: 2400 });
    expect(answerKind(null, failure)).toBe("refused");
    expect(cooldownText("service", 2400, 2400)).toBe("服务要求稍等，2.4 秒后可再触发");
    expect(cooldownText("interval", 1250, 1500)).toBe("冷却中，两次触发至少间隔 1.5 秒，1.2 秒后可再触发");
  });
});

describe("422: parameters the service refused", () => {
  const detail = JSON.stringify([{ type: "string_too_long", loc: ["body", "display", "lines", 1], msg: "String should have at most 16 characters" }]);

  it("is an explicit refusal (nothing was sent), with where and what in words", () => {
    const failure = triggerErrorOf(new ApiError("POST", "/dashboard/actions/test", 422, detail));
    expect(failure.code).toBe("invalid_parameters");
    expect(failure.text).toBe("参数不合格，服务没有下发（屏幕 文字 第 2 行：String should have at most 16 characters）");
    expect(answerKind(null, failure)).toBe("refused");
  });

  it("a 422 without a readable body still reads as bad parameters", () => {
    const failure = triggerErrorOf(new ApiError("POST", "/dashboard/actions/test", 422, "Unprocessable Entity"));
    expect(failure).toMatchObject({ code: "invalid_parameters", text: "参数不合格，服务没有下发" });
  });
});

describe("receipts tell the outcomes apart", () => {
  const none = (title: string, tone: TriggerSummary["tone"] = "bad"): TriggerSummary => ({ tone, title, executed: false });
  const input = (extra: Partial<ReceiptInput>): ReceiptInput =>
    ({ kind: "refused", code: null, status: 409, errorText: null, deadline: false, summary: none("没有执行"), ...extra });

  it("success from the records", () => {
    const receipt = receiptOf(input({ kind: "answered", status: null, summary: { tone: "ok", title: "完成", executed: true } }));
    expect(receipt).toMatchObject({ kind: "done", badge: "成功", tone: "ok" });
    expect(receiptOf(input({ kind: "answered", summary: { tone: "bad", title: "整组部分执行：2 成功，1 失败", executed: true } })))
      .toMatchObject({ kind: "partial", badge: "部分执行", tone: "bad" });
    expect(receiptOf(input({ kind: "answered", summary: { tone: "bad", title: "失败（主板正忙）", executed: true } })))
      .toMatchObject({ kind: "failed", badge: "失败" });
  });

  it("422 bad parameters", () => {
    const receipt = receiptOf(input({ code: "invalid_parameters", status: 422, errorText: "参数不合格，服务没有下发（屏幕 保持时长）" }));
    expect(receipt).toMatchObject({ kind: "invalid", badge: "参数错误", tone: "bad", title: "参数不合格，服务没有下发（屏幕 保持时长）" });
    expect(receipt.hint).toContain("主板没有动");
  });

  it("429 too frequent", () => {
    expect(receiptOf(input({ code: "rate_limited", status: 429 }))).toMatchObject({ kind: "rate_limited", badge: "太频繁", tone: "warn" });
  });

  it("no action key on the service", () => {
    const receipt = receiptOf(input({ code: "board_unconfigured" }));
    expect(receipt).toMatchObject({ kind: "unconfigured", badge: "未配置", tone: "bad" });
    expect(receipt.hint).toContain("uv run sm devices find");
  });

  it("network failure (no HTTP answer) is not the same as a late or broken answer", () => {
    const network = triggerErrorOf(new ApiError("POST", "/dashboard/actions/test", null, "Failed to fetch"));
    expect(answerKind(null, network)).toBe("unknown");
    expect(receiptOf(input({ kind: "unknown", code: network.code, status: network.status, errorText: network.text, summary: none("结果不明，请看动作记录", "warn") })))
      .toMatchObject({ kind: "network", badge: "网络失败", tone: "warn" });
    expect(receiptOf(input({ kind: "unknown", status: null, deadline: true, summary: none("结果不明", "warn") })))
      .toMatchObject({ kind: "unknown", badge: "结果不明", title: "等待超时，结果不明" });
    expect(receiptOf(input({ kind: "unknown", status: 502, errorText: "bad gateway", summary: none("结果不明", "warn") })).title).toBe("服务返回 502，结果不明");
  });

  it("no answer does not claim the request never arrived; the log check that finds records replaces the receipt", () => {
    const network = triggerErrorOf(new ApiError("POST", "/dashboard/actions/test", null, "Failed to fetch"));
    const base = { kind: "unknown" as const, code: network.code, status: network.status, errorText: network.text, deadline: false };
    const plan = [{ target: "servo", kind: "gesture" }];
    const since = 1_800_000_000_000;
    const waiting = receiptOf({ ...base, summary: claimSummary({ kind: "unknown", group: false, records: [], errorText: network.text, plan, since }, since + 500) });
    expect(waiting).toMatchObject({ kind: "network", title: "没收到服务的回应", hint: "主板可能已经动作，正在补查动作记录。" });
    expect(waiting.title).not.toContain("没有送到");
    const found = adaptAction({
      action_id: "a1", ts_ms: since + 100, target: "servo", kind: "gesture", trigger: "manual", decision_id: null, group_id: "g1",
      result: "ok", error: null, duration_ms: 40, detail: "x", timeout_ms: 20_000, request_id: "p-1",
    }, null)!;
    const after = receiptOf({ ...base, summary: claimSummary({ kind: "unknown", group: false, records: [found], errorText: network.text, plan, since }, since + 2000) });
    expect(after).toMatchObject({ kind: "done", badge: "成功", tone: "ok" });
  });

  it("other refusals keep their own explanation", () => {
    expect(receiptOf(input({ code: "busy", summary: none("没有执行，主板正在执行上一个动作，稍后再试") })))
      .toMatchObject({ kind: "refused", badge: "被拒绝", title: "没有执行，主板正在执行上一个动作，稍后再试" });
  });
});

describe("the block as rendered", () => {
  const devices = adaptDevices({
    devices: [{ device_id: "main", name: "主板", status: "online" }],
    signals: ["oled", "servo", "speaker"].map((id) => ({ signal_id: id, device_id: "main", placeholder: false, status: id === "speaker" ? "not_initialized" : "ready", summary: {} })),
  });
  const render = () => renderToStaticMarkup(
    <ManualTrigger main={devices.devices[0]} signals={devices.signals} devicesLoaded devicesPhase="ready" devicesUpdatedAt={1_800_000_000_000} />,
  );
  beforeEach(() => {
    store.config.value = { manual_actions_configured: true };
    store.config.error = null;
  });

  it("one card per output with its parameters in view; 「整组提醒」 is the primary button", () => {
    const html = render();
    expect(html).not.toContain("<details");
    expect(html).not.toContain("快速举手");
    expect(html.match(/class="mc-card"/g)).toHaveLength(3);
    expect(html).toMatch(/class="button trigger-button primary mc-primary"[^>]*>整组提醒/);
    expect(html).toContain("真实的主板会动起来");
    expect(html).toContain('id="mc-display-hold"');
    expect(html).toContain('id="mc-gesture-hold"');
    expect(html).toContain('id="mc-volume"');
  });

  it("locked: every disabled button says why beside it, never only in a title", () => {
    const html = render();
    expect(html).not.toMatch(/<button[^>]*title=/);
    expect(html.match(/class="mc-why small">先打开「解锁」/g)).toHaveLength(3);
    // The speaker is not initialized: its lasting reason shows even while locked.
    expect(html).toContain('id="mc-why-speaker" class="mc-why small">这个输出在主板上未初始化');
    expect(html).toContain("12/16");
  });

  it("without the action key the block explains instead of showing disabled controls", () => {
    store.config.value = { manual_actions_configured: false };
    const html = render();
    expect(html).toContain("服务没有主板的动作口令");
    expect(html).toContain("uv run sm devices find");
    expect(html).not.toContain("<button");
    expect(html).not.toContain("mc-card");
  });

  it("waits for configuration before exposing controls and shows a configuration read error", () => {
    store.config.value = null;
    expect(render()).toContain("加载中…");
    expect(render()).not.toContain("<button");
    store.config.error = "GET /dashboard/config 返回 503";
    expect(render()).toContain(store.config.error);
    expect(render()).not.toContain("<button");
  });

  it("keeps controls available with a legacy config that has no action key flag", () => {
    store.config.value = {};
    expect(render()).toContain('role="switch"');
  });
});

describe("OLED preview", () => {
  it("two rows of 16 cells; characters the screen cannot show are marked, extra length is counted", () => {
    const html = renderToStaticMarkup(<OledPreview lines={["Hi 你好", "x".repeat(18)]} />);
    expect(html.match(/class="oled-row"/g)).toHaveLength(2);
    expect(html.match(/class="oled-cell[^"]*"/g)).toHaveLength(32);
    expect(html.match(/class="oled-cell bad"/g)).toHaveLength(2);
    expect(html).toContain("+2");
    expect(html).toContain('<span class="oled-cell bad">?</span>');
    expect(html).toContain('aria-label="屏幕预览：第 1 行 Hi 你好，第 2 行 xxxxxxxxxxxxxxxxxx"');
  });
});
