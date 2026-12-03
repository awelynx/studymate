import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { CalibrationMark, CalibrationNotice } from "./Perception";
import { REASON_LABELS, calibrationOf, isCoarse, perceptionView, type PerceptionStatus } from "../lib/perception";
import { DecisionDetail } from "./DecisionDetail";

const running: PerceptionStatus = {
  managed: true, status: "running", reason: null, calibration: "ready", source_id: "camera:0", started_ms: 1, restarts: 0,
  last_exit_code: null, hint: "本机感知正在运行。",
};
const missing: PerceptionStatus = {
  ...running, reason: "needs_calibration", calibration: "missing",
  hint: "预览和登记可用。请运行 uv run --locked --extra perception python -m perception.target_calibration --camera 0",
};
const mismatch: PerceptionStatus = { ...running, calibration: "source_mismatch", hint: "当前视频源与校准来源不同。可切回原视频源，或用当前视频源重新校准。" };

describe("calibration", () => {
  it("reads the status field for all three values", () => {
    expect(calibrationOf(running, null)).toBe("ready");
    expect(calibrationOf(missing, null)).toBe("missing");
    expect(calibrationOf(mismatch, { calibration_source_mismatch: false })).toBe("source_mismatch");
  });

  it("falls back to the snapshot flag only without the field", () => {
    const old: PerceptionStatus = { ...running };
    delete old.calibration;
    expect(calibrationOf(old, { calibration_source_mismatch: true })).toBe("source_mismatch");
    expect(calibrationOf(null, { calibration_source_mismatch: true })).toBe("source_mismatch");
    expect(calibrationOf(old, { calibration_source_mismatch: false })).toBeNull();
    // A managed process that has not reported yet (null) wins over an old snapshot.
    expect(calibrationOf({ ...running, status: "starting", calibration: null }, { calibration_source_mismatch: true })).toBeNull();
  });

  it("missing: still 「运行中」, preview usable, enrolment offered until the status says enrolled", () => {
    expect(perceptionView(missing)).toMatchObject({ label: "运行中", tone: "ok", blocksVideo: false, needsAction: false, canEnroll: true });
    expect(perceptionView({ ...missing, enrolled: true }).canEnroll).toBe(false);
    expect(perceptionView(running).canEnroll).toBe(false);
    expect(perceptionView(mismatch).canEnroll).toBe(false);
  });

  it("an old needs_calibration status still renders without error", () => {
    expect(perceptionView({ ...running, status: "needs_calibration", calibration: undefined })).toMatchObject({ label: "需要校准", canEnroll: false });
  });

  it("one paragraph per notice: the service's hint alone (command in its own block), or the panel's sentence", () => {
    const html = renderToStaticMarkup(<CalibrationNotice calibration="missing" status={missing} sourceId="camera:0" />);
    expect(html).not.toContain("hint-lead");
    expect(html).toContain('<code class="hint-command">uv run --locked --extra perception python -m perception.target_calibration --camera 0</code>');
    expect(html).not.toContain("活动判断会是「未知」");
    const other = renderToStaticMarkup(<CalibrationNotice calibration="source_mismatch" status={mismatch} sourceId="clip" />);
    expect(other.match(/不一致|不同/g)).toHaveLength(1); // the hint's own sentence only, no title word before it
    expect(other).not.toContain("hint-lead");
    expect(other.match(/banner-warn/g)).toHaveLength(1);
    // Without a hint the panel's own sentence.
    expect(renderToStaticMarkup(<CalibrationNotice calibration="missing" status={{ ...missing, hint: "" }} sourceId={null} />)).toContain("活动判断会是「未知」");
    expect(renderToStaticMarkup(<CalibrationNotice calibration="source_mismatch" status={null} sourceId="clip" />)).toContain("（clip）");
    expect(renderToStaticMarkup(<CalibrationNotice calibration="ready" status={running} sourceId={null} />)).toBe("");
    expect(renderToStaticMarkup(<CalibrationNotice calibration={null} status={null} sourceId={null} />)).toBe("");
  });

  it("the hint is not repeated while the status row shows it (status not running)", () => {
    const html = renderToStaticMarkup(<CalibrationNotice calibration="source_mismatch" status={{ ...mismatch, status: "needs_enrollment" }} sourceId="clip" />);
    expect(html).not.toContain("perception-hint");
  });

  it("small marks for the narrow summary and the devices page", () => {
    expect(renderToStaticMarkup(<CalibrationMark calibration="missing" />)).toContain("未校准");
    expect(renderToStaticMarkup(<CalibrationMark calibration="source_mismatch" />)).toContain("校准源不一致");
    expect(renderToStaticMarkup(<CalibrationMark calibration="ready" />)).toBe("");
  });

  it("names the needs_calibration reason", () => {
    expect(REASON_LABELS.needs_calibration).toBe("未校准");
  });
});

