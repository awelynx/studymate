import { own } from "../lib/lookup";
import { KIND_LABELS, errorText, isReplay, optionText, selectorState, switchingUnconfigured, type SourceKind } from "../lib/videoSources";
import { VIDEO_STATE_TEXT, type VideoState } from "../lib/video";
import { describe, useNow, useStore } from "../store";
import { Badge, Empty, ErrorLine, Id, Loading, Panel, ReplayBadge, SimBadge, Time } from "../components/ui";
import { STATE_LABELS, label } from "../lib/labels";
import { ago, duration, fullTime } from "../lib/time";
import { useVideo } from "./videoContext";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { api } from "../api/client";
import {
  COARSE_TITLE, REASON_LABELS, awaitingEnrollment, calibrationOf, isCoarse, enrollMessage, hintParts, perceptionView, type Calibration, type Enrollment,
  type PerceptionStatus, type Tone,
} from "../lib/perception";

const RETRY_MS = 5_000;

/** One line under the video with the preview state in words, so it does not rely on seeing the picture. */
function VideoStatusLine() {
  const { url, state, status, statusError, perceptionDown } = useVideo();
  const { config, perception } = useStore();
  // Not configured: the placeholder above already says so; no second line with the same meaning.
  if (config.loading || statusMerged(perception.value, state) || state === "unconfigured") return null;
  // Perception down: the 「感知」 row carries the reason and the action; here only the neutral fact.
  if (state === "blocked" || perceptionDown) {
    return <div className="video-status-line small" role="status"><span className="muted">视频</span> <span className="muted">预览不可用</span></div>;
  }
  const tone = state === "live" ? "text-ok" : state === "connecting" ? "muted" : "text-bad";
  let detail: string | null = null;
  if (state === "stalled" && status?.age_ms != null) detail = `最近一帧 ${duration(status.age_ms)}前`;
  if (state === "unknown") detail = `预览状态查询失败：${statusError}`;
  if (state === "unreachable" && url) detail = url;
  return (
    <div className="video-status-line small" role="status" title={detail ?? undefined}>
      <span className="muted">视频</span> <span className={tone}>{VIDEO_STATE_TEXT[state]}</span>
      {detail && <span className="muted">，{detail}</span>}
    </div>
  );
}

export function VideoPreview({ replay = false }: { replay?: boolean }) {
  const { config } = useStore();
  const { url, state, status, failure, image, sources } = useVideo();
  const now = useNow(1000);
  const placeholder = !config.loading && (config.error || state === "unconfigured" || state === "unreachable" || state === "blocked");
  const age = status?.age_ms ?? (status?.last_frame_ms != null ? now - status.last_frame_ms : null);
  return (
    <div className="video-wrap">
      <div className={`video${placeholder ? " placeholder" : ""}`}>
        {config.loading && <Loading>读取视频配置…</Loading>}
        {image(false)}
        {replay && !placeholder && <span className="video-mark"><ReplayBadge title="当前画面来自文件回放" /></span>}
        {sources.switching && (
          <div className="video-switching" role="status">正在切换视频源到「{sources.switching}」…画面暂时停在上一帧</div>
        )}
        {state === "stalled" && !sources.switching && (
          <div className="video-overlay" role="status">
            <strong>画面已停住</strong>
            <span>最近一帧 {age !== null ? duration(age) : "—"}前，正在重新连接</span>
          </div>
        )}
        {placeholder && (
          <div className="video-placeholder">
            {config.error ? (
              <><strong>未接入视频预览</strong><span>读取 /dashboard/config 失败：{config.error}</span></>
            ) : state === "unconfigured" ? (
              <strong title="服务配置中没有设置 video_preview_url">未接入视频预览</strong>
            ) : state === "blocked" ? (
              // The reason and the action are in the 「感知」 row; the address only matters for the preview's own faults.
              <strong>预览不可用</strong>
            ) : (
              <>
                <strong>视频预览不可达</strong>
                <span>{status && !status.reachable ? "预览服务没有响应，恢复后自动接入。地址：" : "img 加载失败，预览服务可能没有运行。地址："}</span>
                <code className="video-url">{url}</code>
                {status && !status.reachable ? (
                  <span className="muted" role="status">每 2 秒检查一次预览状态</span>
                ) : failure && (
                  <span className="muted num" role="status">
                    正在重试，每 5 秒一次；已失败 {failure.attempts} 次，下次约 {Math.max(0, Math.ceil((failure.at + RETRY_MS - now) / 1000))} 秒后
                  </span>
                )}
              </>
            )}
          </div>
        )}
      </div>
      <VideoStatusLine />
      {sources.message && (
        <div className="error-line video-switch-error" role="alert">
          <span>切换视频源失败：{sources.message}</span>
          <button type="button" className="icon-button" aria-label="关闭切换失败提示" onClick={sources.dismiss}>×</button>
        </div>
      )}
    </div>
  );
}

