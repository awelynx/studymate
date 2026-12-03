import { describe, expect, it } from "vitest";
import type { StreamEvent } from "../api/types";
import { addReadings, inRange, windowRange, type Reading } from "./sensors";

const NOW = 10_000_000;
const reading = (minutesAgo: number): Reading =>
  ({ id: `r${minutesAgo}`, ts: NOW - minutesAgo * 60_000, co2: 600, temperature: 22, humidity: 45 });

describe("time windows", () => {
  const readings = [90, 50, 11, 9, 1].map(reading);

  it("switches between 10 minutes, 1 hour and the current session", () => {
    expect(inRange(readings, windowRange("10m", NOW, null)!).map((r) => r.id)).toEqual(["r9", "r1"]);
    expect(inRange(readings, windowRange("1h", NOW, null)!).map((r) => r.id)).toEqual(["r50", "r11", "r9", "r1"]);
    const start = NOW - 20 * 60_000;
    expect(inRange(readings, windowRange("session", NOW, start)!).map((r) => r.id)).toEqual(["r11", "r9", "r1"]);
  });

  it("has no session window without a running session", () => {
    expect(windowRange("session", NOW, null)).toBeNull();
  });

  it("shows at least one minute for a session that just started", () => {
    expect(windowRange("session", NOW, NOW - 5_000)).toEqual([NOW - 60_000, NOW]);
  });
});

describe("addReadings", () => {
  const state = (id: string, ts: number, available = true): StreamEvent => ({
    seq: ts, ts_ms: ts, kind: "state", turn_id: null,
    data: { state: { environment_available: available, environment_event_id: id, environment_ts_ms: ts, co2_ppm: 700, temperature_c: 22, humidity_pct: 40 } },
  });

  it("keeps one point per reading and skips unavailable readings", () => {
    const result = addReadings([], [state("a", NOW - 2000), state("a", NOW - 2000), state("b", NOW - 1000, false)], 60_000, NOW);
    expect(result.map((r) => r.id)).toEqual(["a"]);
  });
});
