import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { adaptDifferences, demoFlag, differenceLabel, differenceValue, isDemoProfile } from "./demo";
import { clearMessage, enrollmentView, type PerceptionStatus } from "./perception";
import { DemoDifferences, DemoMarker } from "../sections/StatusBar";
import { DemoBadge } from "../components/ui";
import { RecordView } from "../sections/History";
import { DecisionDetail } from "../sections/DecisionDetail";
import { CLEAR_CONSEQUENCE, EnrollmentBlock, enrolledAt } from "../sections/Enrollment";
import { StoreProvider } from "../store";
import { api } from "../api/client";
import type { DecisionRecord, SessionRecord } from "../api/types";

beforeAll(() => {
  const storage = { getItem: () => null, setItem: () => undefined, removeItem: () => undefined };
  vi.stubGlobal("window", {
    location: { hash: "" }, localStorage: storage, sessionStorage: storage, innerWidth: 1440,
    matchMedia: () => ({ matches: false, addEventListener: () => undefined, removeEventListener: () => undefined }),
    addEventListener: () => undefined, removeEventListener: () => undefined,
  });
  vi.stubGlobal("localStorage", storage);
  vi.stubGlobal("sessionStorage", storage);
});
afterAll(() => vi.unstubAllGlobals());

// GET /health as docs/dashboard-service-contract.md writes it for the sample demo configuration.
const DEMO_HEALTH = {
  config_profile: "demo",
  config_differences: [
    { key: "agent.policy.cooldown_seconds", standard: 300, demo: 60 },
    { key: "agent.policy.max_suggestions", standard: 3, demo: 6 },
    { key: "agent.policy.repeated_rejection_cooldown_seconds", standard: 900, demo: 180 },
    { key: "agent.policy.spacing_seconds", standard: 600, demo: 120 },
    { key: "agent.probes.count", standard: 2, demo: 0 },
    { key: "agent.state.auto_away_rest_seconds", standard: 120, demo: 30 },
    { key: "consolidation_min_minutes", standard: 5, demo: 1 },
  ],
};

