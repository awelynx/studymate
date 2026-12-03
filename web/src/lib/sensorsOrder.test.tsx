import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { emptyDeviceState } from "./devices";

// The sensor summary reads the store; a plain object stands in (no requests).
vi.mock("../store", () => ({
  useNow: () => 1_800_000_000_000,
  useStore: () => ({
    snapshot: { value: { session_id: null, started_ms: null, state: {}, slots: {} }, loading: false },
    health: { value: null },
    readings: [],
    historyFrom: null,
    loadEnvironment: async () => undefined,
    devices: { state: emptyDeviceState() },
    interaction: { taps: [] },
  }),
}));
const { Sensors } = await import("../sections/Sensors");

describe("sensor summary order", () => {
  it("keeps the environment's empty line with the environment, above the accelerometer row", () => {
    const html = renderToStaticMarkup(<Sensors />);
    const tiles = html.indexOf('class="tiles"');
    // The chart's empty line (here: history still loading) is a plain 「empty」 block.
    const empty = html.indexOf('<div class="empty">');
    const motion = html.indexOf('id="accelerometer"');
    expect(tiles).toBeGreaterThan(-1);
    expect(empty).toBeGreaterThan(tiles);
    expect(motion).toBeGreaterThan(empty);
  });
});
