import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import {
  ENROLL_OVERDUE_MS, applyEnrollmentEvents, attemptView, emptyEnrollmentTrack, enrollmentAfterRestart, enrollmentDeadline,
  interruptedBy, observePendingEnrollment, outcomeText, serverNowOf, startEnrollment, type AttemptView, type EnrollmentTrack,
} from "./enrollment";
import { EPOCH_WHY, EpochGuard, firstGeneration, nextGeneration } from "./epoch";
import { AttemptLine } from "../sections/Enrollment";

// Service clock (Unix ms) and the page's monotonic clock (performance.now) are unrelated numbers on purpose.
const S = 1_800_000_000_000;
const P = 70_000;
const A = "a".repeat(32);
const B = "b".repeat(32);
const E1 = "1".repeat(32);
const E2 = "2".repeat(32);
const pendingOf = (id: string, startedMs: number) => ({ enrollment_id: id, started_ms: startedMs });
const line = (attempt: AttemptView, enrolled = false) => renderToStaticMarkup(
  <AttemptLine attempt={attempt} enrolled={enrolled} busy={false} onRetry={() => undefined} />,
);
const pendingView = (track: EnrollmentTrack, now: number) => {
  const view = attemptView(track, null, null, now);
  if (view?.phase !== "pending") throw new Error("not pending");
  return view;
};

describe("15 s counts from the POST's accepted or source_busy answer", () => {
  it("accepted: the check is due 15 s after the answer arrived, whatever started_ms says", () => {
    const own = startEnrollment(emptyEnrollmentTrack, { id: A, startedAt: P, respondedAt: P, replacing: false, origin: "panel" });
    expect(enrollmentDeadline(own.pending!)).toBe(P + ENROLL_OVERDUE_MS);
    // The status read right after the answer says the service began 3 s earlier: the seconds move, the deadline does not.
    const placed = observePendingEnrollment(own, pendingOf(A, S), S + 3_000, P + 100, false);
    expect(pendingView(placed, P + 100).elapsedMs).toBe(3_000);
    expect(enrollmentDeadline(placed.pending!)).toBe(P + ENROLL_OVERDUE_MS);
  });

  it("source_busy joining a request read from the status arms the check from that answer, not from the reading", () => {
    // Read after a reload, 9 s into the request.
    const restored = observePendingEnrollment(emptyEnrollmentTrack, pendingOf(A, S), S + 9_000, P, false);
    expect(enrollmentDeadline(restored.pending!)).toBe(P + ENROLL_OVERDUE_MS);
    const busy = startEnrollment(restored, { id: A, startedAt: P + 4_000, respondedAt: P + 4_000, replacing: false, origin: "busy" });
    expect(enrollmentDeadline(busy.pending!)).toBe(P + 4_000 + ENROLL_OVERDUE_MS);
    // The seconds still count from the service's start of the request.
    expect(pendingView(busy, P + 4_000).elapsedMs).toBe(13_000);
    expect(busy.pending?.origin).toBe("busy");
  });

  it("a source_busy answer after the check re-arms it", () => {
    const own = startEnrollment(emptyEnrollmentTrack, { id: A, startedAt: P, respondedAt: P, replacing: false, origin: "panel" });
    const overdue = { ...own, pending: { ...own.pending!, checked: true } };
    expect(attemptView(overdue, null, null, P + 16_000)).toMatchObject({ phase: "pending", overdue: true });
    const again = startEnrollment(overdue, { id: A, startedAt: P + 17_000, respondedAt: P + 17_000, replacing: false, origin: "busy" });
    expect(again.pending).toMatchObject({ checked: false, respondedAt: P + 17_000, startedAt: P, origin: "panel" });
  });

  it("a request only read from the status counts from that reading's local arrival", () => {
    const blind = observePendingEnrollment(emptyEnrollmentTrack, pendingOf(B, S), null, P + 2_000, false);
    expect(blind.pending).toMatchObject({ startedAt: P + 2_000, respondedAt: P + 2_000 });
    expect(enrollmentDeadline(blind.pending!)).toBe(P + 2_000 + ENROLL_OVERDUE_MS);
  });
});

