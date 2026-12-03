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
  /** Whether perception has the person's enrolment loaded; the only field the panel reads for it. */
  enrolled?: boolean;
  /**
   * The loaded enrolment `{enrolled_ms, sample_count}` (integers); null whenever `enrolled` is false. Read only through
   * enrollmentView; without it the panel shows 「已登记」 alone.
   */
  enrollment?: unknown;
  /** The latest ended panel request this service run `{enrollment_id, outcome, at_ms}`; null after a service restart. */
  last_enrollment?: unknown;
  /** The request the service is running `{enrollment_id, started_ms}`, null when none; null after a service restart. */
  pending_enrollment?: unknown;
  /** GET only: the service's Unix ms when it built the answer; read through serverNowOf. Absent from stream events. */
  server_now_ms?: unknown;
  /** GET only: the service generation, the same value as /health and SSE frames; a change means it restarted. */
  epoch?: unknown;
}

/** POST and DELETE /dashboard/perception/enroll; the POST also carries a unique enrollment_id. */
export interface Enrollment { reachable: boolean; ok: boolean; error: string | null; enrollment_id?: string }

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
 * Without calibration the status stays `running` whether or not the person is enrolled, so enrolment stays offered
 * until the status's `enrolled` is true.
 */
export function perceptionView(status: PerceptionStatus): PerceptionView {
  const unmanaged = !status.managed || status.status === "disabled";
  const info = own(STATUS, status.status) ?? { label: status.status, tone: "warn" as Tone };
  return {
    unmanaged,
    label: unmanaged ? STATUS.disabled.label : info.label,
    tone: unmanaged ? "muted" : info.tone,
    canEnroll: !unmanaged && (status.status === "needs_enrollment"
      || (status.status === "running" && status.calibration === "missing" && status.enrolled !== true)),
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
  source_busy: "已有一次登记在进行，等它结束再试",
};

const CLEAR_ERRORS: Record<string, string> = {
  ...PERCEPTION_ERRORS,
  clear_timeout: "清除请求超时，可能已经清除，请看上面的状态",
  enrollment_clear_failed: "登记文件删不掉，原登记仍在",
};

export function clearMessage(result: Enrollment | null, requestError: string | null): { ok: boolean; text: string } {
  if (requestError !== null) return { ok: false, text: `清除请求失败：${requestError}` };
  if (result?.ok) return { ok: true, text: "已清除登记" };
  const code = result?.error ?? null;
  return { ok: false, text: `清除失败：${code ? `${own(CLEAR_ERRORS, code) ?? "未知原因"}（${code}）` : "未知原因"}` };
}

/** The enrolment part of managed perception, from the status: its state, reason and `enrolled`. */
export type EnrollmentKind = "enrolled" | "not_enrolled" | "model_mismatch" | "load_failed";

export interface EnrollmentView {
  kind: EnrollmentKind;
  /** Saved time and sample count, when the service sends them; both null otherwise. */
  enrolledMs: number | null;
  sampleCount: number | null;
  /** The last enrolment could not be written (enrollment_save_failed); an earlier one, if any, is still in use. */
  saveFailed: boolean;
  /** Short state beside 「本人登记」. */
  label: string;
  /** Plain words: what happened and what to do; null when nothing needs saying. */
  explain: string | null;
}

const ENROLLMENT_TEXT: Record<Exclude<EnrollmentKind, "enrolled">, { label: string; explain: string }> = {
  not_enrolled: {
    label: "未登记",
    explain: "还没有登记本人。对准摄像头后登记一次，感知就只跟踪你，不把旁人算进来；登记保存在本机，重启后仍然有效。",
  },
  model_mismatch: {
    label: "需要重新登记",
    explain: "登记时用的人脸识别模型和现在的不一致，需要重新登记。",
  },
  load_failed: {
    label: "需要重新登记",
    explain: "本机保存的登记无法读取或校验，需要重新登记。",
  },
};

function positiveInt(value: unknown): number | null {
  return typeof value === "number" && Number.isInteger(value) && value > 0 ? value : null;
}

/**
 * Null when perception is not managed or is not in a state that says anything about enrolment (starting, failed,
 * stopped, camera denied): those states have their own row and hint. Whether the person is enrolled comes from the
 * status's `enrolled` alone; the metadata is read only while it is true.
 */
export function enrollmentView(status: PerceptionStatus | null): EnrollmentView | null {
  if (!status || perceptionView(status).unmanaged) return null;
  const saveFailed = status.reason === "enrollment_save_failed";
  const enrolled = status.enrolled === true;
  const saved = enrolled && status.enrollment && typeof status.enrollment === "object"
    ? status.enrollment as Record<string, unknown> : null;
  const timestamp = positiveInt(saved?.enrolled_ms);
  const enrolledMs = timestamp !== null && Number.isFinite(new Date(timestamp).getTime()) ? timestamp : null;
  const sampleCount = positiveInt(saved?.sample_count);
  let kind: EnrollmentKind;
  if (status.status === "needs_enrollment") {
    kind = status.reason === "enrollment_model_mismatch" ? "model_mismatch"
      : status.reason === "enrollment_load_failed" ? "load_failed" : "not_enrolled";
  } else if (status.status === "running") {
    kind = enrolled ? "enrolled" : "not_enrolled";
  } else {
    return null;
  }
  const text = kind === "enrolled" ? { label: "已登记", explain: null } : ENROLLMENT_TEXT[kind];
  return {
    kind,
    enrolledMs: kind === "enrolled" ? enrolledMs : null,
    sampleCount: kind === "enrolled" ? sampleCount : null,
    saveFailed,
    label: text.label,
    explain: saveFailed
      ? kind === "enrolled" ? "刚才的重新登记没能写入本机，仍在用原来的登记。" : "刚才的登记没能写入本机，请再登记一次。"
      : text.explain,
  };
}

export function enrollMessage(result: Enrollment | null, requestError: string | null): { ok: boolean; text: string } {
  if (requestError !== null) return { ok: false, text: `登记请求失败：${requestError}` };
  if (result?.ok) return { ok: true, text: "已提交登记，等待感知确认" };
  const code = result?.error ?? null;
  return { ok: false, text: `登记失败：${code ? `${own(ENROLL_ERRORS, code) ?? "未知原因"}（${code}）` : "未知原因"}` };
}