describe("「演示参数」 in the status bar", () => {
  it("appears for demo only; standard, a missing field and unknown values show nothing", () => {
    expect(demoFlag(DEMO_HEALTH)?.differences).toHaveLength(7);
    expect(demoFlag({ config_profile: "standard", config_differences: [] })).toBeNull();
    expect(demoFlag({})).toBeNull();
    expect(demoFlag(null)).toBeNull();
    expect(demoFlag({ config_profile: "DEMO" })).toBeNull();
    // demo without a list still shows the mark, with an empty table.
    expect(demoFlag({ config_profile: "demo" })).toEqual({ differences: [] });
  });

  it("drops malformed rows instead of showing raw values", () => {
    expect(adaptDifferences([
      { key: "a", standard: 1, demo: 2 }, { key: "b", standard: "1", demo: 2 }, { standard: 1, demo: 2 }, null, "x",
      { key: "c", standard: Number.NaN, demo: 1 },
    ])).toEqual([{ key: "a", standard: 1, demo: 2 }]);
    expect(adaptDifferences("nope")).toEqual([]);
  });

  it("names the sample keys and reads seconds and minutes by suffix", () => {
    expect(differenceLabel("agent.policy.spacing_seconds")).toBe("两次建议的最短间隔");
    expect(differenceLabel("agent.policy.repeated_rejection_cooldown_seconds")).toBe("本段两次及以上拒绝后的冷却");
    expect(differenceLabel("agent.probes.count")).toBe("每段会话的探针数");
    expect(differenceLabel("consolidation_min_minutes")).toBe("生成小结所需的最短学习时长");
    expect(differenceLabel("agent.policy.unknown")).toBeNull();
    expect(differenceLabel("__proto__")).toBeNull();
    expect(differenceValue("agent.policy.spacing_seconds", 600)).toBe("10 分钟");
    expect(differenceValue("agent.policy.cooldown_seconds", 60)).toBe("1 分钟");
    expect(differenceValue("agent.state.auto_away_rest_seconds", 30)).toBe("30 秒");
    expect(differenceValue("agent.state.auto_away_rest_seconds", 90)).toBe("90 秒");
    expect(differenceValue("consolidation_min_minutes", 1)).toBe("1 分钟");
    expect(differenceValue("agent.probes.count", 0)).toBe("0");
    expect(differenceValue("agent.policy.ratio", 1.25)).toBe("1.25");
    expect(differenceValue("agent.policy.ratio_cap", 1.0001)).toBe("1.0001");
  });

  it("is a button that opens a three-column table: 参数, 标准值, 演示值", () => {
    const flag = demoFlag(DEMO_HEALTH)!;
    const closed = renderToStaticMarkup(<DemoMarker flag={flag} />);
    expect(closed).toContain("<button");
    expect(closed).toContain('aria-expanded="false"');
    expect(closed).toContain("演示参数");
    // Not a warning: neither the shadow-mode (warn) nor the error colours.
    expect(closed).not.toMatch(/badge-(warn|bad)/);
    const table = renderToStaticMarkup(<DemoDifferences flag={flag} />);
    expect(table).toMatch(/<th scope="col">参数<\/th><th scope="col" class="demo-value">标准值<\/th><th scope="col" class="demo-value">演示值<\/th>/);
    expect(table.match(/<tr>/g)).toHaveLength(8);
    expect(table).toContain("每段会话的建议上限");
    expect(table).toContain("agent.policy.max_suggestions");
    expect(table).toMatch(/10 分钟<\/td><td class="demo-value demo-now num">2 分钟/);
    expect(renderToStaticMarkup(<DemoDifferences flag={{ differences: [] }} />)).toContain("服务没有列出");
    expect(table).toContain("服务按演示配置运行：提醒间隔、冷却和离座判定缩短，每段建议上限从 3 放宽到 6，探针关闭，便于几分钟内走完一轮。期间的会话和决策带「演示参数」标记，不计入习惯时长和接受率。");
    expect(table).not.toContain("比日常短");
  });

  it("describes changed limits and probes from the provided rows and omits missing clauses", () => {
    const render = (differences: ReturnType<typeof adaptDifferences>) =>
      renderToStaticMarkup(<DemoDifferences flag={{ differences }} />).match(/<p class="demo-popover-lead">(.*?)<\/p>/)?.[1];
    const fewer = render([
      { key: "agent.policy.max_suggestions", standard: 8, demo: 2 },
      { key: "agent.probes.count", standard: 4, demo: 1 },
    ]);
    expect(fewer).toContain("每段建议上限从 8 收紧到 2，每段探针数从 4 调整到 1");
    expect(fewer).not.toMatch(/探针关闭|提醒间隔|冷却|离座/);
    const spacingOnly = render([{ key: "agent.policy.spacing_seconds", standard: 600, demo: 120 }]);
    expect(spacingOnly).toContain("提醒间隔缩短");
    expect(spacingOnly).not.toMatch(/建议上限|探针|冷却|离座/);
  });

  it("is not shown in the page while health has not loaded or reports standard", async () => {
    const { App } = await import("../App");
    expect(renderToStaticMarkup(<App />)).not.toContain("demo-flag");
  });
});

const decision = (extra: Partial<DecisionRecord> = {}): DecisionRecord => ({
  decision_id: "d1", session_id: "s1", ts_ms: 1_764_740_000_000, mode: "live", candidate: "rest", action: "remind",
  variant: null, score: 0.4, rule: null, benefit: 0.5, acceptance_probability: 0.6, config_version: "v1",
  snapshot: {}, reason: "持续学习超过习惯时长", emitted: true, contains_simulated_data: false, ...extra,
});

const record = (extra: Partial<SessionRecord> = {}): SessionRecord => ({
  session_id: "s1", started_ms: 1_764_740_000_000, ended_ms: 1_764_740_600_000, timezone: "America/New_York",
  goal_minutes: 25, note: null, mode: "live", data_origin: "real", contains_simulated_data: false,
  time: { effective_ms: 600_000, break_count: 0, break_ms: 0, state_proportions: {}, state_changes: 0 },
  environment: { co2_mean_ppm: null, co2_peak_ppm: null, co2_change_ppm: null, temperature_range_c: null, humidity_range_pct: null, missing_ms: 0 },
  decisions: [decision({ config_profile: "demo" })], probes: [], summary: null, profile_proposals: [], config_version: "v1",
  profile_version: "p1", quality: { online_proportions: {}, invalid_counts: {}, unmapped_counts: {} }, ...extra,
});

