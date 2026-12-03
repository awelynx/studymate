import { describe, expect, it } from "vitest";
import type { StreamEvent } from "../api/types";
import { awaitingEnrollment, enrollMessage, hintParts, latestPerceptionEvent, perceptionView, type PerceptionStatus } from "./perception";

const base: PerceptionStatus = {
  managed: true, status: "running", reason: null, source_id: "camera:0", started_ms: 1, restarts: 0, last_exit_code: null, hint: "本机感知正在运行。",
};
const view = (status: string, extra: Partial<PerceptionStatus> = {}) => perceptionView({ ...base, status, ...extra });

describe("perceptionView", () => {
  it("maps every status to its Chinese name and the actions it allows", () => {
    const rows = ["disabled", "starting", "running", "needs_enrollment", "needs_calibration", "camera_denied", "failed", "stopped"]
      .map((s) => { const v = view(s); return [s, v.label, v.canEnroll, v.canRestart]; });
    expect(rows).toEqual([
      ["disabled", "未托管", false, false],
      ["starting", "启动中", false, false],
      ["running", "运行中", false, false],
      ["needs_enrollment", "需要登记本人", true, false],
      ["needs_calibration", "需要校准", false, false],
      ["camera_denied", "摄像头权限被拒绝", false, false],
      ["failed", "启动失败", false, true],
      ["stopped", "已停止", false, true],
    ]);
  });

  it("treats managed=false as unmanaged whatever the status says", () => {
    expect(view("stopped", { managed: false })).toMatchObject({ unmanaged: true, label: "未托管", canRestart: false });
  });

  it("lets the preview work while waiting for enrolment but not when perception is down", () => {
    expect(view("needs_enrollment").blocksVideo).toBe(false);
    expect(view("failed").blocksVideo).toBe(true);
    expect(view("running").blocksVideo).toBe(false);
    expect(view("disabled").blocksVideo).toBe(false);
  });
});

describe("latestPerceptionEvent", () => {
  const ev = (seq: number, kind: string, data: object): StreamEvent => ({ seq, ts_ms: seq, kind, turn_id: null, data: data as Record<string, unknown> });
  it("takes the newest perception_status event of a batch and ignores other kinds", () => {
    const batch = [ev(1, "perception_status", { ...base, status: "starting" }), ev(2, "state", {}), ev(3, "perception_status", { ...base, status: "running" })];
    expect(latestPerceptionEvent(batch)?.status).toBe("running");
    expect(latestPerceptionEvent([ev(4, "state", {})])).toBeNull();
  });
});

describe("hintParts", () => {
  it("puts the enrolment command in its own block, unchanged", () => {
    expect(hintParts("请面对摄像头并运行 curl -X POST http://127.0.0.1:8765/control/enroll")).toEqual([
      { kind: "text", value: "请面对摄像头并运行 " },
      { kind: "command", value: "curl -X POST http://127.0.0.1:8765/control/enroll" },
    ]);
  });

  it("finds the calibration command and leaves plain hints as text", () => {
    expect(hintParts("请运行 uv run --locked --extra perception python -m perception.target_calibration --camera 0")[1])
      .toEqual({ kind: "command", value: "uv run --locked --extra perception python -m perception.target_calibration --camera 0" });
    expect(hintParts("请在系统设置中授予启动服务的终端摄像头权限，再重启感知。")).toEqual([
      { kind: "text", value: "请在系统设置中授予启动服务的终端摄像头权限，再重启感知。" },
    ]);
  });
});

describe("enrollMessage", () => {
  it("reports queued, refused and failed enrolment", () => {
    expect(enrollMessage({ reachable: true, ok: true, error: null }, null)).toEqual({ ok: true, text: "已登记，等待识别结果" });
    expect(enrollMessage({ reachable: true, ok: false, error: "source_busy" }, null).text).toBe("登记失败：视频源正忙，稍后再试（source_busy）");
    expect(enrollMessage(null, "503")).toEqual({ ok: false, text: "登记请求失败：503" });
  });
});

describe("awaitingEnrollment", () => {
  const sent = { ok: true, action: "enroll", status: "needs_enrollment" };
  it("waits while the state is still needs_enrollment and ends when the state moves on", () => {
    expect(awaitingEnrollment(sent, "needs_enrollment")).toBe(true);
    expect(awaitingEnrollment(sent, "running")).toBe(false);
    expect(awaitingEnrollment(sent, "failed")).toBe(false);
  });
  it("does not wait after a failed request or for other actions", () => {
    expect(awaitingEnrollment({ ...sent, ok: false }, "needs_enrollment")).toBe(false);
    expect(awaitingEnrollment({ ...sent, action: "restart" }, "needs_enrollment")).toBe(false);
    expect(awaitingEnrollment(null, "needs_enrollment")).toBe(false);
  });
});
