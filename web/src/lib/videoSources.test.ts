import { describe, expect, it } from "vitest";
import { isReplay, optionText, parseSourceList, selectorState, switchOutcome, switchSettled, switchingLabel } from "./videoSources";

const list = {
  reachable: true, current_id: "camera:0", error: null,
  sources: [
    { id: "camera:0", kind: "camera", value: 0, label: "摄像头 0" },
    { id: "clip", kind: "file", value: "clips/demo.avi", label: "演示回放" },
    { id: "stream", kind: "http", value: "stream.example/live", label: "演示网络流" },
  ],
};

describe("parseSourceList", () => {
  it("reads the contract's list and keeps labels and values as given", () => {
    const parsed = parseSourceList(list);
    expect(parsed.current_id).toBe("camera:0");
    expect(parsed.sources.map(optionText)).toEqual(["摄像头 0（摄像头）", "演示回放（文件回放）", "演示网络流（网络流）"]);
    expect(parsed.sources[2].value).toBe("stream.example/live");
  });

  it("drops malformed entries and reads the unreachable shape", () => {
    expect(parseSourceList({ ...list, sources: [{ id: "x", kind: "ftp", label: "?" }, null, { kind: "camera" }] }).sources).toEqual([]);
    expect(parseSourceList({ reachable: false, current_id: null, sources: [], error: "perception_unavailable" }))
      .toEqual({ reachable: false, current_id: null, sources: [], error: "perception_unavailable", switching: false, switching_to: null });
    expect(parseSourceList(null).reachable).toBe(false);
  });
});

describe("selectorState", () => {
  it("disables the selector with a reason when it cannot switch", () => {
    expect(selectorState(parseSourceList(list), null)).toEqual({ disabled: false, reason: null });
    expect(selectorState(parseSourceList({ ...list, sources: list.sources.slice(0, 1) }), null).reason).toBe("只有一个视频源");
    expect(selectorState(parseSourceList({ reachable: false, sources: [], error: "perception_unavailable" }), null).reason)
      .toBe("感知程序不可达（perception_unavailable）");
  });
});

describe("switchOutcome", () => {
  it("refetches after success and after every kind of failure, keeping the reason", () => {
    expect(switchOutcome({ reachable: true, ok: true, current_id: "clip", error: null }, null)).toEqual({ ok: true, message: null, refetch: true });
    const failed = switchOutcome({ reachable: true, ok: false, current_id: "camera:0", error: "source_open_failed" }, null);
    expect(failed).toEqual({ ok: false, message: "新视频源打不开，已保留原来的源（source_open_failed）", refetch: true });
    expect(switchOutcome({ reachable: false, ok: false, current_id: null, error: "switch_timeout" }, null).message)
      .toBe("可能仍在切换，请刷新清单确认（switch_timeout）");
    expect(switchOutcome(null, "网络错误")).toEqual({ ok: false, message: "切换请求失败：网络错误", refetch: true });
  });
});

describe("isReplay", () => {
  it("is true for replay snapshots and file sources only", () => {
    expect(isReplay({ replay: true })).toBe(true);
    expect(isReplay({ source_kind: "file" })).toBe(true);
    expect(isReplay({ source_kind: "camera", replay: false })).toBe(false);
    // An explicit flag wins over the source kind.
    expect(isReplay({ source_kind: "file", replay: false })).toBe(false);
    expect(isReplay(null)).toBe(false);
  });
});

describe("switch progress from the list", () => {
  it("disables the selector while perception reports a switch, wherever it was started", () => {
    const busy = parseSourceList({ ...list, switching: true, switching_to: "clip" });
    expect(switchingLabel(busy)).toBe("演示回放");
    expect(selectorState(busy, null)).toEqual({ disabled: true, reason: "切换中…（演示回放）" });
  });

  it("disables the selector when perception drops out while the page is open", () => {
    expect(selectorState(parseSourceList({ reachable: false, sources: [], error: "perception_unavailable" }), null).disabled).toBe(true);
  });

  it("treats a late-finished switch as settled only once switching is over and current changed", () => {
    const failedAt = "camera:0";
    expect(switchSettled(parseSourceList({ ...list, current_id: "camera:0" }), failedAt)).toBe(false);
    expect(switchSettled(parseSourceList({ ...list, current_id: "clip", switching: true, switching_to: "clip" }), failedAt)).toBe(false);
    expect(switchSettled(parseSourceList({ ...list, current_id: "clip" }), failedAt)).toBe(true);
    expect(switchSettled(parseSourceList({ reachable: false, sources: [] }), failedAt)).toBe(false);
  });
});
