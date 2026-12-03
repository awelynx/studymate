import { describe, expect, it } from "vitest";
import {
  DEFAULT_STALE_MS, UNCONFIGURED_TEXT, adaptDeviceEvent, adaptDevices, applySnapshot, applyUpdate, devicesOf,
  emptyDeviceState, environmentSource, filterSignals, focusForSource, formatBytes, isAbnormal, isStale, mergeIntervals,
  offlineCount, offlineGaps, rowState, rssiLevel, signalAge, signalsOf, summaryText,
} from "./devices";
import { chartGaps } from "../components/LineChart";
import { parseHash, hrefFor } from "./route";
import { currentEnvironment, readingsFor } from "./sensors";

const NOW = 1_800_000_000_000;

const main = (extra: Record<string, unknown> = {}) => ({
  device_id: "main", name: "主板", model: "Feather ESP32 V2", kind: "board", status: "online",
  host: "studymate-main.local", port: 80, last_seen_ms: NOW - 1000, offline_since_ms: null, consecutive_failures: 0,
  attempts: 10, last_error: null, last_error_ms: null, hint: null, firmware_version: "0.3.1", uptime_s: 60,
  rssi_dbm: -58, free_heap_bytes: 180_000, wifi_reconnects: 0, ...extra,
});
const co2 = (extra: Record<string, unknown> = {}) => ({
  signal_id: "co2_ppm", device_id: "main", name: "CO₂", unit: "ppm", value: 812, summary: null, ts_ms: NOW - 2000,
  status: "valid", data_origin: "real", stale_after_s: 120, placeholder: false, last_value: null, last_ts_ms: null,
  source: "main_env", ...extra,
});
const full = (seq = 10) => ({
  as_of_seq: seq,
  devices: [main(), { device_id: "camera", name: "摄像头板", model: "XIAO ESP32-S3 Sense", status: "online" },
    { device_id: "local", name: "本机", kind: "host", status: "online" }],
  signals: [co2(), { signal_id: "camera_frame", device_id: "camera", summary: { width: 640, height: 480, fps: 12.5 }, ts_ms: NOW - 100,
    status: "valid", data_origin: "replay" }],
});

describe("adaptDevices", () => {
  it("reads a complete answer and orders devices main, camera, local", () => {
    const model = adaptDevices(full());
    expect(model.asOfSeq).toBe(10);
    expect(model.devices.map((d) => d.id)).toEqual(["main", "camera", "local"]);
    const device = model.devices[0];
    expect(device).toMatchObject({
      name: "主板", model: "Feather ESP32 V2", host: false, status: "online", address: "studymate-main.local:80",
      firmware: "0.3.1", rssiDbm: -58, freeHeapBytes: 180_000, failures: 0,
    });
    expect(model.devices[2].host).toBe(true);
    const signal = model.signals.find((s) => s.id === "co2_ppm")!;
    expect(signal).toMatchObject({ value: 812, unit: "ppm", origin: "real", staleAfterMs: 120_000, status: "valid", source: "main_env" });
    expect(model.signals.find((s) => s.id === "camera_frame")).toMatchObject({ summary: "640×480 · 12.5 fps", origin: "replay" });
  });

  it("adds the four not-yet-wired rows after the live ones when the service does not list them", () => {
    const ids = adaptDevices(full()).signals.map((s) => s.id);
    expect(ids).toEqual(["co2_ppm", "camera_frame", "oled", "servo", "speaker", "button"]);
    const oled = adaptDevices(full()).signals.find((s) => s.id === "oled")!;
    expect(oled).toMatchObject({ placeholder: true, value: null, tsMs: null, status: null, origin: null });
  });

  it("uses null for missing fields and the id for a missing name; never undefined or 0", () => {
    const model = adaptDevices({ devices: [{ device_id: "main", status: "online" }], signals: [{ signal_id: "co2_ppm" }] });
    const device = model.devices[0];
    expect(device.name).toBe("main");
    expect(device.model).toBeNull();
    for (const key of ["address", "lastSeenMs", "failures", "lastError", "firmware", "uptimeS", "rssiDbm", "freeHeapBytes", "wifiReconnects"] as const) {
      expect(device[key]).toBeNull();
    }
    const signal = model.signals.find((s) => s.id === "co2_ppm")!;
    expect(signal.deviceId).toBe("main");
    expect(signal.value).toBeNull();
    expect(signal.staleAfterMs).toBe(DEFAULT_STALE_MS.co2_ppm);
    expect(model.asOfSeq).toBe(0);
  });

  it("keeps unknown statuses as their code and drops entries without an id", () => {
    const model = adaptDevices({
      devices: [main({ status: "rebooting" }), { status: "online" }, null],
      signals: [co2({ status: "i2c_timeout" }), { device_id: "main" }],
    });
    expect(model.devices).toHaveLength(1);
    expect(model.devices[0].status).toBe("rebooting");
    expect(model.signals.find((s) => s.id === "co2_ppm")!.status).toBe("i2c_timeout");
  });

  it("keeps unknown devices and signals after the known ones", () => {
    const model = adaptDevices({
      devices: [{ device_id: "aux", status: "online" }, main()],
      signals: [{ signal_id: "lux", device_id: "aux", value: 120, ts_ms: NOW }, co2()],
    });
    expect(model.devices.map((d) => d.id)).toEqual(["main", "aux"]);
    expect(model.signals.find((s) => s.id === "lux")).toMatchObject({ name: "lux", value: 120, deviceId: "aux" });
  });

  it("does not take a garbage body for data", () => {
    expect(adaptDevices("nope")).toEqual({ asOfSeq: 0, devices: [], signals: [] });
  });
});

