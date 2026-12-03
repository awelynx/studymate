import { describe, expect, it } from "vitest";
import type { Health } from "../api/types";
import { sourceCounts, sourceRows } from "./sources";
import { adaptDevices, sourceDevice } from "./devices";

const health = (sources: Health["sources"], extra: Partial<Health> = {}): Health => ({
  mode: "baseline", model_backend: "fake", model: null, model_fallback_reason: null, config_version: "c",
  profile_version: null, sources, slots: {}, tick_error: null, signal_seconds: 20, valid_seconds: 120, ...extra,
});

describe("sourceRows", () => {
  it("reads slot, type and origin from /health and applies the slot's threshold", () => {
    const rows = sourceRows(health({
      cam: { last_received_ms: 0, invalid_count: 0, slot: "personal", source_type: "http", data_origin: "real" },
      air: { last_received_ms: 0, invalid_count: 2, slot: "environment", source_type: "simulated", data_origin: "simulated" },
    }), 30_000);
    expect(rows.map((r) => [r.name, r.thresholdMs, r.stale, r.simulated])).toEqual([
      ["air", 120_000, false, true],
      ["cam", 20_000, true, false],
    ]);
  });

  it("leaves sources without a slot or without thresholds unjudged", () => {
    const rows = sourceRows(health({ sm: { last_received_ms: 0, invalid_count: 0 } }, { signal_seconds: undefined }), 1e9);
    expect(rows[0]).toMatchObject({ slot: null, sourceType: null, dataOrigin: null, thresholdMs: null, stale: false });
  });

  it("counts a source whose device is offline as 「离线」, never 「正常」, even with a fresh last_received_ms", () => {
    const model = adaptDevices({
      as_of_seq: 1,
      devices: [{ device_id: "main", status: "offline" }, { device_id: "local", kind: "host", status: "online" }],
      signals: [
        { signal_id: "co2_ppm", device_id: "main", source: "main" },
        { signal_id: "perception_snapshot", device_id: "local", source: "simulated_person" },
      ],
    });
    const rows = sourceRows(health({
      main: { last_received_ms: 29_000, invalid_count: 0, slot: "environment" },
      simulated_person: { last_received_ms: 29_000, invalid_count: 0, slot: "personal" },
      session_commands: { last_received_ms: 0, invalid_count: 0 },
    }), 30_000, (name) => sourceDevice(name, model.signals, model.devices));
    expect(rows.find((r) => r.name === "main")).toMatchObject({ deviceDown: true, stale: false, device: { deviceId: "main", status: "offline" } });
    expect(sourceCounts(rows)).toEqual({ ok: 1, stale: 0, down: 1, unknown: 1 });
  });

  it("without device information keeps the time-based judgement", () => {
    const rows = sourceRows(health({ main: { last_received_ms: 0, invalid_count: 0, slot: "environment" } }), 200_000);
    expect(sourceCounts(rows)).toEqual({ ok: 0, stale: 1, down: 0, unknown: 0 });
  });
});
