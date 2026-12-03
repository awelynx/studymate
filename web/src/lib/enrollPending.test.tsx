import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import type { StreamEvent } from "../api/types";
import {
  ENROLL_OVERDUE_MS, applyEnrollmentEvents, applyLastEnrollment, attemptView, emptyEnrollmentTrack, observePendingEnrollment,
  parsePendingEnrollment, rejectEnrollment, startEnrollment, type AttemptView, type EnrollmentTrack,
} from "./enrollment";
import { enrollMessage } from "./perception";
import { conversationNote, voiceSubtitle } from "./voices";
import { AttemptLine } from "../sections/Enrollment";
import { EngineTag } from "../sections/Conversation";

// Service clock (Unix ms) and the page's monotonic clock (performance.now) are unrelated numbers on purpose.
const S = 1_800_000_000_000;
const P = 50_000;
const A = "a".repeat(32);
const B = "b".repeat(32);
const pendingOf = (id: string, startedMs: number) => ({ enrollment_id: id, started_ms: startedMs });
const result = (seq: number, id: string, outcome: string, at: number): StreamEvent =>
  ({ seq, ts_ms: at, kind: "enrollment_result", turn_id: null, data: { enrollment_id: id, outcome, at_ms: at } });
const line = (attempt: AttemptView) => renderToStaticMarkup(
  <AttemptLine attempt={attempt} enrolled={false} busy={false} onRetry={() => undefined} />,
);
const pendingView = (track: EnrollmentTrack, now: number) => {
  const view = attemptView(track, null, null, now);
  if (view?.phase !== "pending") throw new Error("not pending");
  return view;
};

describe("pending_enrollment", () => {
  it("reads {enrollment_id, started_ms}; null and malformed values are nothing", () => {
    expect(parsePendingEnrollment(pendingOf(A, S))).toEqual({ id: A, startedMs: S });
    for (const bad of [null, undefined, "x", {}, pendingOf("", S), pendingOf(A, -1), pendingOf(A, 1.5), { enrollment_id: A, started_ms: "1" }]) {
      expect(parsePendingEnrollment(bad)).toBeNull();
    }
  });

  it("after a reload: restored as in progress, aged by the service clock and counted on", () => {
    // Read 6 s after the service started it.
    const track = observePendingEnrollment(emptyEnrollmentTrack, pendingOf(A, S), S + 6_000, P, false);
    expect(track.pending).toMatchObject({ id: A, origin: "status", replacing: false });
    expect(pendingView(track, P).elapsedMs).toBe(6_000);
    expect(pendingView(track, P).joined).toBe(true);
    expect(pendingView(track, P + 3_000).elapsedMs).toBe(9_000);
    const html = line(pendingView(track, P + 2_000));
    expect(html).toContain("已有一次登记在进行");
    expect(html).toContain(">8 秒<");
    expect(html).toContain("采样最多 10 秒");
    // Says what the sampling limit is, never when the result will come.
    expect(html).not.toMatch(/\d+ 秒(内|后)(给|出|有)/);
  });

  it("without server_now_ms (a stream event) it counts from the local arrival; a later GET places it", () => {
    const blind = observePendingEnrollment(emptyEnrollmentTrack, pendingOf(A, S), null, P, true);
    expect(pendingView(blind, P).elapsedMs).toBe(0);
    expect(blind.pending?.replacing).toBe(true);
    // Another stream event cannot move it: it has no service clock.
    expect(observePendingEnrollment(blind, pendingOf(A, S), null, P + 300, true)).toBe(blind);
    const placed = observePendingEnrollment(blind, pendingOf(A, S), S + 5_000, P + 500, true);
    expect(pendingView(placed, P + 500).elapsedMs).toBe(5_000);
  });

  it("a later reading moves the start only when it is more than a second off (no jumping seconds)", () => {
    const track = observePendingEnrollment(emptyEnrollmentTrack, pendingOf(A, S), S + 4_000, P, false);
    expect(observePendingEnrollment(track, pendingOf(A, S), S + 6_800, P + 2_000, false)).toBe(track);
    const moved = observePendingEnrollment(track, pendingOf(A, S), S + 8_000, P + 2_000, false);
    expect(pendingView(moved, P + 2_000).elapsedMs).toBe(8_000);
  });

  it("null, a stale reading of an ended request, and an older request leave the track alone", () => {
    const track = observePendingEnrollment(emptyEnrollmentTrack, pendingOf(A, S), S + 1_000, P, false);
    // null does not end the wait: the result or the overdue check does.
    expect(observePendingEnrollment(track, null, S + 2_000, P + 1_000, false)).toBe(track);
    const done = applyEnrollmentEvents(track, [result(1, A, "saved", S + 7_000)]);
    expect(done.pending).toBeNull();
    expect(observePendingEnrollment(done, pendingOf(A, S), S + 7_100, P + 6_100, false)).toBe(done);
    expect(attemptView(done, null, null, P + 6_100)?.phase).toBe("saved");
    // B started 10 s before A: a reading from before A was accepted.
    expect(observePendingEnrollment(track, pendingOf(B, S - 10_000), S + 1_000, P, false)).toBe(track);
  });

  it("a newer request than the tracked one is followed: the service runs one at a time", () => {
    const track = observePendingEnrollment(emptyEnrollmentTrack, pendingOf(A, S), S + 1_000, P, false);
    const next = observePendingEnrollment(track, pendingOf(B, S + 20_000), S + 21_000, P + 20_000, true);
    expect(next.pending).toMatchObject({ id: B, origin: "status", replacing: true });
    expect(pendingView(next, P + 20_000).elapsedMs).toBe(1_000);
  });

  it("last_enrollment with the restored id ends it with that result", () => {
    const track = observePendingEnrollment(emptyEnrollmentTrack, pendingOf(A, S), S + 1_000, P, false);
    const ended = applyLastEnrollment(track, { enrollment_id: A, outcome: "no_qualified_frames", at_ms: S + 11_000 });
    expect(ended.pending).toBeNull();
    expect(attemptView(ended, null, null, P + 12_000)?.phase).toBe("no_qualified_frames");
  });

  it("drops and ignores provisional status for a rejected POST while still tracking other requests", () => {
    const request = pendingOf(A, S);
    const track = observePendingEnrollment(emptyEnrollmentTrack, request, S + 300, P, false);
    const rejected = rejectEnrollment(track, A);
    expect(rejected.pending).toBeNull();
    expect(observePendingEnrollment(rejected, request, S + 500, P + 200, false)).toBe(rejected);
    const next = observePendingEnrollment(rejected, pendingOf(B, S + 600), S + 700, P + 400, false);
    expect(rejectEnrollment(next, A).pending?.id).toBe(B);
  });
});