/** Hint text with any command in its own monospaced, selectable block (no clipboard writing). */
export function Hint({ text, lead }: { text: string; lead?: string }) {
  return (
    <div className="perception-hint small">
      {lead && <><strong className="hint-lead">{lead}</strong>：</>}
      {hintParts(text).map((part, index) => part.kind === "command"
        ? <code key={index} className="hint-command">{part.value}</code>
        : <span key={index}>{part.value}</span>)}
    </div>
  );
}

export const TONE_DOT: Record<Tone, string> = { ok: "dot-ok", warn: "dot-warn", bad: "dot-bad", muted: "dot-unknown" };

/** Perception running (or not managed) and the video live: one combined line instead of two. */
function statusMerged(status: PerceptionStatus | null, video: VideoState): boolean {
  if (video !== "live") return false;
  if (!status) return false;
  const view = perceptionView(status);
  return view.unmanaged || status.status === "running";
}

/**
 * Managed perception, between the source row and the video: state with its dot, run time and restarts, exit code
 * and reason on failure, the service's hint, and the actions the state allows (enrol, restart). Unmanaged is one
 * grey line.
 */
function PerceptionRow() {
  const { perception, refreshPerception, notify, snapshot, resolve } = useStore();
  const snapPerception = (snapshot.value?.state?.perception ?? null) as Record<string, unknown> | null;
  const enrolled = typeof snapPerception?.enrolled === "boolean" ? snapPerception.enrolled : null;
  const now = useNow(1000);
  const [busy, setBusy] = useState<"enroll" | "restart" | null>(null);
  // An action's result belongs to the state it was produced in; once the state moves on it is no longer shown.
  const [result, setResult] = useState<{ ok: boolean; text: string; status: string; action: string } | null>(null);
  const video = useVideo();
  const status = perception.value;
  // Any change of state ends the previous action's message (it cannot reappear on a later return to that state).
  const currentStatus = status?.status ?? null;
  useEffect(() => {
    setResult((current) => (current && current.status !== currentStatus ? null : current));
  }, [currentStatus]);
  if (!status) {
    if (perception.error) return <ErrorLine>读取感知状态失败：{perception.error}</ErrorLine>;
    return null;
  }
  const view = perceptionView(status, enrolled);
  const merged = statusMerged(status, video.state);
  const videoPart = merged && (
    <span className="video-part"><span className="muted">· 视频</span> <span className="text-ok">{VIDEO_STATE_TEXT[video.state]}</span></span>
  );
  if (view.unmanaged) {
    return (
      <div className="perception-row unmanaged small">
        <div><span className="muted">感知未由服务托管</span> {videoPart}</div>
        {perception.error && <div className="text-bad">读取感知状态失败：{perception.error}（显示的是上次结果）</div>}
      </div>
    );
  }
  const enroll = async () => {
    if (busy) return;
    setBusy("enroll");
    setResult(null);
    let value: Enrollment | null = null;
    let requestError: string | null = null;
    try {
      value = await api.enrollPerception();
      resolve("perception-enroll");
    } catch (err) {
      requestError = describe(err);
      notify("perception-enroll", err);
    }
    setResult({ ...enrollMessage(value, requestError), status: status.status, action: "enroll" });
    setBusy(null);
    // The response is the operation's result, not the state; read the state (newer events still win).
    void refreshPerception();
  };
  const restart = async () => {
    if (busy) return;
    setBusy("restart");
    setResult(null);
    try {
      // The returned status may already be older than what the stream delivered; it is not applied as state.
      await api.restartPerception();
      setResult({ ok: true, text: "已请求重启", status: status.status, action: "restart" });
      resolve("perception-restart");
    } catch (err) {
      setResult({ ok: false, text: `重启失败：${describe(err)}`, status: status.status, action: "restart" });
      notify("perception-restart", err);
    }
    setBusy(null);
    void refreshPerception();
  };
  return (
    <div className="perception-row" role="group" aria-label="感知状态">
      <div className="perception-line">
        <span className="muted">感知</span>
        <span className={`dot ${TONE_DOT[view.tone]}`} aria-hidden />
        <strong className={`perception-state tone-${view.tone}`}>{view.label}</strong>
        {status.status === "running" && status.started_ms !== null && (
          <span className="muted num">已运行 {duration(Math.max(0, now - status.started_ms))}</span>
        )}
        {status.restarts > 0 && <span className="muted num">重启 {status.restarts} 次</span>}
        {(status.status === "failed" || status.status === "stopped") && status.last_exit_code !== null && (
          <span className="muted num">退出码 {status.last_exit_code}</span>
        )}
        {status.reason && status.status !== "running" && <code className="mono-soft">{status.reason}</code>}
        {videoPart}
      </div>
      {perception.error && <div className="small text-bad">读取感知状态失败：{perception.error}（显示的是上次结果）</div>}
      {view.canEnroll && (
        <div className="perception-action">
          <button type="button" className="button primary compact" disabled={busy !== null || awaitingEnrollment(result, status.status)}
            onClick={() => void enroll()}>
            {busy === "enroll" ? "登记中…" : "登记本人"}{busy === "enroll" && <span className="spinner small" aria-hidden />}
          </button>
          <span className="small muted">用当前摄像头画面登记，只保存在感知进程里；感知进程重启后需要重新登记</span>
        </div>
      )}
      {/* Enrolment: the button is the way; the service's command is the same action, folded away. */}
      {status.hint && status.status !== "running" && (view.canEnroll ? (
        <details className="hint-more small">
          <summary>命令行方式</summary>
          <Hint text={status.hint} />
        </details>
      ) : <Hint text={status.hint} />)}
      {view.canRestart && (
        <div className="perception-action">
          <button type="button" className="button compact" disabled={busy !== null} onClick={() => void restart()}>
            {busy === "restart" ? "重启中…" : "重新启动"}{busy === "restart" && <span className="spinner small" aria-hidden />}
          </button>
        </div>
      )}
      {result && result.status === status.status && (
        <div className={`small ${result.ok ? "text-ok" : "text-bad"}`} role="status">{result.text}</div>
      )}
    </div>
  );
}

