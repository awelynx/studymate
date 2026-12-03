import { describe, expect, it } from "vitest";
import { previewSrc, videoState } from "./video";

const url = "http://127.0.0.1:9/preview.mjpg";
const status = (over: object) => ({ configured: true, reachable: true, last_frame_ms: 1, age_ms: 500, stalled: false, ...over });

describe("videoState", () => {
  it("is unconfigured without an address or when the service says so", () => {
    expect(videoState({ url: null, status: null, imgFailed: false, imgLoaded: false })).toBe("unconfigured");
    expect(videoState({ url, status: status({ configured: false, reachable: false }), imgFailed: false, imgLoaded: false })).toBe("unconfigured");
  });

  it("reports a stall even though the img still shows its last frame", () => {
    expect(videoState({ url, status: status({ stalled: true, age_ms: 4500 }), imgFailed: false, imgLoaded: true })).toBe("stalled");
  });

  it("reports an unreachable preview from the status or from a failed img", () => {
    expect(videoState({ url, status: status({ reachable: false }), imgFailed: false, imgLoaded: true })).toBe("unreachable");
    expect(videoState({ url, status: null, imgFailed: true, imgLoaded: false })).toBe("unreachable");
  });

  it("is live once the img loaded and the status is healthy, connecting before that", () => {
    expect(videoState({ url, status: status({}), imgFailed: false, imgLoaded: true })).toBe("live");
    expect(videoState({ url, status: status({}), imgFailed: false, imgLoaded: false })).toBe("connecting");
  });
});

describe("previewSrc", () => {
  it("keeps the configured address on the first mount and varies it on retries", () => {
    (globalThis as { window?: unknown }).window ??= { location: { href: "http://127.0.0.1:8743/" } };
    expect(previewSrc(url, 0)).toBe(url);
    expect(previewSrc(url, 2)).toBe("http://127.0.0.1:9/preview.mjpg?dashboard_retry=2");
    expect(previewSrc("http://127.0.0.1:9/p.mjpg?cam=1", 1)).toBe("http://127.0.0.1:9/p.mjpg?cam=1&dashboard_retry=1");
  });
});

describe("videoState when perception blocks the preview", () => {
  it("is blocked even if the img still has frames, so both layouts say the same", () => {
    expect(videoState({ url, status: status({}), imgFailed: false, imgLoaded: true, perceptionBlocks: true })).toBe("blocked");
    expect(videoState({ url: null, status: null, imgFailed: false, imgLoaded: false, perceptionBlocks: true })).toBe("unconfigured");
  });
});

describe("videoState without a status answer", () => {
  it("says 状态未知 instead of 已接入 when the status endpoint fails", () => {
    expect(videoState({ url, status: null, imgFailed: false, imgLoaded: true, statusError: "503" })).toBe("unknown");
    expect(videoState({ url: null, status: null, imgFailed: false, imgLoaded: false, statusError: "503" })).toBe("unconfigured");
  });
});
