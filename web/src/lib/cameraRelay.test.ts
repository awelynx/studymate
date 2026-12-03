import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  NO_SIGNAL_MS, RELAY_SILENT_MS, SERVICE_STALL_MS, RelayWatch, StallWatch, adaptRelayStatus, countdownDeadline, countdownMs,
  displayPhase, failureCode, previewView, relayHold, relayTerminal, sameRelayStatus, secondsLeft, type PreviewPhase,
} from "./cameraPreview";

// Replays of GET /dashboard/camera-preview/status as the contract writes them (synthetic values; service clock in
// Unix ms, deliberately far from any browser clock).
const T = 1_800_000_000_000;
const at = (since: number, extra: Record<string, unknown>) =>
  ({ remaining_seconds: null, reason: null, error: null, retrying: false, since_ms: since, next_retry_ms: null, server_now_ms: since + 500, ...extra });
const STREAMING = at(T, { status: "streaming" });
const COOLING = at(T, { status: "cooling", remaining_seconds: 24, retrying: true, next_retry_ms: T + 24_000 });
const THERMAL = at(T, { status: "thermal_hold", remaining_seconds: 40, retrying: true, next_retry_ms: T + 10_000 });
const RECONNECTING = at(T, { status: "camera_unavailable", reason: "camera_unavailable", error: "camera_unavailable", retrying: true, next_retry_ms: T + 5_500 });
const UNAVAILABLE = at(T, { status: "camera_unavailable", reason: "camera_unavailable", error: "camera_unavailable" });
const UNCONFIGURED = at(T, { status: "camera_unavailable", reason: "camera_unconfigured", error: "camera_unconfigured" });
const UNAUTHORIZED = at(T, { status: "camera_unavailable", reason: "camera_unauthorized", error: "camera_unauthorized" });
const STALLED = at(T, { status: "camera_unavailable", reason: "camera_stalled", error: "camera_stalled" });

describe("relay status from GET /dashboard/camera-preview/status", () => {
  it("reads the six states and keeps remaining seconds only while cooling or in thermal hold", () => {
    expect(adaptRelayStatus(COOLING)).toEqual({ status: "cooling", remainingSeconds: 24, reason: null, retrying: true, retryInMs: 23_500, nextRetryMs: T + 24_000, sinceMs: T });
    expect(adaptRelayStatus(THERMAL)).toMatchObject({ status: "thermal_hold", remainingSeconds: 40, retrying: true });
    expect(adaptRelayStatus({ ...STREAMING, remaining_seconds: 5 })).toMatchObject({ status: "streaming", remainingSeconds: null, retryInMs: null });
    expect(adaptRelayStatus(UNCONFIGURED)?.reason).toBe("camera_unconfigured");
    for (const status of ["idle", "connecting"]) expect(adaptRelayStatus({ status })?.status).toBe(status);
    expect(adaptRelayStatus({ status: "warming" })).toBeNull();
    expect(adaptRelayStatus(null)).toBeNull();
  });

  it("reads reason, falling back to error, and requires an explicit false to mark a terminal status", () => {
    const legacy = adaptRelayStatus({ status: "camera_unavailable", error: "camera_unavailable" });
    expect(legacy).toMatchObject({ reason: "camera_unavailable", retrying: null });
    expect(relayTerminal(legacy)).toBe(false);
    expect(adaptRelayStatus({ ...RECONNECTING, error: "other" })?.reason).toBe("camera_unavailable");
    expect(adaptRelayStatus({ ...RECONNECTING, retrying: "true" })?.retrying).toBeNull();
  });

  it("the time to the next reconnect is next_retry_ms - server_now_ms, on the service's clock alone", () => {
    expect(adaptRelayStatus(RECONNECTING)?.retryInMs).toBe(5_000);
    // A retry already under way, or a reading without server_now_ms: nothing to count down.
    expect(adaptRelayStatus({ ...RECONNECTING, next_retry_ms: null })?.retryInMs).toBeNull();
    expect(adaptRelayStatus({ ...RECONNECTING, server_now_ms: undefined })?.retryInMs).toBeNull();
    // A planned time already past on the service's clock is 0, never negative.
    expect(adaptRelayStatus({ ...RECONNECTING, server_now_ms: T + 9_000 })?.retryInMs).toBe(0);
  });

  it("updates the countdown for a different retry in the same relay state", () => {
    const first = adaptRelayStatus(RECONNECTING);
    const sameRetry = adaptRelayStatus({ ...RECONNECTING, server_now_ms: T + 1_500 });
    const laterRetry = adaptRelayStatus({ ...RECONNECTING, server_now_ms: T + 1_500, next_retry_ms: T + 11_500 });
    expect(sameRelayStatus(first, sameRetry)).toBe(true);
    expect(sameRelayStatus(first, laterRetry)).toBe(false);
    expect(countdownMs(laterRetry)).toBe(10_000);
  });
});

