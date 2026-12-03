import { describe, expect, it } from "vitest";
import type { StreamEvent } from "../api/types";
import { chatStreamOutcome, chatTurns, runningTurn, turnProgress } from "./chat";

const ev = (seq: number, kind: string, data: Record<string, unknown> = {}, turn = 1): StreamEvent =>
  ({ seq, ts_ms: 10_000 + seq * 1000, kind, turn_id: turn, data });

describe("turnProgress", () => {
  it("follows the steps of a running turn", () => {
    const start = ev(1, "chat_start", { message: "hi" });
    let [turn] = chatTurns([start]);
    expect(turnProgress(turn)).toEqual({ label: "等待模型", stepStartedAt: 11_000, turnStartedAt: 11_000 });

    [turn] = chatTurns([start, ev(2, "chat_tool_call", { name: "get_state" })]);
    expect(turnProgress(turn)?.label).toBe("调用工具 get_state，等工具结果");
    expect(turnProgress(turn)?.stepStartedAt).toBe(12_000);

    [turn] = chatTurns([start, ev(2, "chat_tool_call", { name: "get_state" }), ev(3, "chat_tool_result", { name: "get_state" })]);
    expect(turnProgress(turn)?.label).toBe("已拿到 get_state 的结果，等待模型");
    expect(turnProgress(turn)?.stepStartedAt).toBe(13_000);
    expect(turnProgress(turn)?.turnStartedAt).toBe(11_000);

    [turn] = chatTurns([start, ev(4, "chat_text", { text: "好。" })]);
    expect(turnProgress(turn)?.label).toBe("正在输出回复");
  });

  it("uses the latest event by seq even when events arrive out of order", () => {
    const [turn] = chatTurns([ev(1, "chat_start"), ev(3, "chat_tool_result", { name: "a" }), ev(2, "chat_tool_call", { name: "a" })]);
    expect(turnProgress(turn)?.label).toBe("已拿到 a 的结果，等待模型");
  });

  it("returns null once the turn has ended, cancelled or failed", () => {
    for (const kind of ["chat_end", "chat_cancel", "chat_error"]) {
      const [turn] = chatTurns([ev(1, "chat_start"), ev(2, kind)]);
      expect(turnProgress(turn)).toBeNull();
    }
  });
});

describe("chatStreamOutcome", () => {
  it("treats a stream with only heartbeats as unconfirmed and unfinished", () => {
    expect(chatStreamOutcome([])).toEqual({ turnId: null, terminal: false });
  });

  it("reports a started turn that ended without a terminal event", () => {
    expect(chatStreamOutcome([ev(1, "chat_start", { message: "hi" }, 3), ev(2, "chat_tool_call", {}, 3)]))
      .toEqual({ turnId: 3, terminal: false });
  });

  it("reports a finished turn", () => {
    for (const kind of ["chat_end", "chat_error", "chat_cancel"]) {
      expect(chatStreamOutcome([ev(1, "chat_start", {}, 4), ev(2, kind, {}, 4)])).toEqual({ turnId: 4, terminal: true });
    }
  });
});

describe("runningTurn", () => {
  it("does not count an interrupted turn as running, so a retry leaves no stale indicator", () => {
    const turns = chatTurns([ev(1, "chat_start", {}, 1), ev(2, "chat_start", {}, 2), ev(3, "chat_end", {}, 2)]);
    expect(runningTurn(turns, new Set())?.id).toBe(1);
    expect(runningTurn(turns, new Set([1]))).toBeNull();
  });

  it("finds a new running turn after an interrupted one", () => {
    const turns = chatTurns([ev(1, "chat_start", {}, 1), ev(2, "chat_start", {}, 2)]);
    expect(runningTurn(turns, new Set([1]))?.id).toBe(2);
  });
});