describe("server_now_ms gives the elapsed seconds", () => {
  it("reads only a positive integer", () => {
    expect(serverNowOf(S)).toBe(S);
    for (const bad of [undefined, null, "1", 0, -5, 1.5, Number.NaN]) expect(serverNowOf(bad)).toBeNull();
  });

  it("elapsed = server_now_ms - started_ms at arrival, then counted on the page's clock", () => {
    const track = observePendingEnrollment(emptyEnrollmentTrack, pendingOf(A, S), S + 6_400, P, false);
    expect(pendingView(track, P).elapsedMs).toBe(6_400);
    expect(pendingView(track, P + 2_000).elapsedMs).toBe(8_400);
    expect(line(pendingView(track, P + 2_000))).toContain(">8 秒<");
    // A service clock behind started_ms never shows negative seconds.
    expect(pendingView(observePendingEnrollment(emptyEnrollmentTrack, pendingOf(A, S), S - 500, P, false), P).elapsedMs).toBe(0);
  });

  it("uses the first service clock after a local estimate even when it moves the start by less than one second", () => {
    const own = startEnrollment(emptyEnrollmentTrack, { id: A, startedAt: P, respondedAt: P, replacing: false, origin: "panel" });
    const status = observePendingEnrollment(own, pendingOf(A, S), null, P + 50, false);
    const placed = observePendingEnrollment(status, pendingOf(A, S), S + 800, P + 100, false);
    expect(pendingView(placed, P + 100).elapsedMs).toBe(800);
    expect(enrollmentDeadline(placed.pending!)).toBe(P + ENROLL_OVERDUE_MS);
  });

  it("tracks a status request with an id but no start, counting from the local arrival", () => {
    const placed = observePendingEnrollment(emptyEnrollmentTrack, { enrollment_id: A }, S + 10_000, P, false);
    expect(pendingView(placed, P + 1_500).elapsedMs).toBe(1_500);
    expect(enrollmentDeadline(placed.pending!)).toBe(P + ENROLL_OVERDUE_MS);
    const confirmed = observePendingEnrollment(placed, pendingOf(A, S), S + 11_500, P + 1_500, false);
    expect(pendingView(confirmed, P + 1_500).elapsedMs).toBe(11_500);
  });
});

describe("an epoch change interrupts the request in progress", () => {
  it("the next generation shows 「服务重启，这次登记中断了」 with a retry, without waiting for the timeout", () => {
    const own = startEnrollment(emptyEnrollmentTrack, { id: A, startedAt: P, respondedAt: P, replacing: true, origin: "panel" });
    const resets: unknown[] = [];
    let handed: ReturnType<typeof interruptedBy> = null;
    const guard = new EpochGuard(E1, (reset) => { resets.push(reset); handed = interruptedBy(own); });
    // The perception-status GET answers with another epoch 2 s in: well before the 15 s check.
    expect(guard.see(E2, "perception")).toBe(true);
    expect(resets).toEqual([{ from: E1, to: E2, why: "perception", resumeAfter: null }]);
    expect(EPOCH_WHY.perception).toBe("感知状态");
    const next = nextGeneration(firstGeneration(), resets[0] as never, 123, handed);
    expect(next.interruptedEnrollment).toEqual({ id: A, replacing: true });
    const track = enrollmentAfterRestart(next.interruptedEnrollment);
    const view = attemptView(track, null, null, P + 2_000, true)!;
    expect(view).toEqual({ phase: "interrupted", id: A, replacing: true });
    const html = line(view, true);
    expect(html).toContain("服务重启，这次登记中断了");
    expect(html).toContain("原来的登记仍然有效");
    expect(html).toContain(">再试一次<");
    expect(html).toContain('data-outcome="interrupted"');
    expect(html).not.toContain("还没收到这次登记的结果");
    expect(outcomeText(view as Exclude<AttemptView, { phase: "pending" }>, false).body).not.toContain("原来的登记");
  });

  it("the same epoch, or none, keeps the wait; with nothing pending nothing is interrupted", () => {
    const guard = new EpochGuard(E1, () => undefined);
    expect(guard.see(E1, "perception")).toBe(false);
    expect(guard.see(undefined, "perception")).toBe(false);
    expect(interruptedBy(emptyEnrollmentTrack)).toBeNull();
    expect(enrollmentAfterRestart(null)).toBe(emptyEnrollmentTrack);
  });

  it("a retry, a newer request read from the status, or a new result replaces the interrupted line", () => {
    const track = enrollmentAfterRestart({ id: A, replacing: false });
    const retried = startEnrollment(track, { id: B, startedAt: P, respondedAt: P, replacing: false, origin: "panel" });
    expect(retried.interrupted).toBeNull();
    expect(attemptView(retried, null, null, P)?.phase).toBe("pending");
    const other = observePendingEnrollment(track, pendingOf(B, S), S + 1_000, P, false);
    expect(other.interrupted).toBeNull();
    const ended = applyEnrollmentEvents(track, [{
      seq: 1, ts_ms: S, kind: "enrollment_result", turn_id: null, data: { enrollment_id: B, outcome: "saved", at_ms: S },
    }]);
    expect(attemptView(ended, null, null, P)?.phase).toBe("saved");
    // A restart before the retry was answered still hands the interrupted request on.
    expect(interruptedBy(track)).toEqual({ id: A, replacing: false });
  });
});