describe("the preview states", () => {
  const show = (local: PreviewPhase, raw: unknown, left: number | null = null, code: string | null = null) =>
    previewView(displayPhase(local, adaptRelayStatus(raw)), code, true, left);

  it("streaming draws the picture with no text over it", () => {
    expect(show("playing", STREAMING)).toMatchObject({ label: "直播中", tone: "ok", detail: null, retry: false });
  });

  it("cooling shows the seconds left, recovers by itself and offers no retry, even over the stream's own waiting", () => {
    for (const local of ["waiting", "playing", "nosignal"] as const) {
      const view = show(local, COOLING, 24);
      expect(view).toMatchObject({ label: "冷却中", tone: "warn", heading: "摄像头板冷却中", retry: false });
      expect(view.detail).toBe("24 秒后自动恢复画面，不用重试。");
    }
    expect(show("waiting", COOLING, 0)).toMatchObject({ detail: "冷却结束，正在恢复画面…", spinner: true, retry: false });
  });

  it("thermal hold says it recovers by itself and never offers a retry", () => {
    const counting = show("waiting", THERMAL, 40);
    expect(counting).toMatchObject({ label: "过热保护", heading: "过热保护", retry: false });
    expect(counting.detail).toContain("40 秒");
    expect(counting.detail).toContain("自动恢复");
    const cooling = show("waiting", THERMAL, 0);
    expect(cooling.retry).toBe(false);
    expect(cooling.detail).toContain("等芯片降温");
  });

  it("camera_unavailable with retrying=true is 「重连中」 with the next try, recovers by itself and offers no retry", () => {
    for (const local of ["connecting", "waiting", "playing", "nosignal"] as const) {
      expect(displayPhase(local, adaptRelayStatus(RECONNECTING))).toBe("reconnecting");
    }
    expect(relayHold(adaptRelayStatus(RECONNECTING))).toBe("reconnecting");
    expect(relayTerminal(adaptRelayStatus(RECONNECTING))).toBe(false);
    const counting = previewView("reconnecting", "camera_unavailable", true, 5);
    expect(counting).toMatchObject({ label: "重连中", heading: "重连中", tone: "warn", retry: false, spinner: false });
    expect(counting.detail).toBe("连不上摄像头板的视频接口。服务在自动重连，5 秒后重试，不用手动重试。");
    const trying = previewView("reconnecting", "stream_ended", true, null);
    expect(trying).toMatchObject({ retry: false, spinner: true });
    expect(trying.detail).toBe("和摄像头板的连接断了。服务正在重新连接，不用手动重试。");
    expect(previewView("reconnecting", null, true, 0).detail).toContain("正在重新连接");
  });

  it("only retrying=false is terminal: the failure names the reason and offers 「重试」", () => {
    expect(relayTerminal(adaptRelayStatus(UNAUTHORIZED))).toBe(true);
    expect(relayHold(adaptRelayStatus(UNAUTHORIZED))).toBeNull();
    // Even after frames were drawn, a terminal reason the service gives is the cause.
    const code = failureCode(null, adaptRelayStatus(UNAUTHORIZED), true);
    expect(code).toBe("camera_unauthorized");
    expect(previewView("failed", code, true)).toMatchObject({ label: "连接失败", retry: true, detail: "摄像头板拒绝了服务的访问，需要检查服务里摄像头板的口令。" });
    // The service's own stall is told as seen.
    expect(failureCode(null, adaptRelayStatus(STALLED), true)).toBe("stream_stalled");
    // 「no_subscribers」 is the service noticing the panel left, never a cause to show.
    const left = adaptRelayStatus(at(T, { status: "camera_unavailable", reason: "no_subscribers" }));
    expect(failureCode("stream_stalled", left, true)).toBe("stream_stalled");
    expect(failureCode("network", left, false)).toBe("network");
  });

  it("cooling and thermal hold both recover by themselves whatever retrying says", () => {
    for (const raw of [COOLING, THERMAL, { ...COOLING, retrying: false }, { ...THERMAL, retrying: false }]) {
      expect(relayHold(adaptRelayStatus(raw))).not.toBeNull();
      expect(show("waiting", raw, 5).retry).toBe(false);
    }
  });

  it("camera_unavailable is a connection failure with a retry, named by the relay's reason before any frame", () => {
    const relay = adaptRelayStatus(UNAVAILABLE);
    expect(failureCode("stream_stalled", relay, false)).toBe("camera_unavailable");
    const view = previewView("failed", failureCode("stream_stalled", relay, false), true);
    expect(view).toMatchObject({ label: "连接失败", heading: "连接失败", tone: "bad", retry: true, detail: "连不上摄像头板的视频接口。" });
    expect(previewView("failed", failureCode(null, adaptRelayStatus(UNCONFIGURED), false), true).detail).toBe("服务没有配置摄像头板的地址。");
    // After frames were drawn, the stall is told as seen.
    expect(failureCode("stream_stalled", relay, true)).toBe("stream_stalled");
    expect(previewView("failed", "stream_stalled", true).detail).toBe(`画面停了 ${SERVICE_STALL_MS / 1000} 秒，已断开。`);
  });

  it("does not report an eight-second stall when the stream ends before the timer", () => {
    const ended = adaptRelayStatus({ status: "camera_unavailable", error: "stream_ended", retrying: true });
    expect(previewView("failed", failureCode(null, ended, true), true).detail).toBe("预览中断。");
    expect(previewView("failed", failureCode(null, ended, false), true).detail).toBe("预览中断。");
  });

  it("off and failed are the panel's own and are never replaced by the relay's hold", () => {
    expect(displayPhase("off", adaptRelayStatus(COOLING))).toBe("off");
    expect(displayPhase("failed", adaptRelayStatus(THERMAL))).toBe("failed");
    expect(displayPhase("failed", adaptRelayStatus(RECONNECTING))).toBe("failed");
    expect(relayHold(adaptRelayStatus(UNAVAILABLE))).toBeNull();
    expect(relayHold(null)).toBeNull();
  });
});