describe("offline devices never show an old value as current", () => {
  it("moves a value sent for an offline device into 「上次」", () => {
    const model = adaptDevices({
      as_of_seq: 1, devices: [main({ status: "offline", offline_since_ms: NOW - 60_000 })],
      signals: [co2({ value: 812, ts_ms: NOW - 61_000 })],
    });
    const signal = model.signals.find((s) => s.id === "co2_ppm")!;
    expect(signal.value).toBeNull();
    expect(signal.tsMs).toBeNull();
    expect(signal.lastValue).toBe(812);
    expect(signal.lastTsMs).toBe(NOW - 61_000);
    expect(rowState(signal, model.devices[0])).toBe("offline");
    expect(signalAge(signal, NOW)).toBeNull();
  });

  it("keeps the service's last_value", () => {
    const model = adaptDevices({
      devices: [main({ status: "offline" })], signals: [co2({ value: null, ts_ms: null, last_value: 790, last_ts_ms: NOW - 9000 })],
    });
    expect(model.signals.find((s) => s.id === "co2_ppm")).toMatchObject({ value: null, lastValue: 790, lastTsMs: NOW - 9000 });
  });

  it("drops current values when an event takes the device offline without sending signals", () => {
    let state = applySnapshot(emptyDeviceState(), adaptDevices(full(10)), NOW);
    state = applyUpdate(state, adaptDeviceEvent(11, { device: main({ status: "offline", offline_since_ms: NOW }) })!, NOW);
    const signal = signalsOf(state).find((s) => s.id === "co2_ppm")!;
    expect(signal.value).toBeNull();
    expect(signal.lastValue).toBe(812);
    expect(offlineCount(devicesOf(state))).toBe(1);
  });

  it("home tiles: no current value without an available reading from an online device", () => {
    const state = { environment_available: true, co2_ppm: 812, temperature_c: 23.4, humidity_pct: 45 };
    expect(currentEnvironment(state, "online")).toEqual({ co2: 812, temperature: 23.4, humidity: 45, missing: null });
    expect(currentEnvironment(state, null).co2).toBe(812);
    expect(currentEnvironment(state, "offline")).toEqual({ co2: null, temperature: null, humidity: null, missing: "offline" });
    expect(currentEnvironment(state, "never_seen").missing).toBe("not_connected");
    // The service says unavailable but still holds the last values: they are not current.
    expect(currentEnvironment({ ...state, environment_available: false }, "online"))
      .toEqual({ co2: null, temperature: null, humidity: null, missing: "no_reading" });
    // Missing values stay null, not 0.
    expect(currentEnvironment({ environment_available: true }, "online").co2).toBeNull();
  });
});

