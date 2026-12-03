import { describe, expect, it } from "vitest";
import { NO_SIGNAL_MS, SERVICE_STALL_MS, failureText, previewView } from "./cameraPreview";

describe("camera stall timing (3 s no signal, 8 s disconnect)", () => {
  it("calls 3 s without a frame 「无信号」 with wait-or-retry, and 8 s a failure", () => {
    expect(NO_SIGNAL_MS).toBe(3_000);
    expect(SERVICE_STALL_MS).toBe(8_000);
    const nosignal = previewView("nosignal", null, true);
    expect(nosignal).toMatchObject({ label: "无信号", tone: "warn", retry: true });
    expect(nosignal.detail).toContain("3 秒");
    expect(nosignal.detail).toContain("继续等");
    expect(nosignal.detail).toContain("8 秒");
    expect(previewView("failed", "stream_stalled", true)).toMatchObject({ label: "连接失败", tone: "bad", retry: true });
    expect(failureText("stream_stalled")).toBe("画面停了 8 秒，已断开。");
    // What was seen, not who closed it: the panel closes at 8 s too.
    for (const text of [nosignal.detail!, failureText("stream_stalled")]) {
      expect(text).not.toContain("服务");
      expect(text).not.toContain("取流");
    }
  });
});
