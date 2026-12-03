import { describe, expect, it } from "vitest";
import {
  REQUEST_REPLAY_MS, adaptTriggerResult, canRetrySame, claimRecords, claimSummary, clickBody, newRequestId,
} from "./actions";
import { receiptOf } from "./manualControl";

/**
 * POST /dashboard/actions/test as the contract describes request_id: the first valid request with a key runs a group
 * and is kept 60 s in memory; a repeat returns that same answer (same group_id and actions) with `replayed: true` and
 * runs nothing. `restart()` forgets every key, as the service does.
 */
function contractService() {
  const kept = new Map<string, { until: number; answer: Record<string, unknown> }>();
  let groups = 0;
  return {
    get executed() { return groups; },
    restart() { kept.clear(); },
    post(body: Record<string, unknown>, now: number): unknown {
      const key = typeof body.request_id === "string" ? body.request_id : null;
      const hit = key ? kept.get(key) : undefined;
      if (hit && hit.until > now) return { ...structuredClone(hit.answer), replayed: true };
      groups += 1;
      const answer: Record<string, unknown> = {
        group_id: `g${groups}`, min_interval_ms: 3000, replayed: false,
        actions: [{
          action_id: `a${groups}`, ts_ms: now + 5, target: String(body.target), kind: "display", trigger: "manual", decision_id: null,
          group_id: `g${groups}`, result: "ok", error: null, duration_ms: 40, detail: "expression:happy", timeout_ms: 5000, request_id: key,
        }],
      };
      if (key) kept.set(key, { until: now + 60_000, answer });
      return structuredClone(answer);
    },
  };
}

const plan = [{ target: "oled", kind: "display" }];

describe("retrying one click with its request_id", () => {
  it("sends the same body, gets the first result back, and the receipt shows it as that first result", () => {
    const service = contractService();
    const clickAt = 1_800_000_000_000;
    const requestId = newRequestId(() => 0.5, clickAt);
    const body = clickBody("oled", requestId, { expression: "happy" });
    // The first request ran on the board, but its answer was lost on the way back.
    service.post(body, clickAt);
    expect(canRetrySame("unknown", false, clickAt, clickAt + 4_000)).toBe(true);

    const retryAt = clickAt + 4_000;
    const retryBody = clickBody("oled", requestId, { expression: "happy" });
    expect(retryBody).toEqual(body);
    expect(retryBody.request_id).toBe(requestId);
    const answer = adaptTriggerResult(service.post(retryBody, retryAt));
    expect(service.executed).toBe(1);
    expect(answer.groupId).toBe("g1");
    expect(answer.replayed).toBe(true);

    const records = claimRecords({}, requestId, answer.actions);
    const summary = claimSummary({ kind: "answered", group: false, records, errorText: null, plan, since: clickAt }, retryAt);
    const receipt = receiptOf({ kind: "answered", code: null, status: null, errorText: null, deadline: false, summary });
    expect(receipt).toMatchObject({ kind: "done", badge: "成功" });
    expect(records).toHaveLength(1);
  });

  it("only the service's flag counts: a known group or early timestamps without it are not a replay", () => {
    const service = contractService();
    const first = service.post(clickBody("servo", "p-x", {}), 5_000) as Record<string, unknown>;
    // The same group_id and action_ids, times before the retry: the old heuristic would have called this a replay.
    const unflagged = adaptTriggerResult({ ...first, replayed: undefined });
    expect(unflagged.groupId).toBe("g1");
    expect(unflagged.replayed).toBe(false);
    expect(adaptTriggerResult({ ...first, replayed: "true" }).replayed).toBe(false);
    expect(adaptTriggerResult({ ...first, replayed: 1 }).replayed).toBe(false);
    const again = adaptTriggerResult(service.post(clickBody("servo", "p-x", {}), 9_000));
    expect(again.replayed).toBe(true);
  });

  it("after a restart the service forgets the key: the retry runs again and is not shown as the first result", () => {
    const service = contractService();
    service.post(clickBody("oled", "p-r", {}), 1_000);
    service.restart();
    const answer = adaptTriggerResult(service.post(clickBody("oled", "p-r", {}), 3_000));
    expect(service.executed).toBe(2);
    expect(answer.replayed).toBe(false);
    expect(answer.groupId).toBe("g2");
  });

  it("a retry whose first attempt never reached the service runs once and is not called a replay", () => {
    const service = contractService();
    const retryAt = 2_000_000;
    const answer = adaptTriggerResult(service.post(clickBody("speaker", "p-y", { sound: { name: "chime", volume: 0.2 } }), retryAt));
    expect(service.executed).toBe(1);
    expect(answer.replayed).toBe(false);
  });

  it("is offered only for an unknown answer with no records, and only well inside the service's 60 s window", () => {
    const since = 10_000;
    expect(REQUEST_REPLAY_MS).toBeLessThan(60_000);
    expect(canRetrySame("unknown", false, since, since + REQUEST_REPLAY_MS - 1)).toBe(true);
    expect(canRetrySame("unknown", false, since, since + REQUEST_REPLAY_MS)).toBe(false);
    expect(canRetrySame("unknown", true, since, since + 1_000)).toBe(false);
    expect(canRetrySame("answered", false, since, since + 1_000)).toBe(false);
    expect(canRetrySame("refused", false, since, since + 1_000)).toBe(false);
  });

  it("past the window the same key would run again, which is why the panel stops offering it", () => {
    const service = contractService();
    service.post(clickBody("oled", "p-z", {}), 0);
    service.post(clickBody("oled", "p-z", {}), 61_000);
    expect(service.executed).toBe(2);
  });
});

describe("retry copy", () => {
  it("does not promise the board stays still: the service forgets request ids when it restarts", async () => {
    const { REPLAYED_TEXT, RETRY_HINT } = await import("../sections/Actions");
    expect(REPLAYED_TEXT).toBe("这次请求已执行过，显示的是第一次的结果。");
    for (const text of [REPLAYED_TEXT, RETRY_HINT]) {
      expect(text).not.toContain("不会再动");
      expect(text).not.toContain("没有再动");
    }
    expect(RETRY_HINT).toContain("服务重启后可能再次执行");
    expect(RETRY_HINT).not.toMatch(/会再执行一次|一定/);
    expect(REPLAYED_TEXT).not.toMatch(/不会|保证/);
  });
});
