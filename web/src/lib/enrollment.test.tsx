import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import type { StreamEvent } from "../api/types";
import {
  ENROLL_OVERDUE_MS, applyEnrollmentEvents, applyLastEnrollment, attemptView, emptyEnrollmentTrack, outcomeText,
  parseEnrollmentResult, startEnrollment, type AttemptView, type EnrollmentTrack,
} from "./enrollment";
import { enrollmentView, type PerceptionStatus } from "./perception";
import { AttemptLine, EnrollmentBlock } from "../sections/Enrollment";
import { StoreProvider } from "../store";
import { api } from "../api/client";

beforeAll(() => {
  const storage = { getItem: () => null, setItem: () => undefined, removeItem: () => undefined };
  vi.stubGlobal("window", {
    location: { hash: "" }, localStorage: storage, sessionStorage: storage, innerWidth: 1440,
    matchMedia: () => ({ matches: false, addEventListener: () => undefined, removeEventListener: () => undefined }),
    addEventListener: () => undefined, removeEventListener: () => undefined,
    setInterval: () => 0, clearInterval: () => undefined,
  });
  vi.stubGlobal("localStorage", storage);
  vi.stubGlobal("sessionStorage", storage);
});
afterAll(() => vi.unstubAllGlobals());

const T = 1_800_000_000_000;
const A = "a".repeat(32);
const B = "b".repeat(32);
const result = (seq: number, data: Record<string, unknown>): StreamEvent => ({
  seq, ts_ms: (data.at_ms as number) ?? T, kind: "enrollment_result", turn_id: null, data,
});
const saved = (id: string, at = T + 5_000) => ({ enrollment_id: id, outcome: "saved", at_ms: at, enrolled_ms: at - 10, sample_count: 5 });
const ended = (id: string, outcome: string, at = T + 5_000) => ({ enrollment_id: id, outcome, at_ms: at });
const pendingA: EnrollmentTrack = startEnrollment(emptyEnrollmentTrack, { id: A, startedAt: T, respondedAt: T, replacing: false, origin: "panel" });

