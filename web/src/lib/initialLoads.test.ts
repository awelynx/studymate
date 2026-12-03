import { describe, expect, it } from "vitest";
import { initialLoads } from "./initialLoads";

describe("initialLoads", () => {
  it("retries only the loads that failed when run again", async () => {
    const calls: string[] = [];
    let historyUp = false;
    const loads = initialLoads({
      state: async () => { calls.push("state"); return true; },
      history: async () => { calls.push("history"); return historyUp; },
      decisions: async () => { calls.push("decisions"); throw new Error("503"); },
    });
    await loads.run();
    expect(loads.pending()).toEqual(["history", "decisions"]);
    historyUp = true;
    await loads.run();
    expect(calls.filter((c) => c === "state")).toHaveLength(1);
    expect(calls.filter((c) => c === "history")).toHaveLength(2);
    expect(loads.pending()).toEqual(["decisions"]);
  });

  it("does not start a load twice while it is still in flight", async () => {
    let count = 0;
    let release!: () => void;
    const loads = initialLoads({ slow: () => { count += 1; return new Promise<boolean>((r) => { release = () => r(true); }); } });
    const first = loads.run();
    void loads.run();
    release();
    await first;
    expect(count).toBe(1);
  });
});