let measureCanvas: HTMLCanvasElement | null = null;
function textWidth(text: string, font: string): number {
  measureCanvas ??= document.createElement("canvas");
  const context = measureCanvas.getContext("2d");
  if (!context) return 0;
  context.font = font;
  return context.measureText(text).width;
}

/**
 * Source selector on its own row above the video (full column width), with the current source's full name,
 * kind and address underneath as the service returns them.
 */
function SourceRow() {
  const { sources, perceptionDown } = useVideo();
  const { perception } = useStore();
  const { list, loadError, switching, switchTo } = sources;
  const selector = selectorState(list, loadError);
  const disabled = selector.disabled || perceptionDown !== null;
  // Perception down: the 「感知」 row explains it; the selector just shows the current source, disabled.
  const downName = perceptionDown ? perception.value?.source_id ?? "视频源不可用" : null;
  const reason = perceptionDown && !list?.switching ? downName : selector.reason;
  const current = list?.sources.find((source) => source.id === list.current_id) ?? null;
  const value = switching ? "__switching" : current ? current.id : "__none";
  // The line under the selector only when it adds something: an address, or a name cut off in the closed select.
  const selectRef = useRef<HTMLSelectElement>(null);
  const [truncated, setTruncated] = useState(false);
  const closedText = current ? optionText(current) : "";
  useLayoutEffect(() => {
    const select = selectRef.current;
    if (!select) return;
    // Measured on a canvas with the select's font, so no hidden element widens the column's scroll area.
    const check = () => setTruncated(textWidth(closedText, getComputedStyle(select).font) > select.clientWidth - 28);
    check();
    const observer = new ResizeObserver(check);
    observer.observe(select);
    return () => observer.disconnect();
  }, [closedText]);
  const hasAddress = current !== null && current.kind !== "camera";
  const showDetail = current !== null && !perceptionDown && (truncated || hasAddress);
  if (switchingUnconfigured(list) && !perceptionDown) {
    return (
      <div className="source-row">
        <span className="small muted" title={`${errorText(list!.error)}：服务配置里没有 perception_control_port`}>未配置视频源切换</span>
      </div>
    );
  }
  return (
    <div className="source-row">
      <label className="sr-only" htmlFor="video-source">视频源</label>
      <select id="video-source" ref={selectRef} className="source-select" value={value} disabled={disabled || switching !== null}
        title={switching ? `切换中…（${switching}）` : reason ?? (current ? optionText(current) : "选择视频源")}
        onChange={(event) => void switchTo(event.target.value)}>
        {switching && <option value="__switching">切换中…（{switching}）</option>}
        {!current && !switching && <option value="__none">{reason ?? "未选择视频源"}</option>}
        {list?.sources.map((source) => <option key={source.id} value={source.id}>{optionText(source)}</option>)}
      </select>
      {showDetail && current && (
        <div className="source-detail small">
          <span className="source-detail-name">{current.label}</span>
          <span className="muted"> · {own(KIND_LABELS, current.kind)}</span>
          {hasAddress && <> <span className="muted">·</span> <code className="mono-soft source-detail-value">{String(current.value)}</code></>}
        </div>
      )}
      {!current && !perceptionDown && reason && <div className="source-detail small muted">{reason}</div>}
    </div>
  );
}

