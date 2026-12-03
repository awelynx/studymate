import { own } from "./lookup";
/**
 * Manual trigger on the devices page (for filming): the lock, cooldown and the reasons the block is disabled.
 * The page's only non-GET request; it makes the real board show, raise its hand and play sound, so it starts
 * locked, locks itself after AUTO_LOCK_MS without use, and sends at most one request at a time.
 */

import type { Device, Signal } from "./devices";
import { DEFAULT_MANUAL_GROUP, type PlanItem, type TriggerTarget } from "./actions";

/** Unlocked and unused for this long: locked again. Any trigger counts as use. */
export const AUTO_LOCK_MS = 30_000;
/** Cooldown after a trigger when the response has no min_interval_ms (the service's minimum interval). */
export const DEFAULT_COOLDOWN_MS = 3_000;
/** A keyboard click this soon after the button got focus is ignored (Enter / Space held while tabbing in). */
export const KEY_GUARD_MS = 400;

export interface LockState {
  unlocked: boolean;
  /** Last use (unlock or trigger), for the auto-lock. */
  lastActivity: number;
  /** Target of the request in flight. */
  running: TriggerTarget | null;
  /** No trigger before this time. */
  cooldownUntil: number;
  /** Length of the current cooldown; what is left is never shown as more than this. */
  cooldownMs: number;
}

export const lockedState = (): LockState => ({ unlocked: false, lastActivity: 0, running: null, cooldownUntil: 0, cooldownMs: 0 });

export type LockEvent =
  | { type: "unlock"; now: number }
  | { type: "lock" }
  | { type: "start"; target: TriggerTarget; now: number }
  | { type: "finish"; now: number; cooldownMs: number }
  | { type: "extend-cooldown"; now: number; cooldownMs: number }
  | { type: "tick"; now: number };

export function lockReducer(state: LockState, event: LockEvent): LockState {
  switch (event.type) {
    case "unlock":
      return state.unlocked ? state : { ...state, unlocked: true, lastActivity: event.now };
    case "lock":
      return state.unlocked ? { ...state, unlocked: false } : state;
    case "start":
      if (!canTrigger(state, event.now)) return state;
      return { ...state, running: event.target, lastActivity: event.now };
    case "finish":
      return { ...state, running: null, lastActivity: event.now, cooldownUntil: event.now + Math.max(0, event.cooldownMs), cooldownMs: Math.max(0, event.cooldownMs) };
    case "extend-cooldown": {
      const cooldownUntil = event.now + event.cooldownMs;
      return event.cooldownMs > 0 && cooldownUntil > state.cooldownUntil
        ? { ...state, cooldownUntil, cooldownMs: event.cooldownMs }
        : state;
    }
    case "tick":
      // A request in flight keeps the block open; the timer restarts when it ends.
      if (state.unlocked && state.running === null && event.now - state.lastActivity >= AUTO_LOCK_MS) return { ...state, unlocked: false };
      return state;
  }
}

export function canTrigger(state: LockState, now: number): boolean {
  return state.unlocked && state.running === null && now >= state.cooldownUntil;
}

/** Whole seconds until the auto-lock, for the countdown. */
export function lockSecondsLeft(state: LockState, now: number): number {
  if (!state.unlocked) return 0;
  if (state.running !== null) return Math.ceil(AUTO_LOCK_MS / 1000);
  // `now` may come from a clock tick slightly older than the unlock; never show more than the full time.
  return Math.min(Math.ceil(AUTO_LOCK_MS / 1000), Math.max(0, Math.ceil((AUTO_LOCK_MS - (now - state.lastActivity)) / 1000)));
}

export function cooldownLeftMs(state: LockState, now: number): number {
  // The clock tick can be older than the moment the cooldown started; what is left never exceeds its length.
  return Math.min(state.cooldownMs, Math.max(0, state.cooldownUntil - now));
}

/** Keyboard clicks (detail 0) right after focus landed on the button do not count. */
export function keyGuarded(focusedAt: number | null, now: number, detail: number): boolean {
  return detail === 0 && focusedAt !== null && now - focusedAt < KEY_GUARD_MS;
}

// ---------------------------------------------------------------------------------------------------------------
// Why the block or a button is disabled

export const ACTUATOR_IDS = ["oled", "servo", "speaker"];

export interface BlockInput {
  /** Phase of GET /dashboard/actions. */
  actionsPhase: string;
  devicesLoaded: boolean;
  /** Phase of the last GET /dashboard/devices. */
  devicesPhase?: string;
  /** Whether the event stream is connected, and when device data was last confirmed (GET or event). */
  streamOpen?: boolean;
  devicesUpdatedAt?: number | null;
  now?: number;
  main: Device | undefined;
  signals: Signal[];
}

const actuators = (signals: Signal[]) =>
  signals.filter((signal) => signal.deviceId === "main" && ACTUATOR_IDS.includes(signal.id));

