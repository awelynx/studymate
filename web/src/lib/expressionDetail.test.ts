import { describe, expect, it } from "vitest";
import { actuatorParts, adaptActuatorSummary, detailLine, detailText, emptyActionState, applyActions, adaptActionEvent } from "./actions";

describe("expression details in Chinese", () => {
  it("maps expression:blink / happy / tired and leaves unknown values as recorded", () => {
    expect(detailText("expression:blink")).toBe("表情：眨眼");
    expect(detailText("expression:happy")).toBe("表情：开心");
    expect(detailText("expression:tired")).toBe("表情：困倦");
    expect(detailText("expression:sleepy")).toBe("expression:sleepy");
    expect(detailText("expression:toString")).toBe("expression:toString");
    expect(detailText("该休息了\n站起来走走")).toBe("该休息了\n站起来走走");
    expect(detailText(null)).toBeNull();
    expect(detailLine("expression:tired")).toBe("表情：困倦");
    expect(detailLine("该休息了\n站起来走走")).toBe("该休息了 / 站起来走走");
  });

  it("uses the same words for the output row of the signal table", () => {
    const record = adaptActionEvent(7, { action_id: "a1", target: "main", kind: "display", detail: "expression:happy", ts_ms: 1_000, result: "ok" });
    expect(record).not.toBeNull();
    const state = applyActions(emptyActionState(), [record!]);
    const parts = actuatorParts("main", adaptActuatorSummary({ last_kind: "display", last_result: "ok", last_ts_ms: 1_000 }), state);
    expect(parts?.what).toBe("显示「表情：开心」");
  });
});