describe("source_busy names the running request", () => {
  it("the panel follows that id to its result, shown as a request already in progress", () => {
    const busy = startEnrollment(emptyEnrollmentTrack, { id: A, startedAt: P, respondedAt: P, replacing: false, origin: "busy" });
    expect(pendingView(busy, P + 1_000).joined).toBe(true);
    expect(line(pendingView(busy, P + 1_000))).toContain("已有一次登记在进行");
    // The status read right after the answer places its start on the service clock.
    const placed = observePendingEnrollment(busy, pendingOf(A, S), S + 7_000, P + 200, false);
    expect(pendingView(placed, P + 200).elapsedMs).toBe(7_000);
    const done = applyEnrollmentEvents(placed, [result(4, A, "cancelled", S + 9_000)]);
    expect(attemptView(done, null, null, P + 3_000)).toMatchObject({ phase: "cancelled", id: A });
  });

  it("joining the request already tracked keeps its start; this page's own POST is not a joined one", () => {
    const restored = observePendingEnrollment(emptyEnrollmentTrack, pendingOf(A, S), S + 5_000, P, false);
    const joined = startEnrollment(restored, { id: A, startedAt: P + 1_000, respondedAt: P + 1_000, replacing: false, origin: "busy" });
    expect(joined.pending?.startedAt).toBe(P - 5_000);
    const own = startEnrollment(emptyEnrollmentTrack, { id: B, startedAt: P, respondedAt: P, replacing: false, origin: "panel" });
    expect(line(pendingView(own, P + 2_000))).toContain("正在登记");
    expect(line(pendingView(own, P + 2_000))).not.toContain("已有一次登记在进行");
  });

  it("a result that beat the source_busy answer ends it at once", () => {
    const early = applyEnrollmentEvents(emptyEnrollmentTrack, [result(1, A, "saved", S)]);
    const busy = startEnrollment(early, { id: A, startedAt: P, respondedAt: P, replacing: false, origin: "busy" });
    expect(busy.pending).toBeNull();
    expect(busy.matched?.id).toBe(A);
  });

  it("overdue: a missed result is a timeout, with another try", () => {
    const busy = startEnrollment(emptyEnrollmentTrack, { id: A, startedAt: P, respondedAt: P, replacing: false, origin: "busy", checked: true });
    const html = line(pendingView(busy, P + ENROLL_OVERDUE_MS));
    expect(html).toContain("还没收到这次登记的结果");
    expect(html).toContain("结果可能没送到");
    expect(html).toContain(">再登记一次<");
  });

  it("an older service's source_busy without an id still says so in words", () => {
    expect(enrollMessage({ reachable: true, ok: false, error: "source_busy" }, null).text).toContain("已有一次登记在进行");
  });
});

describe("chat drawer copy", () => {
  it("the voice popover's subtitle follows the current engine", () => {
    expect(voiceSubtitle({ provider: "kokoro", voice: "af_heart" })).toBe("本机 Kokoro：提醒播报和本机连续对话都用它");
    expect(voiceSubtitle({ provider: "voicestudio", voice: "雷塞" })).toBe("本机 VoiceStudio：提醒播报和本机连续对话都用它");
    expect(voiceSubtitle(null)).toBe("提醒播报和连续对话用的声音");
    expect(voiceSubtitle({ provider: "openai", voice: "alloy" })).toContain("云端 OpenAI：用于之后的云端连续对话");
  });

  it("switching during a local conversation: sentences already being synthesized or played finish", () => {
    expect(conversationNote({ active: true, engine: "local" })).toContain("已经开始合成或播放的句子会说完，下一句起换新声线");
  });

  it("each history row carries its engine", () => {
    expect(renderToStaticMarkup(<EngineTag engine="local" />)).toContain(">本机运行<");
    const cloud = renderToStaticMarkup(<EngineTag engine="openai_realtime" />);
    expect(cloud).toContain(">云端<");
    expect(cloud).toContain("cv-history-engine-cloud");
    expect(renderToStaticMarkup(<EngineTag engine={null} />)).toBe("");
  });
});