/** The reason the whole block cannot be unlocked, or null. */
export function blockReason(input: BlockInput): string | null {
  const { actionsPhase, devicesLoaded, devicesPhase = "ready", main, signals } = input;
  if (actionsPhase === "missing") return "服务还没有提供动作接口，不能手动触发。";
  if (!devicesLoaded && devicesPhase === "loading") return "正在读取设备状态。";
  if (devicesStatusFailing(input)) return DEVICES_FAILING_TEXT;
  if (!main) return "服务没有列出主板，不能触发。";
  if (main.status === "unconfigured") return "主板未配置：服务配置里没有主板的地址。";
  if (main.status === "never_seen") return "主板从未连上，动作无法下发。";
  if (main.status === "offline") return "主板离线，动作无法下发。";
  if (main.status !== "online") return `主板状态是 ${main.status}，不能触发。`;
  const rows = actuators(signals);
  if (!rows.length || rows.every((row) => row.placeholder)) return "服务还没有提供屏幕、舵机、扬声器的状态，不能触发。";
  if (rows.every((row) => row.status === "not_initialized")) return "屏幕、舵机、扬声器在主板上都未初始化，不能触发。";
  if (rows.every((row) => row.status === "unavailable")) return "屏幕、舵机、扬声器都不可用，不能触发。";
  return null;
}

/** Problems that leave the block usable but are worth saying next to it. */
export function blockNotes({ actionsPhase }: BlockInput): string[] {
  const notes: string[] = [];
  if (actionsPhase === "unavailable" || actionsPhase === "error") notes.push("动作记录暂时读取不到，触发后可能看不到结果。");
  return notes;
}

export const DEVICES_FAILING_TEXT = "设备状态读取失败，恢复后才能触发。";
/** Device data this old (two polls) with the stream down no longer says whether the board is online. */
export const DEVICES_STALE_MS = 2 * 5_000;

/**
 * The board's state is not known now: the last GET /dashboard/devices failed, or the stream is down and nothing has
 * confirmed the devices for two polls. The cards and the signal table keep showing the cached state; the trigger
 * does not act on it.
 */
export function devicesStatusFailing({ devicesLoaded, devicesPhase = "ready", streamOpen = true, devicesUpdatedAt = null, now = 0 }: BlockInput): boolean {
  if (devicesPhase !== "ready" && devicesPhase !== "loading") return true;
  if (!devicesLoaded) return false;
  return !streamOpen && devicesUpdatedAt !== null && now - devicesUpdatedAt > DEVICES_STALE_MS;
}

const NAMES: Record<string, string> = { oled: "屏幕", servo: "舵机", speaker: "扬声器" };
const usable = (row: Signal | undefined) =>
  !!row && !row.placeholder && row.status !== "not_initialized" && row.status !== "unavailable";

/** Why one output cannot act, or null when it can. */
function outputProblem(row: Signal | undefined): string | null {
  if (!row || row.placeholder) return "没有状态";
  if (row.status === "not_initialized") return "未初始化";
  if (row.status === "unavailable") return "不可用";
  return null;
}

export interface GroupReadiness {
  /** Plan items that will run. */
  ready: PlanItem[];
  /** Plan items the service will skip, with the output's problem. */
  skipped: { item: PlanItem; problem: string }[];
}

/** Which items of the 「整组提醒」 plan will run and which the service will skip (an output that is not ready). */
export function groupReadiness(plan: PlanItem[], signals: Signal[]): GroupReadiness {
  const rows = actuators(signals);
  const ready: PlanItem[] = [];
  const skipped: GroupReadiness["skipped"] = [];
  for (const item of plan) {
    const problem = outputProblem(rows.find((row) => row.id === item.target));
    if (problem) skipped.push({ item, problem });
    else ready.push(item);
  }
  return { ready, skipped };
}

/** 「舵机未就绪，将跳过」, one line for all skipped outputs; null when nothing is skipped. */
export function skipNote(readiness: GroupReadiness): string | null {
  if (!readiness.skipped.length || !readiness.ready.length) return null;
  const names = [...new Set(readiness.skipped.map(({ item }) => own(NAMES, item.target) ?? item.target))];
  return `${names.join("、")}未就绪，将跳过`;
}

/**
 * The reason one button is disabled although the block is open, or null. 「整组提醒」 stays usable while at least one
 * output of its plan is ready (the service skips the others); it is disabled only when none is.
 */
export function targetReason(target: TriggerTarget, signals: Signal[], plan: PlanItem[] = DEFAULT_MANUAL_GROUP): string | null {
  const rows = actuators(signals);
  if (target === "all") {
    const readiness = groupReadiness(plan, signals);
    if (readiness.ready.length) return null;
    const problems = [...new Set(readiness.skipped.map(({ item, problem }) => `${own(NAMES, item.target) ?? item.target}${problem}`))];
    return `${problems.join("、")}，整组不可用。`;
  }
  const row = rows.find((item) => item.id === target);
  if (!row || row.placeholder) return "服务没有提供这个输出的状态。";
  if (row.status === "not_initialized") return "这个输出在主板上未初始化。";
  if (row.status === "unavailable") return "这个输出不可用。";
  return usable(row) ? null : "这个输出不可用。";
}
