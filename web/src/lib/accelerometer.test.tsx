import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { adaptMotion, deviceClockText, formatG, magnitude, motionView, originMark } from "./accelerometer";
import { Accelerometer, shouldPoll, showsMeasured, timeLabel } from "../sections/Accelerometer";

// Replays of GET /dashboard/accelerometer as the contract writes them (synthetic values).
const VALID = { status: "valid", axes_g: [-0.33, -0.43, -0.91], device_ms: 123_000, ts_ms: 1_800_000_000_000, data_origin: "real" };
const OLD_FIRMWARE = { status: "valid", axes_g: [-0.33, -0.43, -0.91], device_ms: null, ts_ms: null, data_origin: "real" };

describe("accelerometer readings", () => {
  it("reads the three statuses and refuses a status that does not match its axes", () => {
    expect(adaptMotion(VALID)).toEqual({ status: "valid", axes: [-0.33, -0.43, -0.91], deviceMs: 123_000, sampleMs: 1_800_000_000_000, origin: "real" });
    expect(adaptMotion({ status: "warming_up", axes_g: null, device_ms: null, ts_ms: null, data_origin: "real" }))
      .toMatchObject({ status: "warming_up", deviceMs: null, sampleMs: null, origin: "real" });
    expect(adaptMotion({ status: "warming_up", axes_g: null })).toEqual({ status: "warming_up", axes: null, deviceMs: null, sampleMs: null, origin: null });
    expect(adaptMotion({ status: "unavailable", axes_g: null })).toEqual({ status: "unavailable", axes: null, deviceMs: null, sampleMs: null, origin: null });
    expect(adaptMotion({ status: "valid", axes_g: null })).toBeNull();
    expect(adaptMotion({ status: "warming_up", axes_g: [0, 0, 1] })).toBeNull();
    expect(adaptMotion({ status: "valid", axes_g: [0, 0] })).toBeNull();
    expect(adaptMotion("nope")).toBeNull();
  });

  it("computes the magnitude in the browser, about 1 g at rest", () => {
    expect(magnitude([-0.33, -0.43, -0.91])).toBeCloseTo(1.059, 3);
    expect(formatG(-0.33)).toBe("−0.33");
    expect(formatG(0.91)).toBe("+0.91");
    expect(formatG(-0.001)).toBe("+0.00");
    expect(formatG(1.0592, false)).toBe("1.06");
  });

  it("tells offline, no reading and a failed read apart", () => {
    expect(motionView({ mainStatus: "offline", reading: null, error: null })).toMatchObject({ phase: "offline", label: "主板离线", tone: "bad", axes: null });
    expect(motionView({ mainStatus: "never_seen", reading: null, error: null }).phase).toBe("offline");
    expect(motionView({ mainStatus: "unconfigured", reading: null, error: null })).toMatchObject({ phase: "none", label: "无读数" });
    expect(motionView({ mainStatus: null, reading: null, error: null }).phase).toBe("none");
    expect(motionView({ mainStatus: "online", reading: null, error: null })).toMatchObject({ phase: "none", reason: "正在读取…" });
    expect(motionView({ mainStatus: "online", reading: { status: "warming_up", axes: null, deviceMs: null, sampleMs: null, origin: null }, error: null }))
      .toMatchObject({ phase: "none", label: "无读数", reason: "传感器刚启动，正在预热" });
    expect(motionView({ mainStatus: "online", reading: { status: "unavailable", axes: null, deviceMs: null, sampleMs: null, origin: null }, error: null }))
      .toMatchObject({ phase: "failed", label: "读数失败", tone: "bad" });
    expect(motionView({ mainStatus: "online", reading: null, error: "motion_unsupported" }).reason).toContain("固件没有加速度接口");
    expect(motionView({ mainStatus: "online", reading: null, error: "motion_unavailable" }).phase).toBe("failed");
    expect(motionView({ mainStatus: "online", reading: null, error: "network" }).reason).toContain("没有得到回应");
    const live = motionView({ mainStatus: "online", reading: adaptMotion(VALID), error: null });
    expect(live).toMatchObject({ phase: "live", label: "实时", tone: "ok", reason: null });
    expect(live.magnitude).toBeCloseTo(1.059, 3);
  });

  it("renders as a row with its source mark; the taps line only where the page passes taps", () => {
    const html = renderToStaticMarkup(<Accelerometer mainStatus="offline" now={0} />);
    expect(html).toContain("三轴加速度");
    expect(html).toContain("主板 ADXL345");
    // Offline: nothing measured, so no 「实测」.
    expect(html).not.toContain("实测");
    expect(html).toContain("主板离线");
    expect(html).not.toContain("panel");
    expect(html).not.toContain("拍打");
    const withTaps = renderToStaticMarkup(<Accelerometer mainStatus="offline" now={0} taps={[]} />);
    expect(withTaps).toContain("拍打");
    expect(withTaps).toContain("打开页面后没有收到");
  });

  it("reads the board's sample time and its own clock; older firmware leaves both empty", () => {
    expect(adaptMotion(OLD_FIRMWARE)).toMatchObject({ status: "valid", deviceMs: null, sampleMs: null, origin: "real" });
    // Times are only meaningful with a valid sample; malformed values are dropped, not guessed.
    expect(adaptMotion({ ...VALID, device_ms: -1, ts_ms: 1.5 })).toMatchObject({ deviceMs: null, sampleMs: null });
    expect(adaptMotion({ ...VALID, device_ms: "123" })?.deviceMs).toBeNull();
    expect(deviceClockText(123_000)).toBe("主板时钟 123.0 秒");
    expect(deviceClockText(4_567)).toBe("主板时钟 4.6 秒");
  });

  it("labels the time 「采样」 with the board's time and 「收到」 only for a reading without it", () => {
    expect(timeLabel("live", true)).toBe("采样");
    expect(timeLabel("failed", true)).toBe("上次采样");
    expect(timeLabel("live", false)).toBe("收到");
    expect(timeLabel("offline", false)).toBe("上次收到");
  });

  it("marks the source from data_origin, and nothing when the field is missing", () => {
    expect(originMark("real")).toMatchObject({ text: "实测", tone: "neutral" });
    expect(originMark("simulated")).toMatchObject({ text: "模拟", tone: "sim" });
    expect(originMark("replay")).toMatchObject({ text: "回放", tone: "replay" });
    expect(originMark("bench")).toMatchObject({ text: "bench" });
    expect(originMark(null)).toBeNull();
    expect(adaptMotion({ status: "valid", axes_g: [0, 0, 1] })?.origin).toBeNull();
  });

  it("polls only while the board is online and the row is in view", () => {
    expect(shouldPoll(true, true)).toBe(true);
    expect(shouldPoll(true, false)).toBe(false);
    expect(shouldPoll(false, true)).toBe(false);
    expect(shouldPoll(false, false)).toBe(false);
  });

  it("shows the source mark only while readings come in", () => {
    expect(showsMeasured("live")).toBe(true);
    for (const phase of ["offline", "none", "failed"]) expect(showsMeasured(phase)).toBe(false);
    const warming = motionView({ mainStatus: "online", reading: { status: "warming_up", axes: null, deviceMs: null, sampleMs: null, origin: null }, error: null });
    expect(showsMeasured(warming.phase)).toBe(false);
  });
});