/** Perception state in the narrow strip; states that need the user are highlighted and point to the full column. */
function StripPerception() {
  const { perception, snapshot } = useStore();
  const status = perception.value;
  if (!status) return perception.error ? <><dt>感知</dt><dd className="text-bad" title={perception.error}>状态未知</dd></> : null;
  const view = perceptionView(status);
  const calibration = calibrationOf(status, (snapshot.value?.state?.perception ?? null) as Record<string, unknown> | null);
  return (
    <>
      <dt>感知</dt>
      <dd className={view.needsAction ? "strip-attention" : view.unmanaged ? "muted" : undefined}
        title={perception.error ? `读取感知状态失败：${perception.error}，显示的是上次结果`
          : view.needsAction ? "收起对话，在「视频和感知」一栏里处理" : status.hint}>
        <span className={`dot ${TONE_DOT[view.tone]}`} aria-hidden /> {view.unmanaged ? "未托管" : view.label}
        {perception.error && <span className="text-bad">（未更新）</span>}
        <CalibrationMark calibration={calibration} />
        {view.needsAction && <div className="small">收起对话后处理</div>}
      </dd>
    </>
  );
}

/** Narrow summary used when the main area cannot fit three full columns (chat drawer open). */
export function PerceptionStrip() {
  const { snapshot, config } = useStore();
  const now = useNow(1000);
  const snap = snapshot.value;
  const state = snap?.state ?? {};
  const personalSlot = snap?.slots.personal;
  const simulated = personalSlot?.source === "simulated" || personalSlot?.data_origin === "simulated";
  const stable = typeof state.state === "string" ? state.state : null;
  const personTs = typeof state.person_ts_ms === "number" ? state.person_ts_ms : null;
  const since = typeof state.state_since_ms === "number" ? state.state_since_ms : null;
  const reported = typeof state.person_state_duration_seconds === "number" ? state.person_state_duration_seconds : null;
  const video = useVideo();
  const raw = (state.perception ?? null) as Record<string, unknown> | null;
  const stripTitle = video.state === "unknown" ? `预览状态查询失败：${video.statusError}` : video.url ?? "服务配置中没有设置 video_preview_url";
  return (
    <section className="panel perception-strip" id="perception" aria-label="视频和感知（摘要）"
      title="主内容区不够放三栏，「视频和感知」收成摘要；收起对话后恢复完整一栏">
      <header className="panel-head"><h2>感知</h2></header>
      <dl className="strip-list">
        {simulated && <dd><SimBadge title="个人插槽数据来自模拟器" /></dd>}
        <dt>稳定状态</dt>
        <dd>{stable ? <Badge tone={`state-${stable}`}>{stable}</Badge> : <span className="muted">—</span>}</dd>
        <dt>已持续</dt>
        <dd className="num">{reported !== null ? duration(reported * 1000) : since !== null ? duration(now - since) : <span className="muted">—</span>}</dd>
        <dt>信号时间差</dt>
        <dd className={`num ${personTs !== null && now - personTs > 20_000 ? "text-bad" : ""}`}>
          {personTs !== null ? <span title={fullTime(personTs)}>{ago(personTs, now)}</span> : <span className="muted">—</span>}
        </dd>
        {typeof raw?.source_kind === "string" && (
          <>
            <dt>视频源</dt>
            <dd>
              {own(KIND_LABELS, raw.source_kind as SourceKind) ?? raw.source_kind}
              {isReplay(raw) && <> <ReplayBadge title="当前画面来自文件回放" /></>}
            </dd>
          </>
        )}
        <StripPerception />
        <dt>视频</dt>
        <dd className={video.state === "unreachable" || video.state === "stalled" || video.state === "unknown" ? "text-bad" : video.state === "unconfigured" || video.state === "blocked" ? "muted" : undefined}
          title={stripTitle}>
          {config.loading ? "…" : VIDEO_STATE_TEXT[video.state]}
          {video.state === "stalled" && video.status?.age_ms != null && <span className="num">（{duration(video.status.age_ms)}）</span>}
          {/* Keeps the stream state current while the preview is folded away; the frames are not shown. */}
          {video.image(true)}
        </dd>
      </dl>
    </section>
  );
}

