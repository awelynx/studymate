import type { StreamEvent } from "../api/types";

/**
 * One panel enrolment request, tracked by the `enrollment_id` the POST returns (docs/dashboard-service-contract.md).
 * Every `ok: true` request ends with exactly one `enrollment_result` event; `last_enrollment` in the perception status
 * repeats the most recent ended request for this service run, so a reload can still show it.
 */
export type EnrollmentOutcome = "saved" | "no_qualified_frames" | "save_failed" | "cancelled";

export interface EnrollmentResult {
  id: string;
  outcome: EnrollmentOutcome;
  /** Service time the request ended (Unix ms). */
  atMs: number;
  /** Saved only: the new enrolment's time and sample count. */
  enrolledMs: number | null;
  sampleCount: number | null;
}

/**
 * The request the panel is waiting on. Both times are on the page's monotonic clock (performance.now), so a wall-clock
 * correction moves neither. The seconds shown count from `startedAt`: a status GET places it at the moment its answer
 * arrived minus `server_now_ms - started_ms`; without those two it is the moment this page received the answer. The
 * overdue check counts from `respondedAt` only.
 */
export interface EnrollmentPending {
  id: string;
  /** performance.now() at which the request began, as best known; only drives the seconds shown. */
  startedAt: number;
  /**
   * performance.now() at which this page received the POST's accepted or source_busy answer (or, for a request it only
   * read from the status, that status answer). The status is checked once ENROLL_OVERDUE_MS after it.
   */
  respondedAt: number;
  /** Service timestamp retained when a status reading supplies the start. */
  serviceStartedMs?: number;
  /** Whether the displayed start has been placed using a service clock reading. */
  serviceClockKnown?: boolean;
  /** The deadline status request has settled without a matching result. */
  checked?: boolean;
  /** Re-enrolling over an existing enrolment (the old one stays until a new one is saved). */
  replacing: boolean;
  /**
   * panel: this page's accepted POST. busy: this page's POST was answered source_busy with the running request's id.
   * status: read from `pending_enrollment` (another page's request, or this page's own before a reload).
   */
  origin: "panel" | "busy" | "status";
}

export interface EnrollmentTrack {
  pending: EnrollmentPending | null;
  /** The result of this panel's latest accepted request, kept even when other results arrive. */
  matched: EnrollmentResult | null;
  /** Results seen on the stream, newest last; a few are kept so a result that beats its POST answer still matches. */
  results: EnrollmentResult[];
  /** Recent requests this page knows were rejected during forwarding. */
  rejected: string[];
  /**
   * The request that was in progress when the service's epoch changed (it restarted): it has no result and never will.
   * Shown with a retry until another request starts or a result arrives.
   */
  interrupted?: EnrollmentInterrupted | null;
}

export interface EnrollmentInterrupted { id: string; replacing: boolean }

export const emptyEnrollmentTrack: EnrollmentTrack = { pending: null, matched: null, results: [], rejected: [], interrupted: null };

/** What a store generation hands the next one when the epoch changes: the request it was waiting on, if any. */
export function interruptedBy(track: EnrollmentTrack): EnrollmentInterrupted | null {
  if (track.pending) return { id: track.pending.id, replacing: track.pending.replacing };
  return track.interrupted ?? null;
}

/** The first track of a store generation that began after a restart which cut `interrupted` short. */
export function enrollmentAfterRestart(interrupted: EnrollmentInterrupted | null | undefined): EnrollmentTrack {
  return interrupted ? { ...emptyEnrollmentTrack, interrupted } : emptyEnrollmentTrack;
}

const OUTCOMES: readonly string[] = ["saved", "no_qualified_frames", "save_failed", "cancelled"];
const KEEP = 8;
/**
 * The service needs at most about 14 s from accepting a request to its end. The panel checks the status once 15 s
 * after it received the POST's accepted or source_busy answer (not from `started_ms`), and offers retry if the check
 * finds no result.
 */
export const ENROLL_OVERDUE_MS = 15_000;

/** performance.now() at which the pending request is checked once. */
export const enrollmentDeadline = (pending: EnrollmentPending): number => pending.respondedAt + ENROLL_OVERDUE_MS;

/** `server_now_ms` of a status GET answer; null when missing or malformed (an SSE status event has none). */
export function serverNowOf(value: unknown): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0 ? value : null;
}
/** Once set from the service clock, ignore smaller corrections so the displayed seconds do not jump. */
const START_TOLERANCE_MS = 1_000;

function positiveInt(value: unknown): number | null {
  return typeof value === "number" && Number.isInteger(value) && value > 0 ? value : null;
}