describe("「演示参数」 on sessions and decisions", () => {
  it("reads only demo as demo; old records and SSE events without the field are standard", () => {
    expect(isDemoProfile("demo")).toBe(true);
    expect(isDemoProfile("standard")).toBe(false);
    expect(isDemoProfile(undefined)).toBe(false);
  });

  it("marks a demo session record and its demo decisions", () => {
    const wrap = (node: JSX.Element) => renderToStaticMarkup(<StoreProvider>{node}</StoreProvider>);
    const demo = wrap(<RecordView record={record({ config_profile: "demo" })} />);
    expect(demo.match(/badge-demo/g)).toHaveLength(2);
    const standard = wrap(<RecordView record={record({ config_profile: "standard", decisions: [decision()] })} />);
    expect(standard).not.toContain("badge-demo");
  });

  it("names the profile in the decision detail", () => {
    const html = renderToStaticMarkup(<StoreProvider><DecisionDetail decision={decision({ config_profile: "demo" }) as DecisionRecord & Record<string, unknown>} /></StoreProvider>);
    expect(html).toContain("badge-demo");
    expect(html).toContain("按演示参数作出");
    const old = renderToStaticMarkup(<StoreProvider><DecisionDetail decision={decision() as DecisionRecord & Record<string, unknown>} /></StoreProvider>);
    expect(old).not.toContain("badge-demo");
  });

  it("is a small badge with the same words", () => {
    const html = renderToStaticMarkup(<DemoBadge />);
    expect(html).toContain("badge badge-demo");
    expect(html).toContain(">演示参数<");
  });
});

const base: PerceptionStatus = {
  managed: true, status: "running", reason: null, calibration: "ready", source_id: "camera:0", started_ms: 1, restarts: 0,
  last_exit_code: null, hint: "本机感知正在运行。", enrolled: true, enrollment: null, last_enrollment: null,
};
const needs = (reason: string): PerceptionStatus => ({
  ...base, status: "needs_enrollment", reason, hint: "请对准摄像头后登记。", enrolled: false, enrollment: null,
});