// Fields of the perception snapshot, read from state.perception (docs/dashboard-service-contract.md).
const RAW_FIELDS: { key: string; title: string }[] = [
  { key: "raw_activity", title: "原始活动" },
  { key: "activity", title: "稳定活动" },
  { key: "state_duration_seconds", title: "已持续" },
  { key: "target_status", title: "是否本人" },
  { key: "reason", title: "判断原因" },
  { key: "facial_expression", title: "表情" },
  { key: "online", title: "在线" },
  { key: "timestamp", title: "快照时间" },
];

function rawValue(key: string, value: unknown) {
  if (value === undefined) return <span className="muted">—</span>;
  if (key === "reason" && typeof value === "string" && own(REASON_LABELS, value)) {
    return <>{own(REASON_LABELS, value)} <code className="mono code-soft">{value}</code></>;
  }
  if (key === "state_duration_seconds" && typeof value === "number") return duration(value * 1000);
  if (key === "timestamp" && typeof value === "string" && Number.isFinite(Date.parse(value))) {
    return <Time ms={Date.parse(value)} />;
  }
  if (typeof value === "boolean") return value ? "是" : "否";
  if (value === null) return <span className="muted">null</span>;
  return <span className="mono-soft">{String(value)}</span>;
}

/** Small mark next to 「运行中」 (narrow summary, devices page): running, but without a matching calibration. */
export function CalibrationMark({ calibration }: { calibration: Calibration | null }) {
  if (calibration === "missing") return <> <Badge tone="warn" title="没有校准文件：感知照常运行，活动判断为未知">未校准</Badge></>;
  if (calibration === "source_mismatch") return <> <Badge tone="warn" title="校准用的视频源和当前源不一致">校准源不一致</Badge></>;
  if (calibration === "fallback") return <> <CoarseMark /></>;
  return null;
}

