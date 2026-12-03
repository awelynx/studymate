import { own } from "./lookup";
import { PERCEPTION_ERRORS } from "./labels";
import type { StreamEvent } from "../api/types";

/** GET /dashboard/perception-status and the perception_status stream event (same shape). */
export interface PerceptionStatus {
  managed: boolean;
  /** needs_calibration is no longer sent (a missing calibration is `running` with calibration "missing"); kept for old values. */
  status: "disabled" | "starting" | "running" | "needs_enrollment" | "needs_calibration" | "camera_denied" | "failed" | "stopped" | string;
  reason: string | null;
  /** ready, missing or source_mismatch; null before the current process reported it; absent from older services. */
  calibration?: string | null;
  source_id: string | null;
  started_ms: number | null;
  restarts: number;
  last_exit_code: number | null;
  hint: string;
}

export interface Enrollment { reachable: boolean; ok: boolean; error: string | null }

export type Tone = "ok" | "warn" | "bad" | "muted";

const STATUS: Record<string, { label: string; tone: Tone }> = {
  disabled: { label: "未托管", tone: "muted" },
  starting: { label: "启动中", tone: "warn" },
  running: { label: "运行中", tone: "ok" },
  needs_enrollment: { label: "需要登记本人", tone: "warn" },
  // Older services only; shown as sent, without an action.
  needs_calibration: { label: "需要校准", tone: "warn" },
  camera_denied: { label: "摄像头权限被拒绝", tone: "bad" },
  failed: { label: "启动失败", tone: "bad" },
  stopped: { label: "已停止", tone: "bad" },
};

export interface PerceptionView {
  /** Not managed: a single grey line and nothing else. */
  unmanaged: boolean;
  label: string;
  tone: Tone;
  canEnroll: boolean;
  canRestart: boolean;
  /** Needs the user (enrol, restart, permissions...): highlighted in the narrow strip. */
  needsAction: boolean;
  /** Preview and source switching cannot work in this state; other video messages point to this row. */
  blocksVideo: boolean;
}

/** fallback: no personal calibration, so perception judges only presence and keyboard/mouse activity (coarse). */
export type Calibration = "ready" | "missing" | "source_mismatch" | "fallback";
const CALIBRATIONS = new Set(["ready", "missing", "source_mismatch", "fallback"]);

/** Reasons in the perception snapshot and status with a Chinese name; others are shown as sent. */
export const REASON_LABELS: Record<string, string> = {
  needs_calibration: "未校准",
  uncalibrated_fallback: "未校准，粗粒度判定",
};

/** Shown on the coarse mark: what coarse recognition can and cannot tell. */
export const COARSE_TITLE = "粗粒度识别：未做个人校准，只按是否在座和键鼠活动判断，只会给出屏幕学习、停顿、离开，不会给出纸面学习";

/** Whether the snapshot (or, without it, the running perception) uses coarse recognition. */
export function isCoarse(status: PerceptionStatus | null, snapshot: Record<string, unknown> | null): boolean {
  if (snapshot && typeof snapshot.calibration === "string") return snapshot.calibration === "fallback";
  if (snapshot?.reason === "uncalibrated_fallback") return true;
  return status?.calibration === "fallback";
}

/**
 * Calibration of the running perception: the status's `calibration` field; without it (older service, or perception
 * not managed) the snapshot's calibration_source_mismatch flag. Null when unknown.
 */
export function calibrationOf(status: PerceptionStatus | null, snapshot: Record<string, unknown> | null): Calibration | null {
  if (status && typeof status.calibration === "string" && CALIBRATIONS.has(status.calibration)) return status.calibration as Calibration;
  if (status && "calibration" in status && status.calibration === null && !perceptionView(status).unmanaged) return null;
  if (snapshot?.calibration_source_mismatch === true) return "source_mismatch";
  return null;
}

/**
 * `enrolled` is the snapshot's flag: without calibration the status stays `running`, so whether the person is
 * enrolled is only visible there, and enrolment stays offered until it is true.
 */
export function perceptionView(status: PerceptionStatus, enrolled: boolean | null = null): PerceptionView {
  const unmanaged = !status.managed || status.status === "disabled";
  const info = own(STATUS, status.status) ?? { label: status.status, tone: "warn" as Tone };
  return {
    unmanaged,
    label: unmanaged ? STATUS.disabled.label : info.label,
    tone: unmanaged ? "muted" : info.tone,
    canEnroll: !unmanaged && (status.status === "needs_enrollment"
      || (status.status === "running" && status.calibration === "missing" && enrolled !== true)),
    // Permission problems are fixed in system settings first; the hint says so and no restart is offered.
    canRestart: !unmanaged && (status.status === "failed" || status.status === "stopped"),
    needsAction: !unmanaged && ["needs_enrollment", "needs_calibration", "camera_denied", "failed", "stopped"].includes(status.status),
    // The contract keeps the preview usable while waiting for enrolment.
    blocksVideo: !unmanaged && !["running", "needs_enrollment"].includes(status.status),
  };
}

/** The newest perception_status carried by a batch of stream events (events arrive in seq order). */
export function latestPerceptionEvent(events: StreamEvent[]): PerceptionStatus | null {
  let latest: StreamEvent | null = null;
  for (const event of events) {
    if (event.kind === "perception_status" && (!latest || event.seq > latest.seq)) latest = event;
  }
  return latest ? (latest.data as unknown as PerceptionStatus) : null;
}

const COMMAND = /((?:curl|uv|python3?|sm|open)\s[^\s，。；;]*(?:\s+[^\s，。；;]+)*)/;

/**
 * Splits a hint into text and commands. A command (curl, uv run, python ...) is shown as its own monospaced,
 * selectable block; the surrounding words stay as text. Nothing is rewritten.
 */
export function hintParts(hint: string): { kind: "text" | "command"; value: string }[] {
  const parts: { kind: "text" | "command"; value: string }[] = [];
  let rest = hint;
  while (rest) {
    const match = COMMAND.exec(rest);
    if (!match) {
      parts.push({ kind: "text", value: rest });
      break;
    }
    if (match.index > 0) parts.push({ kind: "text", value: rest.slice(0, match.index) });
    parts.push({ kind: "command", value: match[1] });
    rest = rest.slice(match.index + match[1].length);
  }
  return parts;
}

const ENROLL_ERRORS: Record<string, string> = {
  ...PERCEPTION_ERRORS,
  enroll_timeout: "登记请求超时，可能仍在进行，请看上面的状态",
  source_busy: "视频源正忙，稍后再试",
};

export function enrollMessage(result: Enrollment | null, requestError: string | null): { ok: boolean; text: string } {
  if (requestError !== null) return { ok: false, text: `登记请求失败：${requestError}` };
  if (result?.ok) return { ok: true, text: "已登记，等待识别结果" };
  const code = result?.error ?? null;
  return { ok: false, text: `登记失败：${code ? `${own(ENROLL_ERRORS, code) ?? "未知原因"}（${code}）` : "未知原因"}` };
}

/**
 * After a successful enrolment request the page waits for perception to confirm (state becomes running). While the
 * state is still the one the request was made in, show 「已登记，等待识别结果」 and keep the button disabled; any other
 * state replaces it.
 */
export function awaitingEnrollment(result: { ok: boolean; action: string; status: string } | null, current: string): boolean {
  return !!result && result.ok && result.action === "enroll" && result.status === current;
}
