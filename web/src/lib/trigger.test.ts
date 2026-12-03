import { describe, expect, it } from "vitest";
import {
  AUTO_LOCK_MS, KEY_GUARD_MS, blockReason, canTrigger, cooldownLeftMs, keyGuarded, lockReducer, lockSecondsLeft,
  lockedState, targetReason,
} from "./trigger";
import { adaptDevices } from "./devices";

const T = 1_000_000;

describe("lock state machine", () => {
  it("starts locked; unlocking allows a trigger", () => {
    const locked = lockedState();
    expect(canTrigger(locked, T)).toBe(false);
    expect(lockReducer(locked, { type: "start", target: "oled", now: T })).toBe(locked);
    const open = lockReducer(locked, { type: "unlock", now: T });
    expect(canTrigger(open, T)).toBe(true);
    expect(lockSecondsLeft(open, T)).toBe(30);
  });

  it("locks itself after 30 s without use, counting down", () => {
    const open = lockReducer(lockedState(), { type: "unlock", now: T });
    expect(lockSecondsLeft(open, T + 12_400)).toBe(18);
    expect(lockReducer(open, { type: "tick", now: T + AUTO_LOCK_MS - 1 }).unlocked).toBe(true);
    expect(lockReducer(open, { type: "tick", now: T + AUTO_LOCK_MS }).unlocked).toBe(false);
  });

  it("a trigger restarts the timer; while running it never auto-locks", () => {
    let state = lockReducer(lockedState(), { type: "unlock", now: T });
    state = lockReducer(state, { type: "start", target: "all", now: T + 20_000 });
    expect(state.running).toBe("all");
    expect(lockReducer(state, { type: "tick", now: T + 90_000 }).unlocked).toBe(true);
    state = lockReducer(state, { type: "finish", now: T + 21_000, cooldownMs: 3000 });
    expect(lockReducer(state, { type: "tick", now: T + 50_999 }).unlocked).toBe(true);
    expect(lockReducer(state, { type: "tick", now: T + 51_000 }).unlocked).toBe(false);
  });

  it("only one request at a time: a second start while running is ignored", () => {
    let state = lockReducer(lockedState(), { type: "unlock", now: T });
    state = lockReducer(state, { type: "start", target: "oled", now: T + 1 });
    expect(lockReducer(state, { type: "start", target: "servo", now: T + 2 })).toBe(state);
  });

  it("cooldown after a trigger blocks the buttons but not the auto-lock rule", () => {
    let state = lockReducer(lockedState(), { type: "unlock", now: T });
    state = lockReducer(state, { type: "start", target: "oled", now: T });
    state = lockReducer(state, { type: "finish", now: T + 500, cooldownMs: 3000 });
    expect(canTrigger(state, T + 3499)).toBe(false);
    expect(cooldownLeftMs(state, T + 2500)).toBe(1000);
    expect(canTrigger(state, T + 3500)).toBe(true);
  });

  it("extends cooldown for a late 429 without restarting auto-lock or shortening an existing wait", () => {
    const open = lockReducer(lockedState(), { type: "unlock", now: T });
    const local = lockReducer(open, { type: "finish", now: T + 10_000, cooldownMs: 3000 });
    expect(lockReducer(local, { type: "extend-cooldown", now: T + 10_500, cooldownMs: 500 })).toBe(local);
    const late = lockReducer(local, { type: "extend-cooldown", now: T + 14_000, cooldownMs: 2400 });
    expect(cooldownLeftMs(late, T + 14_000)).toBe(2400);
    expect(canTrigger(late, T + 16_399)).toBe(false);
    expect(canTrigger(late, T + 16_400)).toBe(true);
    expect(late.lastActivity).toBe(local.lastActivity);
  });

  it("an explicit lock (switch, page hidden, page left, board gone) locks at once", () => {
    const open = lockReducer(lockedState(), { type: "unlock", now: T });
    expect(lockReducer(open, { type: "lock" }).unlocked).toBe(false);
    // A fresh mount (page switch or reload) is always locked.
    expect(lockedState().unlocked).toBe(false);
  });

  it("ignores keyboard clicks right after focus, never mouse clicks", () => {
    expect(keyGuarded(100, 100 + KEY_GUARD_MS - 1, 0)).toBe(true);
    expect(keyGuarded(100, 100 + KEY_GUARD_MS, 0)).toBe(false);
    expect(keyGuarded(100, 101, 1)).toBe(false);
    expect(keyGuarded(null, 101, 0)).toBe(false);
  });
});

describe("why the block is disabled", () => {
  const actuators = (status: string, extra: Record<string, unknown> = {}) =>
    ["oled", "servo", "speaker"].map((id) => ({ signal_id: id, device_id: "main", placeholder: false, status, summary: {}, ...extra }));
  const model = (mainStatus: string, signals: unknown[]) => adaptDevices({ devices: [{ device_id: "main", name: "主板", status: mainStatus }], signals });
  const input = (mainStatus: string, signals: unknown[], actionsPhase = "ready") => {
    const m = model(mainStatus, signals);
    return { actionsPhase, devicesLoaded: true, main: m.devices[0], signals: m.signals };
  };

  it("ready board: no reason", () => {
    expect(blockReason(input("online", actuators("ready")))).toBeNull();
  });

  it("board offline, unconfigured, never seen, not listed", () => {
    expect(blockReason(input("offline", actuators("unavailable")))).toContain("主板离线");
    expect(blockReason(input("unconfigured", actuators("unavailable")))).toContain("未配置");
    expect(blockReason(input("never_seen", actuators("unavailable")))).toContain("从未连上");
    expect(blockReason({ actionsPhase: "ready", devicesLoaded: true, main: undefined, signals: [] })).toContain("没有列出主板");
  });

  it("endpoint missing, devices not loaded, outputs still placeholders or all uninitialised", () => {
    expect(blockReason(input("online", actuators("ready"), "missing"))).toContain("动作接口");
    expect(blockReason({ ...input("online", actuators("ready")), devicesLoaded: false, devicesPhase: "loading" })).toContain("正在读取");
    expect(blockReason({ ...input("online", actuators("ready")), devicesLoaded: false, devicesPhase: "unavailable" })).toContain("设备状态读取失败");
    expect(blockReason(input("online", []))).toContain("还没有提供");
    expect(blockReason(input("online", actuators("not_initialized")))).toContain("都未初始化");
  });

  it("one output not initialised disables only its button; 「整组提醒」 needs one usable output", () => {
    const signals = model("online", [...actuators("ready").slice(0, 2), { signal_id: "speaker", device_id: "main", placeholder: false, status: "not_initialized", summary: {} }]).signals;
    expect(targetReason("speaker", signals)).toContain("未初始化");
    expect(targetReason("oled", signals)).toBeNull();
    expect(targetReason("all", signals)).toBeNull();
    const none = model("online", actuators("not_initialized")).signals;
    expect(targetReason("all", none)).toContain("整组不可用");
  });
});

describe("countdown", () => {
  it("never shows more than 30 s when the clock tick is older than the unlock", () => {
    const open = lockReducer(lockedState(), { type: "unlock", now: T });
    expect(lockSecondsLeft(open, T - 200)).toBe(30);
  });
});