describe("「服务无响应」 when the status cannot be read", () => {
  it("is silent only after RELAY_SILENT_MS without a good reading, counted from when polling started", () => {
    const watch = new RelayWatch(100);
    expect(watch.silent(100 + RELAY_SILENT_MS - 1)).toBe(false);
    expect(watch.silent(100 + RELAY_SILENT_MS)).toBe(true);
    watch.good(100 + RELAY_SILENT_MS + 50);
    expect(watch.silent(100 + RELAY_SILENT_MS + 60)).toBe(false);
    expect(RELAY_SILENT_MS).toBe(10_000);
  });

  it("wins over the waiting states, a stream failure and an earlier hold, with no retry button", () => {
    // The hook drops the last reading when silent, so an old cooling or thermal hold has nothing left to show.
    for (const local of ["connecting", "waiting", "nosignal", "failed"] as const) {
      expect(displayPhase(local, null, true)).toBe("unresponsive");
    }
    expect(countdownMs(null)).toBeNull();
    const view = previewView("unresponsive", null, true);
    expect(view).toMatchObject({ label: "服务无响应", heading: "服务无响应", tone: "bad", retry: false });
    expect(view.detail).toContain("10 秒");
    expect(view.detail).not.toContain("冷却");
    // A picture still arriving stays visible; the header reports the status outage.
    expect(displayPhase("playing", null, true)).toBe("playing");
    expect(displayPhase("off", null, true)).toBe("off");
  });
});