describe("data age and staleness", () => {
  const model = adaptDevices(full());
  const signal = model.signals.find((s) => s.id === "co2_ppm")!;

  it("counts from the sample time and turns stale past the service's threshold", () => {
    expect(signalAge(signal, NOW)).toBe(2000);
    expect(isStale(signal, NOW)).toBe(false);
    expect(isStale(signal, NOW - 2000 + 120_000)).toBe(false);
    expect(isStale(signal, NOW - 2000 + 120_001)).toBe(true);
  });

  it("falls back to the adapter constant without stale_after_s", () => {
    const frame = model.signals.find((s) => s.id === "camera_frame")!;
    expect(frame.staleAfterMs).toBe(DEFAULT_STALE_MS.camera_frame);
    expect(isStale(frame, NOW - 100 + DEFAULT_STALE_MS.camera_frame + 1)).toBe(true);
  });

  it("never marks placeholders or offline rows stale", () => {
    const oled = model.signals.find((s) => s.id === "oled")!;
    expect(isStale(oled, NOW + 10 ** 9)).toBe(false);
    expect(isAbnormal(oled, model.devices[0], NOW + 10 ** 9)).toBe(false);
  });
});

describe("ordering by seq", () => {
  it("ignores an older event that arrives after a newer one", () => {
    let state = applySnapshot(emptyDeviceState(), adaptDevices(full(10)), NOW);
    state = applyUpdate(state, adaptDeviceEvent(13, { device: main({ status: "offline" }) })!, NOW);
    state = applyUpdate(state, adaptDeviceEvent(12, { device: main({ status: "online" }) })!, NOW);
    expect(state.entries.main.device.status).toBe("offline");
    expect(state.entries.main.seq).toBe(13);
  });

  it("does not let a GET answer older than an applied event overwrite it, per device", () => {
    let state = applySnapshot(emptyDeviceState(), adaptDevices(full(10)), NOW);
    state = applyUpdate(state, adaptDeviceEvent(15, { device: main({ status: "offline" }) })!, NOW);
    const older = full(14);
    older.devices[1] = { ...older.devices[1], status: "offline" };
    state = applySnapshot(state, adaptDevices(older), NOW);
    expect(state.entries.main.device.status).toBe("offline"); // event 15 kept
    expect(state.entries.camera.device.status).toBe("offline"); // GET 14 is newer than camera's 10
  });

  it("applies a newer GET answer over an event", () => {
    let state = applyUpdate(emptyDeviceState(), adaptDeviceEvent(5, { device: main({ status: "offline" }) })!, NOW);
    state = applySnapshot(state, adaptDevices(full(6)), NOW);
    expect(state.entries.main.device.status).toBe("online");
  });

  it("replaces a device's signals when the event carries them", () => {
    let state = applySnapshot(emptyDeviceState(), adaptDevices(full(10)), NOW);
    state = applyUpdate(state, adaptDeviceEvent(11, { device: main(), signals: [co2({ value: 900, device_id: undefined })] })!, NOW);
    expect(signalsOf(state).find((s) => s.id === "co2_ppm")!.value).toBe(900);
  });

  it("records offline intervals for the chart and closes them when the device is back", () => {
    let state = applySnapshot(emptyDeviceState(), adaptDevices(full(10)), NOW);
    state = applyUpdate(state, adaptDeviceEvent(11, { device: main({ status: "offline", offline_since_ms: NOW - 60_000 }) })!, NOW);
    expect(offlineGaps(state, "main", NOW + 1000)).toEqual([{ from: NOW - 60_000, to: NOW + 1000 }]);
    state = applyUpdate(state, adaptDeviceEvent(12, { device: main({ status: "online", last_seen_ms: NOW + 5000 }) })!, NOW + 5000);
    expect(offlineGaps(state, "main", NOW + 9000)).toEqual([{ from: NOW - 60_000, to: NOW + 5000 }]);
  });
});