/** `enrollment_result` data or `last_enrollment`; null for anything malformed. */
export function parseEnrollmentResult(value: unknown): EnrollmentResult | null {
  if (!value || typeof value !== "object") return null;
  const data = value as Record<string, unknown>;
  const id = data.enrollment_id;
  const outcome = data.outcome;
  const atMs = data.at_ms;
  if (typeof id !== "string" || !id || typeof outcome !== "string" || !OUTCOMES.includes(outcome)) return null;
  if (typeof atMs !== "number" || !Number.isInteger(atMs) || atMs < 0) return null;
  const saved = outcome === "saved";
  return {
    id, outcome: outcome as EnrollmentOutcome, atMs,
    enrolledMs: saved ? positiveInt(data.enrolled_ms) : null,
    sampleCount: saved ? positiveInt(data.sample_count) : null,
  };
}

/** Adds the `enrollment_result` events of a stream batch; a result for the pending request ends it. */
export function applyEnrollmentEvents(track: EnrollmentTrack, events: StreamEvent[]): EnrollmentTrack {
  let { pending, matched, results } = track;
  for (const event of events) {
    if (event.kind !== "enrollment_result") continue;
    const result = parseEnrollmentResult(event.data);
    if (!result || matched?.id === result.id || results.some((known) => known.id === result.id)) continue;
    if (pending?.id === result.id) {
      matched = result;
      pending = null;
    }
    results = [...results, result].slice(-KEEP);
  }
  // A result ended after the restart is newer than the interrupted request.
  return results === track.results ? track : { ...track, pending, matched, results, interrupted: null };
}

/**
 * The POST was accepted (or answered source_busy with the running request's id): track that id unless its result
 * already arrived on the stream. Joining the request already tracked keeps its start (the seconds shown), but the
 * overdue check counts again from this answer.
 */
export function startEnrollment(track: EnrollmentTrack, pending: EnrollmentPending): EnrollmentTrack {
  const matched = track.results.find((result) => result.id === pending.id) ?? (track.matched?.id === pending.id ? track.matched : null);
  if (matched) return { ...track, pending: null, matched, interrupted: null };
  if (track.pending?.id === pending.id) {
    return { ...track, interrupted: null, pending: {
      ...track.pending, respondedAt: pending.respondedAt, checked: false,
      origin: track.pending.origin === "panel" ? "panel" : pending.origin,
    } };
  }
  return { ...track, pending, matched: null, interrupted: null };
}

/** The service can announce pending before the child process accepts the request. */
export function rejectEnrollment(track: EnrollmentTrack, id: string): EnrollmentTrack {
  return {
    ...track,
    pending: track.pending?.id === id ? null : track.pending,
    rejected: [...track.rejected, id].slice(-KEEP),
  };
}

/** `pending_enrollment` identifies the request even if an older service omits the start. */
export function parsePendingEnrollment(value: unknown): { id: string; startedMs: number | null } | null {
  if (!value || typeof value !== "object") return null;
  const data = value as Record<string, unknown>;
  const id = data.enrollment_id;
  const startedMs = data.started_ms;
  if (typeof id !== "string" || !id) return null;
  if (startedMs == null) return { id, startedMs: null };
  if (typeof startedMs !== "number" || !Number.isInteger(startedMs) || startedMs < 0) return null;
  return { id, startedMs };
}

/**
 * A status reading's `pending_enrollment`. `serviceNow` is the reading's `server_now_ms` (null for an SSE status event
 * or an older service); `perfNow` the page's performance.now() when the reading arrived.
 * - Its id already ended (a result was seen): a stale reading, ignored.
 * - The request already tracked: replace the local estimate with the first service clock reading and ignore later
 *   corrections of a second or less. The overdue check keeps counting from the POST answer.
 * - Nothing tracked, or another request that began after the tracked one: the service is running it, so the panel
 *   follows it (after a reload, or one started from another page), counting the overdue check from this reading. The
 *   service runs one at a time, so a newer one means the tracked one ended without the panel seeing its result.
 * null leaves the track alone: an ended request is ended by its result, or by the overdue check.
 */
export function observePendingEnrollment(
  track: EnrollmentTrack, value: unknown, serviceNow: number | null, perfNow: number, replacing: boolean,
): EnrollmentTrack {
  const reading = parsePendingEnrollment(value);
  if (!reading) return track;
  if (track.matched?.id === reading.id || track.rejected.includes(reading.id)
    || track.results.some((result) => result.id === reading.id)) return track;
  const current = track.pending;
  const elapsed = serviceNow === null || reading.startedMs === null ? null : Math.max(0, serviceNow - reading.startedMs);
  const startedAt = perfNow - (elapsed ?? 0);
  if (current?.id === reading.id) {
    const known = reading.startedMs === null || current.serviceStartedMs === reading.startedMs
      ? current : { ...current, serviceStartedMs: reading.startedMs };
    const moved = elapsed !== null && (!current.serviceClockKnown || Math.abs(current.startedAt - startedAt) > START_TOLERANCE_MS)
      ? { ...known, startedAt, serviceClockKnown: true }
      : known;
    return moved === current ? track : { ...track, pending: moved };
  }
  if (current) {
    if (reading.startedMs === null) return track;
    if (current.serviceStartedMs !== undefined) {
      if (reading.startedMs < current.serviceStartedMs) return track;
    } else if (elapsed === null || startedAt < current.startedAt - START_TOLERANCE_MS) return track;
  }
  return { ...track, interrupted: null, matched: null, pending: {
    id: reading.id, serviceStartedMs: reading.startedMs ?? undefined, serviceClockKnown: elapsed !== null,
    startedAt, respondedAt: perfNow, replacing, origin: "status",
  } };
}