describe("enrollment results by enrollment_id", () => {
  it("reads enrollment_result and last_enrollment, keeping metadata for saved only", () => {
    expect(parseEnrollmentResult(saved(A))).toEqual({ id: A, outcome: "saved", atMs: T + 5_000, enrolledMs: T + 4_990, sampleCount: 5 });
    expect(parseEnrollmentResult({ ...ended(A, "no_qualified_frames"), sample_count: 3 }))
      .toEqual({ id: A, outcome: "no_qualified_frames", atMs: T + 5_000, enrolledMs: null, sampleCount: null });
    for (const bad of [null, "x", {}, ended(A, "done"), { ...ended(A, "saved"), at_ms: "1" }, ended("", "cancelled")]) {
      expect(parseEnrollmentResult(bad)).toBeNull();
    }
  });

  it("ends the pending request only with its own id; replayed events are not added twice", () => {
    const other = applyEnrollmentEvents(pendingA, [result(1, ended(B, "cancelled"))]);
    expect(other.pending?.id).toBe(A);
    const done = applyEnrollmentEvents(other, [result(2, ended(A, "no_qualified_frames"))]);
    expect(done.pending).toBeNull();
    expect(done.results.map((r) => r.id)).toEqual([B, A]);
    // A reconnect that resends the same event changes nothing.
    expect(applyEnrollmentEvents(done, [result(2, ended(A, "no_qualified_frames"))])).toBe(done);
    // Unrelated events leave the track as it was.
    expect(applyEnrollmentEvents(done, [{ seq: 3, ts_ms: T, kind: "state", turn_id: null, data: {} }])).toBe(done);
  });

  it("a result that beats its POST answer is matched when the answer comes", () => {
    const early = applyEnrollmentEvents(emptyEnrollmentTrack, [result(1, saved(A)), result(2, ended(B, "cancelled"))]);
    const after = startEnrollment(early, { id: A, startedAt: T, respondedAt: T, replacing: true, origin: "panel" });
    expect(after.pending).toBeNull();
    expect(attemptView(after, null, T + 4_990, T + 6_000)).toMatchObject({ id: A, phase: "saved" });
  });

  it("keeps the accepted request's result after unrelated results, cache eviction, and replay", () => {
    const own = result(1, ended(A, "no_qualified_frames"));
    const others = Array.from({ length: 12 }, (_, i) => result(i + 2, ended(`other-${i}`, "cancelled")));
    const done = applyEnrollmentEvents(pendingA, [own, ...others]);
    expect(done.pending).toBeNull();
    expect(applyEnrollmentEvents(done, [own])).toBe(done);
    expect(attemptView(done, ended(B, "cancelled", T + 12_000), null, T + 15_000))
      .toMatchObject({ id: A, phase: "no_qualified_frames" });

    const retry = startEnrollment(done, { id: B, startedAt: T + 15_000, respondedAt: T + 15_000, replacing: false, origin: "panel" });
    expect(attemptView(applyEnrollmentEvents(retry, [own]), null, null, T + 16_000))
      .toMatchObject({ id: B, phase: "pending" });
  });

  it("last_enrollment ends the pending request when the stream result was missed", () => {
    expect(applyLastEnrollment(pendingA, ended(B, "saved"))).toBe(pendingA);
    expect(applyLastEnrollment(pendingA, null)).toBe(pendingA);
    const done = applyLastEnrollment(pendingA, ended(A, "save_failed"));
    expect(done.pending).toBeNull();
    const unrelated = ended(B, "cancelled", T + 9_000);
    const after = applyEnrollmentEvents(done, [result(1, unrelated)]);
    expect(attemptView(after, unrelated, null, T + 20_000)).toMatchObject({ id: A, phase: "save_failed", restored: false });
  });

  it("counts elapsed time and waits for the deadline status check before offering retry", () => {
    expect(attemptView(pendingA, null, null, T + 3_400)).toMatchObject({ phase: "pending", elapsedMs: 3_400, overdue: false });
    expect(attemptView(pendingA, null, null, T + ENROLL_OVERDUE_MS)).toMatchObject({ overdue: false });
    const checked = { ...pendingA, pending: { ...pendingA.pending!, checked: true } };
    expect(attemptView(checked, null, null, T + ENROLL_OVERDUE_MS)).toMatchObject({ overdue: true });
  });

  it("restores the latest result from last_enrollment after a reload; a newer stream result wins", () => {
    expect(attemptView(emptyEnrollmentTrack, null, null, T)).toBeNull();
    expect(attemptView(emptyEnrollmentTrack, ended(A, "no_qualified_frames"), null, T))
      .toMatchObject({ phase: "no_qualified_frames", id: A, restored: true });
    const streamed = applyEnrollmentEvents(emptyEnrollmentTrack, [result(1, ended(B, "cancelled", T + 9_000))]);
    expect(attemptView(streamed, ended(A, "no_qualified_frames", T + 5_000), null, T)).toMatchObject({ id: B, restored: false });
    expect(attemptView(streamed, ended(B, "cancelled", T + 9_000), null, T)).toMatchObject({ id: B, restored: false });
  });

  it("hides 「已保存」 once the enrolment has been cleared", () => {
    expect(attemptView(emptyEnrollmentTrack, saved(A), null, T, true)?.phase).toBe("saved");
    expect(attemptView(emptyEnrollmentTrack, saved(A), null, T, false)).toBeNull();
  });

  it("hides a failed result once an enrolment saved after it is loaded", () => {
    expect(attemptView(emptyEnrollmentTrack, ended(A, "no_qualified_frames", T), T + 60_000, T)).toBeNull();
    expect(attemptView(emptyEnrollmentTrack, ended(A, "no_qualified_frames", T), T - 60_000, T)?.phase).toBe("no_qualified_frames");
  });

  it("says each outcome in plain words, with a retry for everything but saved", () => {
    const view = (outcome: string): Exclude<AttemptView, { phase: "pending" }> =>
      attemptView(emptyEnrollmentTrack, outcome === "saved" ? saved(A) : ended(A, outcome), null, T) as Exclude<AttemptView, { phase: "pending" }>;
    expect(outcomeText(view("saved"), true)).toMatchObject({ tone: "ok", title: "登记已保存", retry: false });
    expect(outcomeText(view("saved"), true).body).toContain("5 个样本");
    const none = outcomeText(view("no_qualified_frames"), false);
    expect(none).toMatchObject({ tone: "warn", title: "没有合格画面，这次没登记上", retry: true });
    expect(none.body).toContain("正对摄像头");
    expect(none.body).not.toContain("原来的登记");
    expect(outcomeText(view("no_qualified_frames"), true).body).toContain("原来的登记仍然有效");
    expect(outcomeText(view("save_failed"), false)).toMatchObject({ tone: "bad", title: "登记没保存上", retry: true });
    expect(outcomeText(view("save_failed"), true)).toMatchObject({ tone: "warn", title: "这次重新登记没保存上", retry: true });
    expect(outcomeText(view("save_failed"), true).body).toContain("仍在用原来的登记");
    expect(outcomeText(view("cancelled"), false)).toMatchObject({ title: "登记已取消", retry: true });
    for (const outcome of ["saved", "no_qualified_frames", "save_failed", "cancelled"]) {
      expect(JSON.stringify(outcomeText(view(outcome), false))).not.toMatch(/[a-z]+_[a-z]+/);
    }
  });
});