describe("filters", () => {
  const model = adaptDevices({
    as_of_seq: 1,
    devices: [main(), { device_id: "camera", status: "offline" }, { device_id: "local", kind: "host", status: "online" }],
    signals: [
      co2({ status: "warming_up" }),
      { signal_id: "temperature_c", device_id: "main", value: 23, ts_ms: NOW - 1000, status: "valid" },
      { signal_id: "humidity_pct", device_id: "main", value: null, ts_ms: null, status: "sensor_missing" },
      { signal_id: "camera_frame", device_id: "camera", summary: "640×480", ts_ms: NOW - 1000, status: "valid" },
      { signal_id: "perception_snapshot", device_id: "local", summary: "活动 投入", ts_ms: NOW - 60_000, status: "valid" },
    ],
  });

  it("filters by device", () => {
    const rows = filterSignals(model.signals, model.devices, { device: "local", abnormal: false }, NOW);
    expect(rows.map((s) => s.id)).toEqual(["perception_snapshot"]);
  });

  it("「只看异常」 keeps non-normal statuses, stale rows and offline devices, not placeholders", () => {
    const rows = filterSignals(model.signals, model.devices, { device: null, abnormal: true }, NOW);
    expect(rows.map((s) => s.id)).toEqual(["co2_ppm", "humidity_pct", "camera_frame", "perception_snapshot"]);
  });

  it("combines both", () => {
    const rows = filterSignals(model.signals, model.devices, { device: "main", abnormal: true }, NOW);
    expect(rows.map((s) => s.id)).toEqual(["co2_ppm", "humidity_pct"]);
  });
});

describe("small helpers", () => {
  it("rssi bars and words", () => {
    expect(rssiLevel(-45)).toEqual({ bars: 4, label: "强" });
    expect(rssiLevel(-60)).toEqual({ bars: 3, label: "强" });
    expect(rssiLevel(-65)).toEqual({ bars: 2, label: "中" });
    expect(rssiLevel(-70)).toEqual({ bars: 2, label: "中" });
    expect(rssiLevel(-82)).toEqual({ bars: 1, label: "弱" });
  });

  it("bytes", () => {
    expect(formatBytes(512)).toBe("512 B");
    expect(formatBytes(180_000)).toBe("175.8 KB");
    expect(formatBytes(6_912_004)).toBe("6.59 MB");
  });

  it("summaries", () => {
    expect(summaryText("12 fps")).toBe("12 fps");
    expect(summaryText({ activity: "pause", state_duration_seconds: 30.4 })).toBe("活动 停顿 · 持续 30 秒");
    expect(summaryText({})).toBeNull();
    expect(summaryText(null)).toBeNull();
  });

  it("source to focus target", () => {
    const signals = adaptDevices(full()).signals;
    expect(focusForSource("main_env", "environment", signals)).toBe("signal:main/co2_ppm");
    expect(focusForSource("other_air", "environment", signals)).toBe("signal:main/co2_ppm");
    expect(focusForSource("studymate_perception", "personal", signals)).toBe("signal:local/perception_snapshot");
    expect(focusForSource("session_commands", null, signals)).toBeNull();
  });

  it("unconfigured text default exists", () => {
    expect(UNCONFIGURED_TEXT).toContain("地址");
  });

  it("hash routes", () => {
    expect(parseHash("")).toEqual({ page: "home", focus: null });
    expect(parseHash("#/")).toEqual({ page: "home", focus: null });
    expect(parseHash("#/devices")).toEqual({ page: "devices", focus: null });
    expect(parseHash("#/devices/?focus=device%3Amain")).toEqual({ page: "devices", focus: "device:main" });
    expect(parseHash("#/?focus=x")).toEqual({ page: "home", focus: null });
    expect(parseHash(hrefFor("devices", "signal:main/co2_ppm")).focus).toBe("signal:main/co2_ppm");
  });
});