describe("cooldown countdown", () => {
  it("counts the cooldown or the next reconnect from the reading's own time left", () => {
    expect(countdownMs(adaptRelayStatus(COOLING))).toBe(24_000);
    expect(countdownMs(adaptRelayStatus(THERMAL))).toBe(40_000);
    expect(countdownMs(adaptRelayStatus(RECONNECTING))).toBe(5_000);
    expect(countdownMs(adaptRelayStatus(UNAVAILABLE))).toBeNull();
    expect(countdownMs(adaptRelayStatus(STREAMING))).toBeNull();
  });

  it("runs on the local monotonic clock: the browser's Date never meets the service's timestamps", () => {
    // performance.now()-like values near zero, service times near 1.8e12: only differences are used.
    const t0 = 12_345.6;
    const deadline = countdownDeadline(null, countdownMs(adaptRelayStatus(RECONNECTING))!, t0);
    expect(secondsLeft(deadline, t0)).toBe(5);
    expect(secondsLeft(deadline, t0 + 2_100)).toBe(3);
    expect(secondsLeft(deadline, t0 + 6_000)).toBe(0);
  });

  it("counts down locally and is not pulled back by a reading rounded up within the same second", () => {
    const t0 = 1_000_000;
    let deadline = countdownDeadline(null, 24_000, t0);
    expect(secondsLeft(deadline, t0)).toBe(24);
    expect(secondsLeft(deadline, t0 + 1_000)).toBe(23);
    // The next reading arrives 1.4 s later and says 23 (22.x rounded up): the running countdown stays.
    deadline = countdownDeadline(deadline, 23_000, t0 + 1_400);
    expect(deadline).toBe(t0 + 24_000);
    expect(secondsLeft(deadline, t0 + 10_000)).toBe(14);
    // A reading far off (a new cooldown) moves it.
    deadline = countdownDeadline(deadline, 30_000, t0 + 11_000);
    expect(secondsLeft(deadline, t0 + 11_000)).toBe(30);
    expect(secondsLeft(deadline, t0 + 60_000)).toBe(0);
    expect(secondsLeft(null, t0)).toBeNull();
  });
});

describe("stall rules around the relay's hold", () => {
  beforeEach(() => { vi.useFakeTimers(); });
  afterEach(() => { vi.useRealTimers(); });

  const watch = () => {
    const events: string[] = [];
    const stall = new StallWatch({ nosignal: () => events.push("nosignal"), stall: () => events.push("stall") });
    return { stall, events };
  };

  it("「无信号」 at 3 s and closes at 8 s without frames", () => {
    const { stall, events } = watch();
    stall.frame();
    vi.advanceTimersByTime(NO_SIGNAL_MS);
    expect(events).toEqual(["nosignal"]);
    vi.advanceTimersByTime(SERVICE_STALL_MS - NO_SIGNAL_MS);
    expect(events).toEqual(["nosignal", "stall"]);
  });

  it("waits through cooling, then starts the 3 s / 8 s rules over when the hold ends", () => {
    const { stall, events } = watch();
    stall.frame();
    vi.advanceTimersByTime(1_000);
    stall.hold(true);
    vi.advanceTimersByTime(60_000);
    expect(events).toEqual([]);
    expect(stall.hold(false)).toBe(true);
    vi.advanceTimersByTime(NO_SIGNAL_MS - 1);
    expect(events).toEqual([]);
    stall.frame();
    vi.advanceTimersByTime(SERVICE_STALL_MS - 1);
    expect(events).toEqual(["nosignal"]);
    vi.advanceTimersByTime(1);
    expect(events).toEqual(["nosignal", "stall"]);
  });

  it("a hold already reported when the stream opens keeps the clocks off; a closed stream does not resume", () => {
    const { stall, events } = watch();
    stall.hold(true);
    stall.frame();
    vi.advanceTimersByTime(30_000);
    expect(events).toEqual([]);
    stall.stop();
    expect(stall.hold(false)).toBe(false);
    vi.advanceTimersByTime(30_000);
    expect(events).toEqual([]);
  });
});