describe("the enrolment block", () => {
  const noop = () => undefined;
  const line = (attempt: AttemptView, enrolled = false) =>
    renderToStaticMarkup(<AttemptLine attempt={attempt} enrolled={enrolled} busy={false} onRetry={noop} />);

  it("in progress: spinner, seconds and what to do; overdue offers another try", () => {
    const html = line(attemptView({ ...pendingA, pending: { ...pendingA.pending!, replacing: true } }, null, null, T + 4_200)!);
    expect(html).toContain("正在登记");
    expect(html).toContain("4 秒");
    expect(html).toContain("spinner");
    expect(html).toContain("成功后覆盖原登记");
    expect(html).toContain(`data-enrollment-id="${A}"`);
    expect(html).toContain('role="status"');
    const checked = { ...pendingA, pending: { ...pendingA.pending!, checked: true } };
    const late = line(attemptView(checked, null, null, T + ENROLL_OVERDUE_MS)!);
    expect(late).toContain("还没收到这次登记的结果");
    expect(late).toContain("面板已补查一次");
    // No promise about how long the service takes.
    expect(late).not.toMatch(/最多 \d+ 秒/);
    expect(late).toContain(">再登记一次<");
  });

  it("a retry button for no qualified frames, a failed save and a cancel; none after saving", () => {
    for (const outcome of ["no_qualified_frames", "save_failed", "cancelled"]) {
      expect(line(attemptView(emptyEnrollmentTrack, ended(A, outcome), null, T)!)).toContain(">再试一次<");
    }
    expect(line(attemptView(emptyEnrollmentTrack, saved(A), null, T)!, true)).not.toContain("再试一次");
  });

  const base: PerceptionStatus = {
    managed: true, status: "running", reason: null, calibration: "ready", source_id: "camera:0", started_ms: 1, restarts: 0,
    last_exit_code: null, hint: "本机感知正在运行。", enrolled: true,
    enrollment: { enrolled_ms: T - 86_400_000, sample_count: 4 }, last_enrollment: null,
  };
  const block = (status: PerceptionStatus) => renderToStaticMarkup(
    <StoreProvider><EnrollmentBlock view={enrollmentView(status)!} status={status} attemptAt={T + 60_000} /></StoreProvider>,
  );

  it("after a reload: last_enrollment shows with its time, and its retry replaces the header's enrol button", () => {
    const status: PerceptionStatus = {
      ...base, status: "needs_enrollment", reason: "not_enrolled", enrolled: false, enrollment: null,
      last_enrollment: ended(A, "no_qualified_frames"),
    };
    const html = block(status);
    expect(html).toContain("没有合格画面，这次没登记上");
    expect(html).toContain("<time");
    expect(html).toContain(">再试一次<");
    expect(html).not.toContain(">登记本人<");
    // The general 「还没有登记本人」 explanation gives way to the attempt's own words.
    expect(html).not.toContain("还没有登记本人");
  });

  it("save failed with an old enrolment: the old time and samples stay, and this save is said to have failed", () => {
    const html = block({ ...base, reason: "enrollment_save_failed", last_enrollment: ended(A, "save_failed") });
    expect(html).toContain("已登记");
    expect(html).toContain("4 个样本");
    expect(html).toContain("这次重新登记没保存上");
    expect(html).toContain(">清除登记<");
    // One explanation, not the status's and the attempt's both.
    expect(html.match(/仍在用原来的登记/g)).toHaveLength(1);
  });

  it("save failed the first time: not enrolled, no metadata", () => {
    const html = block({
      ...base, status: "needs_enrollment", reason: "enrollment_save_failed", enrolled: false, enrollment: null,
      last_enrollment: ended(A, "save_failed"),
    });
    expect(html).toContain("未登记");
    expect(html).toContain("登记没保存上");
    expect(html).not.toContain("个样本");
  });

  it("POST returns the enrollment_id", async () => {
    const answer = { reachable: true, ok: true, error: null, enrollment_id: A };
    const fetch = vi.fn(async () => new Response(JSON.stringify(answer), { status: 200 }));
    vi.stubGlobal("fetch", fetch);
    expect(await api.enrollPerception()).toEqual(answer);
    expect(fetch).toHaveBeenCalledWith("/dashboard/perception/enroll", expect.objectContaining({ method: "POST" }));
  });
});