describe("chart gaps", () => {
  const reading = (ts: number) => ({ id: String(ts), ts, co2: 800, temperature: 23, humidity: 45 });
  it("marks offline intervals and other long pauses, and the stretch since the last reading", () => {
    const readings = [reading(0), reading(10_000), reading(400_000), reading(410_000)];
    const gaps = chartGaps(readings, [0, 1_000_000], [{ from: 500_000, to: 1_000_000 }], 120_000);
    expect(gaps).toEqual([
      { from: 10_000, to: 400_000, kind: "missing" },
      { from: 410_000, to: 500_000, kind: "missing" },
      { from: 500_000, to: 1_000_000, kind: "offline" },
    ]);
  });
  it("clips offline intervals to the window", () => {
    expect(chartGaps([], [100, 200], [{ from: 0, to: 150 }], 1000)).toEqual([{ from: 100, to: 150, kind: "offline" }]);
  });
});

describe("device_id + signal_id identify a row", () => {
  // Simulated environment: the three readings are attached to local; main keeps its own (offline) rows.
  const body = {
    as_of_seq: 20,
    devices: [
      main({ status: "offline", offline_since_ms: NOW - 600_000, offline_intervals: [{ from_ms: NOW - 600_000, to_ms: null }] }),
      { device_id: "camera", status: "unconfigured", offline_intervals: [] },
      { device_id: "local", kind: "host", status: "online", offline_intervals: [] },
    ],
    signals: [
      co2({ value: null, ts_ms: null, status: "offline", last_value: 640, last_ts_ms: NOW - 601_000, source: "main" }),
      { signal_id: "oled", device_id: "main", placeholder: true, status: "not_connected" },
      { signal_id: "servo", device_id: "main", placeholder: true, status: "not_connected" },
      { signal_id: "speaker", device_id: "main", placeholder: true, status: "not_connected" },
      { signal_id: "button", device_id: "main", placeholder: true, status: "not_connected" },
      { signal_id: "perception_snapshot", device_id: "local", status: "valid", ts_ms: NOW - 1000, data_origin: "simulated" },
      { signal_id: "co2_ppm", device_id: "local", name: "CO₂", unit: "ppm", value: 700, ts_ms: NOW - 2000, status: "valid",
        data_origin: "simulated", stale_after_s: 120, source: "simulator" },
    ],
  };

  it("keeps both CO₂ rows: main offline without data, local simulated with a value", () => {
    const model = adaptDevices(body);
    const rows = model.signals.filter((s) => s.id === "co2_ppm");
    expect(rows.map((s) => s.key)).toEqual(["main/co2_ppm", "local/co2_ppm"]);
    const [real, simulated] = rows;
    expect(real).toMatchObject({ value: null, lastValue: 640, origin: "real" });
    expect(rowState(real, model.devices[0])).toBe("offline");
    expect(simulated).toMatchObject({ value: 700, origin: "simulated", deviceId: "local" });
    expect(rowState(simulated, model.devices[2])).toBe("ok");
    expect(new Set(model.signals.map((s) => s.key)).size).toBe(model.signals.length);
  });

  it("does not add placeholder rows the service already returned", () => {
    const keys = adaptDevices(body).signals.filter((s) => s.placeholder).map((s) => s.key);
    expect(keys).toEqual(["main/oled", "main/servo", "main/speaker", "main/button"]);
  });

  it("survives the per-device state without one row replacing the other", () => {
    let state = applySnapshot(emptyDeviceState(), adaptDevices(body), NOW);
    const localEvent = {
      device: { device_id: "local", kind: "host", status: "online", offline_intervals: [] },
      signals: [{ signal_id: "co2_ppm", value: 710, ts_ms: NOW, status: "valid", data_origin: "simulated" }],
    };
    state = applyUpdate(state, adaptDeviceEvent(21, localEvent)!, NOW);
    const co2Rows = signalsOf(state).filter((s) => s.id === "co2_ppm");
    expect(co2Rows.map((s) => [s.key, s.value])).toEqual([["main/co2_ppm", null], ["local/co2_ppm", 710]]);
  });

  it("filters and focuses by device + signal", () => {
    const model = adaptDevices(body);
    expect(filterSignals(model.signals, model.devices, { device: "local", abnormal: false }, NOW).map((s) => s.key))
      .toEqual(["local/co2_ppm", "local/perception_snapshot"]);
    expect(filterSignals(model.signals, model.devices, { device: null, abnormal: true }, NOW).map((s) => s.key))
      .toEqual(["main/co2_ppm"]);
    expect(focusForSource("simulator", "environment", model.signals)).toBe("signal:local/co2_ppm");
    expect(focusForSource("unknown", "environment", model.signals, "local")).toBe("signal:local/co2_ppm");
  });

  it("reports the simulated source and the main board separately", () => {
    const state = applySnapshot(emptyDeviceState(), adaptDevices(body), NOW);
    const source = environmentSource(state);
    expect(source.deviceId).toBe("local");
    expect(source.origin).toBe("simulated");
    expect(source.main?.status).toBe("offline");
    const real = applySnapshot(emptyDeviceState(), adaptDevices(full()), NOW);
    expect(environmentSource(real)).toMatchObject({ deviceId: "main", origin: "real" });
  });

  it("draws only the in-use source's readings", () => {
    const r = (id: string, origin: "real" | "simulated" | null) => ({ id, ts: 0, co2: 1, temperature: 1, humidity: 1, origin });
    const readings = [r("a", "real"), r("b", "simulated"), r("c", null)];
    expect(readingsFor(readings, "simulated").map((x) => x.id)).toEqual(["b", "c"]);
    expect(readingsFor(readings, "real").map((x) => x.id)).toEqual(["a", "c"]);
    expect(readingsFor(readings, null)).toHaveLength(3);
  });
});

