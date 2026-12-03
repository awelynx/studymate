import { ApiError } from "../api/client";
import type { StreamEvent } from "../api/types";
import type { EnrollmentInterrupted } from "./enrollment";

/**
 * Service generations (docs/dashboard-service-contract.md, 「实时事件」): /health, the mode POST answer and every SSE
 * data frame carry `epoch` and `seq`. Within one epoch seqs only grow; a new epoch (the service restarted or opened
 * another database) makes every seq the page holds meaningless. The page then drops its cursor and everything keyed
 * by seq and reads the whole state again (the store is mounted afresh), then streams with the new epoch.
 */

export function readEpoch(value: unknown): string | null {
  return typeof value === "string" && value !== "" ? value : null;
}

const readSeq = (seq: unknown): number | null =>
  typeof seq === "number" && Number.isSafeInteger(seq) && seq >= 0 ? seq : null;

/**
 * The stream's 409 for a stale `epoch` parameter: `{detail: {code: "epoch_mismatch", epoch, seq}}`. Returns the
 * service's current epoch and cursor, or undefined when the error is something else.
 */
export function epochMismatchOf(error: unknown): { epoch: string | null; seq: number | null } | undefined {
  if (!(error instanceof ApiError) || error.status !== 409) return undefined;
  try {
    const detail = JSON.parse(error.detail) as Record<string, unknown>;
    if (detail && detail.code === "epoch_mismatch") return { epoch: readEpoch(detail.epoch), seq: readSeq(detail.seq) };
  } catch {
    // Not the epoch answer.
  }
  return undefined;
}

/** Why the page started over, for the status bar. `at` is page time (Date.now) of the reload. */
export interface EpochReset {
  at: number;
  from: string;
  to: string | null;
  why: "health" | "stream" | "rejected" | "answer" | "perception";
  /** Resume point in the new epoch, if the first evidence of the change supplied one. */
  resumeAfter: number | null;
}

export const EPOCH_WHY: Record<EpochReset["why"], string> = {
  health: "健康检查",
  stream: "实时事件",
  rejected: "续接请求被服务拒绝（409）",
  answer: "模式切换回执",
  perception: "感知状态",
};

/** First eight characters, enough to tell two generations apart in a hint. */
export const shortEpoch = (epoch: string | null) => (epoch ? epoch.slice(0, 8) : "未知");

/**
 * The epoch one store generation belongs to. `see` records the epoch of an answer: the first one names the generation
 * (unless it was passed in), the same one again is fine, another one ends this generation: `onChange` is called once
 * and every later call reports true, so the caller drops whatever it was about to apply. `rejected` is the stream's
 * 409 for a stale cursor; it ends the generation even when the body did not name the new epoch.
 */
export class EpochGuard {
  private ended = false;

  constructor(private current: string | null, private readonly onChange: (reset: Omit<EpochReset, "at">) => void) {}

  get epoch(): string | null { return this.current; }
  get over(): boolean { return this.ended; }

  see(value: unknown, why: EpochReset["why"], seq?: unknown, replayEvent = false): boolean {
    if (this.ended) return true;
    const seen = readEpoch(value);
    if (seen === null) return false;
    if (this.current === null) {
      this.current = seen;
      return false;
    }
    if (seen === this.current) return false;
    const cursor = readSeq(seq);
    const resumeAfter = cursor !== null && replayEvent ? Math.max(0, cursor - 1) : cursor;
    this.end({ from: this.current, to: seen, why, resumeAfter });
    return true;
  }

  /** A delivery of stream frames: true when one of them is from another generation (nothing of it is applied). */
  seeEvents(events: StreamEvent[]): boolean {
    if (this.ended) return true;
    return events.some((event) => this.see(event.epoch, "stream", event.seq, true));
  }

  /** Whether `error` is the stream's epoch 409; if so this generation ends. */
  rejected(error: unknown): boolean {
    if (this.ended) return true;
    const mismatch = epochMismatchOf(error);
    if (!mismatch) return false;
    this.end({
      from: this.current ?? "", to: mismatch.epoch, why: "rejected",
      resumeAfter: mismatch.epoch === null ? null : mismatch.seq,
    });
    return true;
  }

  private end(reset: Omit<EpochReset, "at">) {
    this.ended = true;
    this.onChange(reset);
  }
}

/** The next store generation after a reset: a new key mounts a fresh store that knows the new epoch. */
export interface Generation {
  key: number; epoch: string | null; reset: EpochReset | null;
  /** The enrolment request the ended generation was waiting on: the restart cut it short. */
  interruptedEnrollment: EnrollmentInterrupted | null;
}
export const firstGeneration = (): Generation => ({ key: 0, epoch: null, reset: null, interruptedEnrollment: null });
export function nextGeneration(
  current: Generation, reset: Omit<EpochReset, "at">, at: number, interruptedEnrollment: EnrollmentInterrupted | null = null,
): Generation {
  return { key: current.key + 1, epoch: reset.to, reset: { ...reset, at }, interruptedEnrollment };
}