/** Small neutral 「粗粒度」 mark: coarse recognition (no personal calibration). */
export function CoarseMark() {
  return <Badge tone="coarse" title={COARSE_TITLE}>粗粒度</Badge>;
}

/** Short title per calibration value, and the panel's own sentence for when the service gives no hint. */
const CALIBRATION_NOTICE: Record<"fallback" | "missing" | "source_mismatch", { title: string; text: (source: string) => string; tone: "info" | "warn" }> = {
  fallback: { title: "未做个人校准", tone: "info", text: () => "未做个人校准，当前只按是否在座和键鼠活动判断。" },
  missing: { title: "未校准", tone: "warn", text: () => "未校准：感知照常运行，画面和登记都可用，但活动判断会是「未知」，这段时间的感知不会进入决策。" },
  source_mismatch: { title: "校准来源不一致", tone: "warn", text: (source) => `校准来源不一致：校准用的视频源和当前源（${source}）不一致，状态判断可能不准。` },
};

/**
 * One notice in the video area for calibration, with one explanation: the service's hint (commands in their own
 * block) after a short title, or the panel's own sentence when there is no hint. While the status is not
 * `running` the status row shows the hint, so the notice uses its own sentence. Coarse recognition is
 * informational; missing and mismatched calibration are warnings.
 */
export function CalibrationNotice({ calibration, status, sourceId }: { calibration: Calibration | null; status: PerceptionStatus | null; sourceId: unknown }) {
  if (calibration !== "fallback" && calibration !== "missing" && calibration !== "source_mismatch") return null;
  const notice = CALIBRATION_NOTICE[calibration];
  const hint = status && status.status === "running" && status.hint ? status.hint : null;
  return (
    <div className={`${notice.tone === "info" ? "banner-info" : "banner-warn"} calibration-notice`} role="status">
      {/* One paragraph: the service's hint alone, or the panel's own sentence when there is none. */}
      {hint ? <Hint text={hint} />
        : <div>{notice.text(String(sourceId ?? status?.source_id ?? "—"))}</div>}
    </div>
  );
}