describe("offline_intervals", () => {
  it("merges overlapping and touching intervals and runs open ones to now", () => {
    expect(mergeIntervals([
      { from: 500, to: null }, { from: 100, to: 200 }, { from: 150, to: 300 }, { from: 300, to: 350 }, { from: 400, to: 400 },
    ], 1000)).toEqual([{ from: 100, to: 350 }, { from: 500, to: 1000 }]);
  });

  it("uses the service's intervals, including outages before the page opened, over observed changes", () => {
    const body = full(5);
    body.devices[0] = main({ offline_intervals: [{ from_ms: NOW - 7_200_000, to_ms: NOW - 7_000_000 }, { from_ms: NOW - 50_000, to_ms: NOW - 10_000 }] });
    const state = applySnapshot(emptyDeviceState(), adaptDevices(body), NOW);
    expect(offlineGaps(state, "main", NOW)).toEqual([
      { from: NOW - 7_200_000, to: NOW - 7_000_000 }, { from: NOW - 50_000, to: NOW - 10_000 },
    ]);
    expect(adaptDevices(body).devices[0].offlineIntervals).toHaveLength(2);
  });

  it("falls back to offline_since_ms and observed changes without the field", () => {
    let state = applySnapshot(emptyDeviceState(), adaptDevices(full(5)), NOW);
    expect(state.entries.main.device.offlineIntervals).toBeNull();
    state = applyUpdate(state, adaptDeviceEvent(6, { device: main({ status: "offline", offline_since_ms: NOW - 5000 }) })!, NOW);
    expect(offlineGaps(state, "main", NOW)).toEqual([{ from: NOW - 5000, to: NOW }]);
  });

  it("an empty list means no outages, not unknown", () => {
    const body = full(5);
    body.devices[0] = main({ status: "offline", offline_since_ms: NOW - 5000, offline_intervals: [] });
    const state = applySnapshot(emptyDeviceState(), adaptDevices(body), NOW);
    expect(offlineGaps(state, "main", NOW)).toEqual([]);
  });

  it("chart: 「离线」 wins where it overlaps a 「无数据」 pause", () => {
    const reading = (ts: number) => ({ id: String(ts), ts, co2: 800, temperature: 23, humidity: 45 });
    const gaps = chartGaps([reading(0), reading(1_000_000)], [0, 1_000_000], [{ from: 300_000, to: 600_000 }], 120_000);
    expect(gaps).toEqual([
      { from: 0, to: 300_000, kind: "missing" },
      { from: 300_000, to: 600_000, kind: "offline" },
      { from: 600_000, to: 1_000_000, kind: "missing" },
    ]);
  });
});