describe("enrolment", () => {
  it("tells the states apart from the status and its enrolled flag alone", () => {
    expect(enrollmentView(base)?.kind).toBe("enrolled");
    // running without enrolled true is not enrolled, calibrated or not; an older service without the field is too.
    expect(enrollmentView({ ...base, enrolled: false })?.kind).toBe("not_enrolled");
    const older: PerceptionStatus = { ...base };
    delete older.enrolled;
    expect(enrollmentView(older)?.kind).toBe("not_enrolled");
    expect(enrollmentView({ ...base, calibration: "missing", reason: "needs_calibration", enrolled: false })?.kind).toBe("not_enrolled");
    expect(enrollmentView({ ...base, calibration: "missing", reason: "needs_calibration" })?.kind).toBe("enrolled");
    expect(enrollmentView(needs("not_enrolled"))?.kind).toBe("not_enrolled");
    expect(enrollmentView(needs("enrollment_model_mismatch"))).toMatchObject({ kind: "model_mismatch", label: "需要重新登记" });
    expect(enrollmentView(needs("enrollment_load_failed"))).toMatchObject({ kind: "load_failed", label: "需要重新登记" });
    for (const status of ["starting", "failed", "stopped", "camera_denied"]) expect(enrollmentView({ ...base, status })).toBeNull();
    expect(enrollmentView({ ...base, managed: false })).toBeNull();
    expect(enrollmentView(null)).toBeNull();
  });

  it("explains a model mismatch and an unreadable file in plain words", () => {
    expect(enrollmentView(needs("enrollment_model_mismatch"))!.explain).toBe("登记时用的人脸识别模型和现在的不一致，需要重新登记。");
    expect(enrollmentView(needs("enrollment_load_failed"))!.explain).toBe("本机保存的登记无法读取或校验，需要重新登记。");
    expect(enrollmentView(needs("enrollment_model_mismatch"))!.explain).not.toContain("enrollment_");
  });

  it("save failed: running keeps the old enrolment and its metadata; needs_enrollment has none", () => {
    const old = { enrolled_ms: 1_764_740_000_000, sample_count: 3 };
    const kept = enrollmentView({ ...base, reason: "enrollment_save_failed", enrollment: old })!;
    expect(kept).toMatchObject({ kind: "enrolled", saveFailed: true, enrolledMs: old.enrolled_ms, sampleCount: 3 });
    expect(kept.explain).toContain("仍在用原来的登记");
    expect(enrollmentView(needs("enrollment_save_failed"))).toMatchObject({ kind: "not_enrolled", saveFailed: true, enrolledMs: null });
    expect(enrollmentView(needs("enrollment_save_failed"))!.explain).toContain("再登记一次");
  });

  it("reads the metadata only while enrolled is true", () => {
    const saved = { enrolled_ms: 1_764_740_000_000, sample_count: 3 };
    expect(enrollmentView({ ...base, calibration: "missing", reason: "needs_calibration", enrollment: saved }))
      .toMatchObject({ kind: "enrolled", enrolledMs: saved.enrolled_ms, sampleCount: 3 });
    // Metadata without the flag does not make it enrolled.
    expect(enrollmentView({ ...base, enrolled: false, enrollment: saved })).toMatchObject({ kind: "not_enrolled", enrolledMs: null, sampleCount: null });
  });

  it("reads the saved time and sample count when the service sends them, and nothing otherwise", () => {
    expect(enrollmentView({ ...base, enrollment: { enrolled_ms: 1_764_740_000_000, sample_count: 1 } }))
      .toMatchObject({ enrolledMs: 1_764_740_000_000, sampleCount: 1 });
    expect(enrollmentView(base)).toMatchObject({ kind: "enrolled", enrolledMs: null, sampleCount: null });
    expect(enrollmentView({ ...base, enrollment: { enrolled_ms: "x", sample_count: -1 } })).toMatchObject({ enrolledMs: null, sampleCount: null });
    expect(enrollmentView({ ...base, enrollment: { enrolled_ms: 9e15, sample_count: 1 } })).toMatchObject({ enrolledMs: null, sampleCount: 1 });
    // Not shown for a state that is not enrolled.
    expect(enrollmentView({ ...needs("not_enrolled"), enrollment: { enrolled_ms: 1, sample_count: 1 } })!.enrolledMs).toBeNull();
  });

  const render = (status: PerceptionStatus, confirm = false) =>
    renderToStaticMarkup(<StoreProvider><EnrollmentBlock view={enrollmentView(status)!} status={status} initialConfirm={confirm} /></StoreProvider>);

  it("enrolled: time, samples, 「重新登记」 and 「清除登记」", () => {
    const at = new Date(2026, 11, 3, 9, 41).getTime();
    const html = render({ ...base, enrollment: { enrolled_ms: at, sample_count: 1 } });
    expect(html).toContain("已登记");
    expect(html).toContain(`登记于 <time class="num"`);
    expect(html).toContain(enrolledAt(at));
    expect(enrolledAt(at)).toBe("2026-12-03 09:41");
    expect(html).toContain("1 个样本");
    expect(html).toContain(">重新登记<");
    expect(html).toContain(">清除登记<");
    expect(html).not.toContain("登记本人");
    // Without the fields: 「已登记」 alone, no placeholder words.
    const bare = render(base);
    expect(bare).not.toContain("登记于");
    expect(bare).not.toContain("个样本");
    expect(bare).not.toContain("暂未提供");
  });

  it("asks before clearing and says what clearing does", () => {
    const html = render(base, true);
    expect(html).toContain("清除本人登记？");
    expect(html).toContain(CLEAR_CONSEQUENCE);
    expect(CLEAR_CONSEQUENCE).toContain("删除本机保存的登记");
    expect(CLEAR_CONSEQUENCE).toContain("需要登记本人");
    expect(html).toContain(">保留登记<");
    expect(html).not.toContain("清除本人登记？</strong>" + "未");
    expect(render(base)).not.toContain("清除本人登记？");
  });

  it("mismatch and load failure: the reason in words and 「重新登记」; not enrolled: 「登记本人」", () => {
    const mismatch = render(needs("enrollment_model_mismatch"));
    expect(mismatch).toContain("需要重新登记");
    expect(mismatch).toContain("登记时用的人脸识别模型和现在的不一致");
    expect(mismatch).toContain(">重新登记<");
    expect(mismatch).not.toContain("清除登记");
    expect(render(needs("enrollment_load_failed"))).toContain("本机保存的登记无法读取或校验");
    const none = render(needs("not_enrolled"));
    expect(none).toContain("未登记");
    expect(none).toContain(">登记本人<");
    expect(none).not.toContain("清除登记");
  });

  it("clears with DELETE /dashboard/perception/enroll and reads its answer", async () => {
    const fetch = vi.fn(async () => new Response(JSON.stringify({ reachable: true, ok: true, error: null }), { status: 200 }));
    vi.stubGlobal("fetch", fetch);
    expect(await api.clearEnrollment()).toEqual({ reachable: true, ok: true, error: null });
    expect(fetch).toHaveBeenCalledWith("/dashboard/perception/enroll", expect.objectContaining({ method: "DELETE" }));
    expect(clearMessage({ reachable: true, ok: true, error: null }, null)).toEqual({ ok: true, text: "已清除登记" });
    expect(clearMessage({ reachable: true, ok: false, error: "enrollment_clear_failed" }, null).text).toBe("清除失败：登记文件删不掉，原登记仍在（enrollment_clear_failed）");
    expect(clearMessage({ reachable: false, ok: false, error: "clear_timeout" }, null).text).toContain("可能已经清除");
    expect(clearMessage(null, "503").text).toBe("清除请求失败：503");
  });
});