describe("coarse recognition (calibration fallback)", () => {
  const fallback: PerceptionStatus = { ...running, calibration: "fallback", hint: "未做个人校准，当前只按是否在座和键鼠活动判断，分不出看纸和暂停。" };

  it("is read as its own value and keeps perception 「运行中」", () => {
    expect(calibrationOf(fallback, null)).toBe("fallback");
    expect(perceptionView(fallback)).toMatchObject({ label: "运行中", tone: "ok", blocksVideo: false, needsAction: false });
    expect(perceptionView({ ...fallback, status: "needs_enrollment" }).canEnroll).toBe(true);
  });

  it("an informational notice (not a warning): the hint once after a short title, or the panel's sentence", () => {
    const html = renderToStaticMarkup(<CalibrationNotice calibration="fallback" status={fallback} sourceId="camera:0" />);
    expect(html).toContain("banner-info");
    expect(html).not.toContain("banner-warn");
    expect(html.match(/当前只按是否在座和键鼠活动判断/g)).toHaveLength(1);
    // The hint already starts with the title word, so it is not repeated.
    expect(html).not.toContain("hint-lead");
    expect(html.match(/未做个人校准/g)).toHaveLength(1);
    const own = renderToStaticMarkup(<CalibrationNotice calibration="fallback" status={{ ...fallback, hint: "" }} sourceId={null} />);
    expect(own).toContain("未做个人校准，当前只按是否在座和键鼠活动判断。");
  });

  it("only one notice whatever the value", () => {
    for (const value of ["ready", "fallback", "missing", "source_mismatch"] as const) {
      const html = renderToStaticMarkup(<CalibrationNotice calibration={value} status={{ ...running, calibration: value }} sourceId={null} />);
      expect((html.match(/calibration-notice/g) ?? []).length).toBe(value === "ready" ? 0 : 1);
    }
  });

  it("a neutral 「粗粒度」 mark explaining what coarse recognition cannot tell", () => {
    const html = renderToStaticMarkup(<CalibrationMark calibration="fallback" />);
    expect(html).toContain("粗粒度");
    expect(html).toContain("badge-coarse");
    expect(html).toContain("不会给出纸面学习");
  });

  it("the snapshot decides whether it is coarse; the reason has a Chinese name", () => {
    expect(isCoarse(null, { calibration: "fallback", reason: "uncalibrated_fallback" })).toBe(true);
    expect(isCoarse(fallback, { calibration: "ready" })).toBe(false);
    expect(isCoarse(fallback, null)).toBe(true);
    expect(REASON_LABELS.uncalibrated_fallback).toBe("未校准，粗粒度判定");
  });

  it("the decision detail says the decision used coarse perception", () => {
    const html = renderToStaticMarkup(<DecisionDetail decision={{ decision_id: "d", action: "suggest_break", snapshot: { calibration: "fallback", state: "pause" } }} />);
    expect(html).toContain("粗粒度判定");
    expect(html).toContain("calibration: fallback");
    expect(html).toContain("条件快照");
    const plain = renderToStaticMarkup(<DecisionDetail decision={{ decision_id: "d", action: "silent", snapshot: { calibration: "ready" } }} />);
    expect(plain).not.toContain("粗粒度");
  });
});