describe("contract statuses", () => {
  it("labels every signal status the contract lists", async () => {
    const { SIGNAL_STATUS } = await import("./devices");
    for (const code of ["valid", "warming_up", "crc_error", "sensor_missing", "camera_error", "stale", "offline", "never_seen", "unconfigured", "not_connected"]) {
      expect(SIGNAL_STATUS[code]).toBeDefined();
    }
  });
});

describe("idle camera frame", () => {
  const model = adaptDevices({
    as_of_seq: 3,
    devices: [{ device_id: "camera", status: "online", offline_intervals: [] }],
    signals: [{ signal_id: "camera_frame", device_id: "camera", status: "idle", ts_ms: NOW - 3_600_000,
      summary: { width: 160, height: 120, fps: null }, stale_after_s: 25, data_origin: "real" }],
  });
  const frame = model.signals.find((s) => s.id === "camera_frame")!;
  it("is never stale and never abnormal, however old its time is", async () => {
    const { SIGNAL_STATUS } = await import("./devices");
    expect(SIGNAL_STATUS.idle).toEqual({ label: "空闲，未在取流", tone: "muted" });
    expect(isStale(frame, NOW)).toBe(false);
    expect(rowState(frame, model.devices[0])).toBe("idle");
    expect(isAbnormal(frame, model.devices[0], NOW)).toBe(false);
    expect(filterSignals(model.signals, model.devices, { device: null, abnormal: true }, NOW)).toEqual([]);
  });
  it("a viewer makes it valid again, and then age counts", () => {
    const valid = adaptDevices({ ...{ as_of_seq: 4 }, devices: model.devices.map((d) => d.raw),
      signals: [{ signal_id: "camera_frame", device_id: "camera", status: "valid", ts_ms: NOW - 30_000, stale_after_s: 25 }] });
    expect(isStale(valid.signals.find((s) => s.id === "camera_frame")!, NOW)).toBe(true);
  });
});

describe("devices polling cadence", () => {
  it("polls every 5 s, also after a failure, and every 30 s while the endpoint is missing", async () => {
    const { devicesPollMs } = await import("./devices");
    expect(devicesPollMs("ready")).toBe(5000);
    expect(devicesPollMs("unavailable")).toBe(5000);
    expect(devicesPollMs("error")).toBe(5000);
    expect(devicesPollMs("loading")).toBe(5000);
    expect(devicesPollMs("missing")).toBe(30000);
  });
});

describe("chart: pause before the first reading", () => {
  const reading = (ts: number) => ({ id: String(ts), ts, co2: 800, temperature: 23, humidity: 45 });
  it("marks the start of the window up to the first reading, offline parts as offline", () => {
    expect(chartGaps([reading(500_000), reading(510_000)], [0, 520_000], [], 120_000))
      .toEqual([{ from: 0, to: 500_000, kind: "missing" }]);
    expect(chartGaps([reading(500_000), reading(510_000)], [0, 520_000], [{ from: 100_000, to: 200_000 }], 120_000)).toEqual([
      { from: 0, to: 100_000, kind: "missing" },
      { from: 100_000, to: 200_000, kind: "offline" },
      { from: 200_000, to: 500_000, kind: "missing" },
    ]);
    expect(chartGaps([reading(60_000)], [0, 100_000], [], 120_000)).toEqual([]);
  });
});