export function Perception() {
  const { snapshot, perception } = useStore();
  const now = useNow(1000);
  const snap = snapshot.value;
  const state = snap?.state ?? {};
  const managed = perception.value ? perceptionView(perception.value) : null;
  // When managed perception is not running, the last snapshot is out of date: switch to the empty state in the
  // same render as the new status row, so the old snapshot and the new state are never shown together.
  const perceptionStopped = !!managed && !managed.unmanaged && perception.value?.status !== "running";
  const raw = perceptionStopped ? null : (state.perception ?? null) as Record<string, unknown> | null;
  const personalSlot = snap?.slots.personal;
  const isPerception = "person_state_duration_seconds" in state;
  const simulated = personalSlot?.source === "simulated" || personalSlot?.data_origin === "simulated";
  const personTs = typeof state.person_ts_ms === "number" ? state.person_ts_ms : null;
  const since = typeof state.state_since_ms === "number" ? state.state_since_ms : null;
  const reported = typeof state.person_state_duration_seconds === "number" ? state.person_state_duration_seconds : null;
  const stable = typeof state.state === "string" ? state.state : null;
  const replay = isReplay(raw);
  const calibration = calibrationOf(perceptionStopped ? null : perception.value, raw);
  const coarse = isCoarse(perceptionStopped ? null : perception.value, raw);

  // state.perception holds the latest perception snapshot as received; it is null for PersonSignal sources.
  let rawEmpty = "";
  if (perceptionStopped) {
    rawEmpty = "暂无感知快照";
  } else if (personalSlot?.source === "simulated") rawEmpty = "个人插槽是模拟器（PersonSignal），没有感知快照字段。";
  else if (isPerception) rawEmpty = "state.perception 为空：还没有收到感知快照。";
  else rawEmpty = "最新个人信号不是感知快照（state.perception 为 null）。";

  return (
    <Panel title="视频和感知" id="perception" className="perception-panel"
      actions={<>
        {simulated ? <SimBadge title="个人插槽数据来自模拟器" /> : personalSlot && <Badge>{personalSlot.source}</Badge>}
        {replay && <ReplayBadge title="当前画面来自文件回放" />}
      </>}>
      <SourceRow />
      <PerceptionRow />
      <CalibrationNotice calibration={calibration} status={perception.value} sourceId={raw?.source_id} />
      <VideoPreview replay={replay} />
      {snapshot.loading && !snap && <Loading />}
      {snapshot.error && !snap && <ErrorLine>{snapshot.error}</ErrorLine>}
      {snap && (
        <div className="perception-grid">
          <div className="perception-col">
            <h3 className="with-marks">感知快照{replay && <ReplayBadge title="快照来自文件回放" />}</h3>
            {raw ? (
              <dl className="kv compact">
                {RAW_FIELDS.map((field) => (
                  <div className="kv-row" key={field.key}>
                    <dt>{field.title}</dt>
                    <dd>
                      {rawValue(field.key, raw[field.key])}
                      {coarse && (field.key === "raw_activity" || field.key === "activity") && <> <CoarseMark /></>}
                    </dd>
                  </div>
                ))}
              </dl>
            ) : <Empty>{rawEmpty}</Empty>}
          </div>
          <div className="perception-col">
            <h3>决策用稳定状态</h3>
            <dl className="kv compact">
              <div className="kv-row">
                <dt>稳定状态</dt>
                <dd>
                  {stable ? <Badge tone={`state-${stable}`}>{stable}</Badge> : "—"}
                  {stable && <span className="muted"> {label(STATE_LABELS, stable)}</span>}
                </dd>
              </div>
              <div className="kv-row">
                <dt>已持续</dt>
                <dd className="num">
                  {reported !== null ? <span title="感知快照上报的 state_duration_seconds">{duration(reported * 1000)}</span>
                    : since !== null ? <span title="当前时间减 state_since_ms">{duration(now - since)}</span>
                    : <span className="muted">—</span>}
                </dd>
              </div>
              <div className="kv-row">
                <dt>状态起点</dt>
                <dd><Time ms={since} now={now} /></dd>
              </div>
              <div className="kv-row">
                <dt>信号质量</dt>
                <dd className="num">{typeof state.person_quality === "number" ? state.person_quality : <span className="muted">—</span>}</dd>
              </div>
              <div className="kv-row">
                <dt>信号时间</dt>
                <dd>
                  <Time ms={personTs} now={now} />
                  {personTs !== null && (
                    <span className={`num small ${now - personTs > 20_000 ? "text-bad" : "muted"}`}>（{ago(personTs, now)}）</span>
                  )}
                </dd>
              </div>
              <div className="kv-row">
                <dt>信号编号</dt>
                <dd><Id value={typeof state.person_event_id === "string" ? state.person_event_id : null} keep={22} /></dd>
              </div>
            </dl>
          </div>
        </div>
      )}
    </Panel>
  );
}