/** The status says the pending request ended (its id is `last_enrollment`): end it with that result. */
export function applyLastEnrollment(track: EnrollmentTrack, last: unknown): EnrollmentTrack {
  const result = parseEnrollmentResult(last);
  if (!result || track.pending?.id !== result.id) return track;
  return { ...track, pending: null, matched: result };
}

export type AttemptView =
  | { phase: "pending"; id: string; elapsedMs: number; overdue: boolean; replacing: boolean; joined: boolean }
  | { phase: "interrupted"; id: string; replacing: boolean }
  | { phase: EnrollmentOutcome; id: string; result: EnrollmentResult; restored: boolean };


/**
 * The panel's latest accepted request takes precedence over results from the stream or `last_enrollment`
 * received without a local request. A later saved enrolment hides an old failure, and clearing hides 「已保存」.
 * `now` is performance.now(), the clock the pending request's start is kept on.
 */
export function attemptView(
  track: EnrollmentTrack, last: unknown, enrolledMs: number | null, now: number, enrolled = true,
): AttemptView | null {
  if (track.pending) {
    const elapsedMs = Math.max(0, now - track.pending.startedAt);
    return {
      phase: "pending", id: track.pending.id, elapsedMs, overdue: track.pending.checked === true,
      replacing: track.pending.replacing, joined: track.pending.origin !== "panel",
    };
  }
  if (track.interrupted && !track.matched) {
    return { phase: "interrupted", id: track.interrupted.id, replacing: track.interrupted.replacing };
  }
  const restoredResult = parseEnrollmentResult(last);
  const streamed = track.results.length ? track.results[track.results.length - 1] : null;
  let result = track.matched ?? streamed;
  let restored = false;
  if (!track.matched && restoredResult && restoredResult.id !== streamed?.id && (!streamed || restoredResult.atMs > streamed.atMs)) {
    result = restoredResult;
    restored = true;
  }
  if (!result) return null;
  if (result.outcome !== "saved" && enrolledMs !== null && enrolledMs > result.atMs) return null;
  if (result.outcome === "saved" && !enrolled) return null;
  return { phase: result.outcome, id: result.id, result, restored };
}

/** Plain words for an ended request. `enrolled` is the status's flag after it: whether an older enrolment is in use. */
export function outcomeText(view: Exclude<AttemptView, { phase: "pending" }>, enrolled: boolean): {
  tone: "ok" | "warn" | "bad"; title: string; body: string | null; retry: boolean;
} {
  const kept = enrolled ? "原来的登记仍然有效。" : "";
  switch (view.phase) {
    case "saved": {
      const count = view.result.sampleCount;
      return { tone: "ok", title: "登记已保存", body: count !== null ? `用了 ${count} 个样本，感知现在认得你。` : "感知现在认得你。", retry: false };
    }
    case "no_qualified_frames":
      return {
        tone: "warn", title: "没有合格画面，这次没登记上",
        body: `10 秒里没拍到足够清楚的正脸。请正对摄像头、离近一点、让脸上光线亮一些，画面里只留你一个人，再试一次。${kept}`,
        retry: true,
      };
    case "save_failed":
      return enrolled
        ? { tone: "warn", title: "这次重新登记没保存上", body: "画面采到了，但写入本机失败，仍在用原来的登记。可以再试一次。", retry: true }
        : { tone: "bad", title: "登记没保存上", body: "画面采到了，但写入本机失败，现在还没有登记。请再试一次；一直失败就看看感知日志。", retry: true };
    case "interrupted":
      // The epoch changed while it was in progress: the service restarted, so no result will come for it.
      return {
        tone: "warn", title: "服务重启，这次登记中断了",
        body: `登记还没出结果服务就重启了，这次没有结果。${kept}可以再登记一次。`,
        retry: true,
      };
    case "cancelled":
      return {
        tone: "warn", title: "登记已取消",
        body: `采样中途登记被清除、感知重启或连接断开，这次没有结果。${kept}`,
        retry: true,
      };
  }
}
