import { own } from "../lib/lookup";
import { useEffect, useMemo, useState, type KeyboardEvent, type MouseEvent, type ReactNode } from "react";
import { useNow, useStore } from "../store";
import { Badge, Empty, JsonView, Loading, Panel, ReplayBadge, Segmented, SimBadge, Time } from "../components/ui";
import {
  RSSI_TITLE, SIGNAL_STATUS, devicesPollMs, UNCONFIGURED_TEXT, deviceStatusInfo, devicesOf, filterSignals, formatBytes, isAbnormal,
  isStale, rowState, rssiLevel, signalAge, signalsOf, type Device, type Signal, type SignalFilter,
  type CameraTelemetry,
} from "../lib/devices";
import { calibrationOf, perceptionView } from "../lib/perception";
import { voiceHealthView } from "../lib/voice";
import { dialogueHealth, spendLevel, formatCloudAmount, wakeHealth, wakeReasonText } from "../lib/voiceDialogue";
import { clearFocus, hrefFor, sharedValue, useShared } from "../lib/route";
import { duration, fullTime } from "../lib/time";
import { EnvironmentChart, EnvironmentSourceLine, WindowSwitch, useEnvironmentSource } from "./Sensors";
import { CalibrationMark, Hint, TONE_DOT } from "./Perception";
import { ActionLog, ManualTrigger, OutcomeText } from "./Actions";
import { OUTCOME_LABELS, actuatorParts, type ActionState, type Outcome } from "../lib/actions";

const FLASH_MS = 1600;

/** Filters survive a page switch, like the rest of the page state. */
const filterStore = sharedValue<SignalFilter>({ device: null, abnormal: false });

export const deviceCardId = (id: string) => `device-${id}`;
export const signalRowId = (key: string) => `signal-${key.replace(/[^a-zA-Z0-9_-]/g, "-")}`;

const prefersReducedMotion = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches;

/** Scrolls to the card or row named by the URL and highlights it once. */
function useFocusTarget(focus: string | null, ready: boolean, setFilter: (filter: SignalFilter) => void) {
  useEffect(() => {
    if (!focus || !ready) return;
    const [kind, ...rest] = focus.split(":");
    const target = rest.join(":");
    const id = kind === "device" ? deviceCardId(target) : kind === "signal" ? signalRowId(target) : null;
    // A filtered-out row cannot be shown: drop the filters first, then look again on the next frame.
    if (kind === "signal") setFilter({ device: null, abnormal: false });
    clearFocus();
    if (!id) return;
    // Not cancelled when the focus request is cleared from the URL (which re-runs this effect).
    requestAnimationFrame(() => {
      const element = document.getElementById(id);
      if (!element) return;
      const reduce = prefersReducedMotion();
      element.scrollIntoView({ block: "center", behavior: reduce ? "auto" : "smooth" });
      element.focus({ preventScroll: true });
      element.classList.remove("flash");
      void element.offsetWidth;
      element.classList.add("flash");
      window.setTimeout(() => element.classList.remove("flash"), FLASH_MS);
    });
  }, [focus, ready, setFilter]);
}

export function DevicesPage({ focus }: { focus: string | null }) {
  const { devices, connection, refreshDevices, actions, refreshActions } = useStore();
  const now = useNow(1000);
  // device_status is only sent when a device's state changes; readings and sample times move between changes, so the
  // open page reads the endpoint again. Answers older than an applied event are dropped per device (as_of_seq).
  // The only polling: every 5 s while this page is open (after a failure too); every 30 s while the endpoint is 404.
  const pollMs = devicesPollMs(devices.phase);
  useEffect(() => {
    const timer = window.setInterval(() => { void refreshDevices(); }, pollMs);
    return () => window.clearInterval(timer);
  }, [refreshDevices, pollMs]);
  // Actions come with the stream; the endpoint is only read again while it is missing (30 s) or failing (5 s).
  useEffect(() => {
    if (actions.phase === "ready" || actions.phase === "loading") return;
    const timer = window.setInterval(() => { void refreshActions(); }, devicesPollMs(actions.phase));
    return () => window.clearInterval(timer);
  }, [refreshActions, actions.phase]);
  const [filter, setFilter] = useShared(filterStore);
  const list = useMemo(() => devicesOf(devices.state), [devices.state]);
  const signals = useMemo(() => signalsOf(devices.state), [devices.state]);
  useFocusTarget(focus, devices.loaded, setFilter);
  const toggleDevice = (id: string) => setFilter({ ...filter, device: filter.device === id ? null : id });
  const disconnected = connection.status !== "open";

  let body: ReactNode;
  if (!devices.loaded) {
    if (devices.phase === "loading") body = <Loading>读取设备…</Loading>;
    else if (devices.phase === "missing") {
      body = (
        <div className="devices-empty" role="status">
          <strong>服务还没有提供设备接口</strong>
          <span>GET <code className="mono">/dashboard/devices</code> 返回 404。这一页打开时每 30 秒检查一次，服务加上设备接口后自动显示。</span>
        </div>
      );
    } else {
      body = (
        <div className="devices-empty bad" role="alert">
          <strong>{devices.phase === "unavailable" ? "设备接口暂时不可用" : "读取设备失败"}</strong>
          <span className="mono-soft">{devices.error}</span>
          <span className="muted">这一页打开时每 5 秒重试一次。</span>
        </div>
      );
    }
  } else {
    body = (
      <>
        <div className="device-cards">
          {list.map((device) => (
            <DeviceCard key={device.id} device={device} signals={signals.filter((s) => s.deviceId === device.id)} now={now}
              selected={filter.device === device.id} onToggle={() => toggleDevice(device.id)} />
          ))}
          {list.length === 0 && <Empty>服务没有列出任何设备。</Empty>}
        </div>
        <SignalTable devices={list} signals={signals} filter={filter} setFilter={setFilter} now={now} actionState={actions.state} />
      </>
    );
  }

  return (
    <div className="devices-page">
      {devices.loaded && (disconnected || devices.phase !== "ready") && (
        <div className="devices-banner" role="status">
          {disconnected ? "实时连接已断开" : devices.phase === "missing" ? "设备接口返回 404" : `最近一次读取设备失败：${devices.error}`}
          ，下面是 {devices.updatedAt ? <Time ms={devices.updatedAt} now={now} /> : "上次"} 的结果。数据龄继续计时，超过阈值会标为「过期」。
        </div>
      )}
      <div className="devices-grid">
        <div className="devices-main">
          {body}
          <ManualTrigger main={list.find((device) => device.id === "main")} signals={signals} devicesLoaded={devices.loaded}
            devicesPhase={devices.phase} devicesUpdatedAt={devices.updatedAt} />
          <ActionLog />
        </div>
        <Panel title="环境趋势" id="device-trends" className="device-trends"
          actions={<><EnvOrigin /><WindowSwitch /></>}>
          <TrendSource />
          <EnvironmentChart />
        </Panel>
      </div>
    </div>
  );
}

/** Same marking as the home page: a 「模拟」 badge in the panel head when environment data is simulated. */
function TrendSource() {
  return <EnvironmentSourceLine source={useEnvironmentSource()} />;
}

function EnvOrigin() {
  const { health } = useStore();
  const source = useEnvironmentSource();
  const slot = health.value?.slots.environment;
  const simulated = source.origin === "simulated" || (!source.device && (slot?.source === "simulated" || slot?.data_origin === "simulated"));
  return simulated ? <SimBadge title="环境读数来自本机模拟" /> : null;
}

// ---------------------------------------------------------------------------------------------------------------
// Device cards

function StatusMark({ status }: { status: string }) {
  const known = ["online", "offline", "unconfigured", "never_seen"].includes(status);
  return <span className={`status-mark mark-${known ? status : "unknown"}`} aria-hidden />;
}

function minutes(ms: number): string {
  const total = Math.max(0, Math.floor(ms / 60_000));
  if (total < 1) return "不到 1 分钟";
  if (total < 60) return `${total} 分钟`;
  return `${Math.floor(total / 60)} 小时 ${total % 60} 分钟`;
}

function DeviceStatusText({ device, now }: { device: Device; now: number }) {
  const info = deviceStatusInfo(device.status);
  let text: ReactNode = info.label;
  if (device.status === "offline") {
    text = device.offlineSinceMs !== null
      ? <span title={`离线起点 ${fullTime(device.offlineSinceMs)}`}>离线 {minutes(now - device.offlineSinceMs)}</span>
      : "离线";
  }
  if (device.status === "never_seen") {
    text = <span>从未连上{device.attempts !== null && <span className="device-attempts">，已尝试 <span className="num">{device.attempts}</span> 次</span>}</span>;
  }
  const known = ["online", "offline", "unconfigured", "never_seen"].includes(device.status);
  return (
    <span className={`device-status tone-${info.tone}`}>
      <StatusMark status={device.status} />
      {known ? text : <code className="mono" title="页面不认识的状态，原样显示">{device.status}</code>}
    </span>
  );
}

/** Count that turns red above zero; missing is 「—」. */
function Count({ value }: { value: number | null }) {
  if (value === null) return <span className="muted">—</span>;
  return <span className={`num${value > 0 ? " text-bad" : ""}`}>{value}</span>;
}

function Missing() {
  return <span className="muted">—</span>;
}

function Rssi({ dbm }: { dbm: number | null }) {
  if (dbm === null) return <Missing />;
  const level = rssiLevel(dbm);
  return (
    <span className="rssi" title={RSSI_TITLE}>
      <span className="num">{dbm} dBm</span>
      <span className="rssi-bars" aria-hidden>
        {[1, 2, 3, 4].map((bar) => <span key={bar} className={bar <= level.bars ? "on" : ""} style={{ height: `${bar * 25}%` }} />)}
      </span>
      <span className={level.label === "弱" ? "text-warn" : undefined}>{level.label}</span>
    </span>
  );
}

/** Red while the device is failing; a past error on a healthy device is history and stays secondary. */
function ErrorText({ text, at, now, current }: { text: string | null; at: number | null; now: number; current: boolean }) {
  const [open, setOpen] = useState(false);
  if (!text) return <Missing />;
  return (
    <span className={`error-text${open ? " open" : ""}`}>
      <button type="button" className={`error-toggle mono${current ? "" : " past"}`} aria-expanded={open} title={open ? "收起" : text}
        onClick={() => setOpen(!open)}>{text}</button>
      {at !== null && <span className="small muted error-at"><Time ms={at} now={now} relative /></span>}
    </span>
  );
}

function Row({ label, children, dim, title }: { label: string; children: ReactNode; dim?: boolean; title?: string }) {
  return (
    <div className={`kv-row${dim ? " dim" : ""}`} title={title}>
      <dt>{label}</dt>
      <dd>{children}</dd>
    </div>
  );
}

function valueText(signal: Signal, value: number | null): string | null {
  if (value === null) return null;
  return `${value.toFixed(signal.digits)}${signal.unit ? ` ${signal.unit}` : ""}`;
}

/** The card's reading line: current values, or 「离线，无数据」 with the last values in small print. */
function CardReadings({ device, signals, now }: { device: Device; signals: Signal[]; now: number }) {
  // The board's outputs are listed in the signal table and the action log, not among the readings.
  const live = signals.filter((signal) => !signal.placeholder && !signal.actuator);
  if (!live.length) return null;
  if (device.status !== "online") {
    const last = live.filter((signal) => signal.lastValue !== null);
    return (
      <div className="device-readings off">
        <span className={device.status === "offline" ? "text-bad" : "muted"}>{device.status === "offline" ? "离线，无数据" : "没有数据"}</span>
        {last.length > 0 && (
          <span className="small muted">
            上次：{last.map((signal) => `${signal.name} ${valueText(signal, signal.lastValue)}`).join("，")}
            {last[0].lastTsMs !== null && <>，<Time ms={last[0].lastTsMs} now={now} /></>}
          </span>
        )}
      </div>
    );
  }
  return (
    <div className="device-readings">
      {live.map((signal) => (
        <span key={signal.key} className="device-reading">
          <span className="muted">{signal.name}</span>{" "}
          <span className={`num${signal.status === "idle" ? " muted" : isStale(signal, now) ? " text-warn" : ""}`}
            title={signal.status === "idle" ? SIGNAL_STATUS.idle.label : undefined}>
            {valueText(signal, signal.value) ?? signal.summary ?? "—"}
          </span>
        </span>
      ))}
    </div>
  );
}

/** Managed perception on the 「本机」 card, with the home page's labels; actions stay on the home page. */
function LocalPerception() {
  const { perception, snapshot } = useStore();
  const status = perception.value;
  if (!status) {
    return perception.error
      ? <Row label="感知程序"><span className="text-bad" title={perception.error}>状态未知</span></Row>
      : <Row label="感知程序"><Missing /></Row>;
  }
  const view = perceptionView(status);
  return (
    <>
      <Row label="感知程序">
        <span className={`tone-${view.tone}`}><span className={`dot ${TONE_DOT[view.tone]}`} aria-hidden /> {view.label}</span>
        <CalibrationMark calibration={calibrationOf(status, (snapshot.value?.state?.perception ?? null) as Record<string, unknown> | null)} />
        {status.restarts > 0 && <span className="small muted"> · 重启 <span className="num">{status.restarts}</span> 次</span>}
        {perception.error && <span className="small text-bad">（未更新）</span>}
        {" "}<a href={hrefFor("home")} className="small">到监控页处理</a>
      </Row>
      {view.needsAction && status.hint && <div className="device-hint"><Hint text={status.hint} /></div>}
    </>
  );
}

/** Spoken reminders and input on this computer, from GET /health `voice`: four rows, or one line when off. */
function VoiceSection() {
  const { health } = useStore();
  const view = voiceHealthView(health.value?.voice);
  const dialogue = dialogueHealth(health.value?.voice);
  const wake = wakeHealth(health.value?.voice);
  if (!view) return null;
  const level = spendLevel(dialogue);
  if (view.off) return <div className="device-voice off small muted"><span className="device-voice-title">语音</span> 语音未开启</div>;
  return (
    <div className="device-voice" id="device-local-voice">
      <div className="device-voice-title">语音</div>
      {view.status && (
        <div className={`device-voice-status small ${view.status.tone === "bad" ? "text-bad" : "muted"}`} role="status">
          <span className={`dot ${view.status.tone === "bad" ? "dot-bad" : "dot-unknown"}`} aria-hidden /> {view.status.text}
        </div>
      )}
      <dl className="kv compact device-kv">
        {view.rows.map((row) => (
          <Row key={row.key} label={row.label}>
            <span className={row.ready === false ? "text-bad" : row.ready === null ? "muted" : undefined}>
              <span className={`dot ${row.ready === true ? "dot-ok" : row.ready === false ? "dot-bad" : "dot-unknown"}`} aria-hidden /> {row.text}
            </span>
            {row.reason && <span className="small muted">（{row.reason}）</span>}
          </Row>
        ))}
        {dialogue.provider === "openai" && (
          <>
            <Row label="云端今日估算">
              <span className={`num spend-${level}`}>{formatCloudAmount(dialogue.todayUsd)}</span>
              <span className={`small spend-note spend-${level}`}>
                {level === "reached" ? "（已到上限，今天停用云端对话）" : level === "near" ? "（接近上限）" : "（估算）"}
              </span>
            </Row>
            <Row label="云端每日上限"><span className="num">{formatCloudAmount(dialogue.capUsd)}</span><span className="small muted">（按服务时区的自然日）</span></Row>
          </>
        )}
        {wake.known && (
          <Row label="唤醒词">
            <span className={wake.standby ? undefined : "muted"}>
              <span className={`dot ${wake.standby ? "dot-ok" : !wake.available ? "dot-bad" : "dot-unknown"}`} aria-hidden />
              {" "}{wake.standby ? `待命中（「${wake.phrase}」）` : !wake.available ? "不可用" : wake.paused ? "暂停待命" : "已关闭"}
            </span>
            {(!wake.available || wake.paused) && wake.reason && <span className="small muted">（{wakeReasonText(wake.reason)}）</span>}
            {wake.todayCount !== null && <span className="small muted"> · 今天唤醒 <span className="num">{wake.todayCount}</span> 次</span>}
          </Row>
        )}
      </dl>
    </div>
  );
}

/** Microphone and protection rows of the camera board (Arduino firmware); values as the board reports them. */
function CameraRows({ camera, dim }: { camera: CameraTelemetry; dim: boolean }) {
  const yesNo = (value: boolean | null, yes: string, no: string) => (value === null ? <Missing /> : value ? yes : no);
  const value = (v: number | string | null, unit = "") => (v === null ? <Missing /> : <span className="num">{v}{unit}</span>);
  return (
    <>
      <Row label="板载麦克风" dim={dim}>
        {camera.micOk === null ? <Missing /> : <span className={camera.micOk ? undefined : "text-bad"}>
          <span className={`dot ${camera.micOk ? "dot-ok" : "dot-bad"}`} aria-hidden /> {camera.micOk ? "正常" : "异常"}</span>}
      </Row>
      <Row label="麦克风连接" dim={dim}>{yesNo(camera.micHasListener, "有收音连接", "无")}</Row>
      <Row label="采样率" dim={dim}>{value(camera.micSampleRate, " Hz")}</Row>
      <Row label="已送出音频" dim={dim}>
        {camera.audioBytesSent === null ? <Missing /> : <span className="num" title={`${camera.audioBytesSent} 字节`}>{formatBytes(camera.audioBytesSent)}</span>}
      </Row>
      <Row label="音频端口" dim={dim}>{value(camera.audioPort)}</Row>
      <Row label="芯片温度" dim={dim}>{value(camera.chipTempC, " °C")}</Row>
      <Row label="本次连播" dim={dim}>{value(camera.streamSeconds, " 秒")}</Row>
      <Row label="上次连播结束" dim={dim}>{camera.lastStreamEnd ? <code className="mono">{camera.lastStreamEnd}</code> : <Missing />}</Row>
      <Row label="重启原因" dim={dim}>{camera.resetReason ? <code className="mono">{camera.resetReason}</code> : <Missing />}</Row>
    </>
  );
}

function DeviceCard({ device, signals, now, selected, onToggle }: {
  device: Device; signals: Signal[]; now: number; selected: boolean; onToggle: () => void;
}) {
  const offline = device.status === "offline";
  const board = !device.host;
  // Board-only rows are left out for this computer when it has nothing to show in them.
  const show = (value: unknown) => board || value !== null;
  const onClick = (event: MouseEvent<HTMLElement>) => {
    const target = event.target as HTMLElement;
    if (target.closest("a, button, summary, input, .selectable")) return;
    if (window.getSelection()?.toString()) return;
    onToggle();
  };
  return (
    <article id={deviceCardId(device.id)} tabIndex={-1} onClick={onClick}
      className={`device-card status-${device.status}${selected ? " selected" : ""}`} aria-label={`${device.name}，${deviceStatusInfo(device.status).label}`}>
      <header className="device-head">
        <button type="button" className="device-title" aria-pressed={selected} onClick={onToggle}
          title={selected ? "取消筛选" : "信号总表只看这块设备"}>
          <span className="device-name">{device.name}</span>
          {device.model && <span className="device-model">{device.model}</span>}
        </button>
        <DeviceStatusText device={device} now={now} />
      </header>
      {device.status === "unconfigured" ? (
        <>
          <p className="device-note">{device.hint ?? UNCONFIGURED_TEXT}</p>
          {/* Voice does not depend on whether perception is configured. */}
          {device.host && <VoiceSection />}
        </>
      ) : (
        <>
          <CardReadings device={device} signals={signals} now={now} />
          <dl className="kv compact device-kv">
            <Row label="最后连上">
              {device.lastSeenMs !== null ? <Time ms={device.lastSeenMs} now={now} relative />
                : device.status === "never_seen" ? <span className="muted">从未</span> : <Missing />}
            </Row>
            <Row label="连续失败"><Count value={device.failures} /></Row>
            <Row label="最近错误"><ErrorText text={device.lastError} at={device.lastErrorMs} now={now}
              current={device.status !== "online" || (device.failures ?? 0) > 0} /></Row>
            {show(device.address) && (
              <Row label="地址">{device.address ? <code className="mono selectable">{device.address}</code> : <Missing />}</Row>
            )}
            {show(device.firmware) && <Row label="固件" dim={offline}>{device.firmware ? <code className="mono">{device.firmware}</code> : <Missing />}</Row>}
            {show(device.uptimeS) && (
              <Row label="运行时长" dim={offline}>
                {device.uptimeS !== null ? <span className="num" title={`${device.uptimeS} 秒`}>{duration(device.uptimeS * 1000)}</span> : <Missing />}
              </Row>
            )}
            {show(device.rssiDbm) && <Row label="Wi-Fi 信号" dim={offline}><Rssi dbm={device.rssiDbm} /></Row>}
            {show(device.freeHeapBytes) && (
              <Row label="空闲内存" dim={offline}>
                {device.freeHeapBytes !== null ? <span className="num" title={`${device.freeHeapBytes} 字节`}>{formatBytes(device.freeHeapBytes)}</span> : <Missing />}
              </Row>
            )}
            {show(device.wifiReconnects) && <Row label="Wi-Fi 重连" dim={offline}><Count value={device.wifiReconnects} /></Row>}
            {device.camera && <CameraRows camera={device.camera} dim={offline} />}
            {device.host && <LocalPerception />}
          </dl>
          {device.host && <VoiceSection />}
          {device.status !== "online" && device.hint && <p className="device-note small">{device.hint}</p>}
        </>
      )}
    </article>
  );
}

// ---------------------------------------------------------------------------------------------------------------
// Signal table

/** Why an output row is unavailable: the board's own state when it is not online. */
function unavailableText(device: Device | undefined): string {
  if (!device || device.status === "online") return "不可用";
  const name = device.name;
  if (device.status === "offline") return `不可用（${name}离线）`;
  return `不可用（${name}${deviceStatusInfo(device.status).label}）`;
}

function StatusCell({ signal, device }: { signal: Signal; device: Device | undefined }) {
  const state = rowState(signal, device);
  if (state === "placeholder") return <span>未接入</span>;
  if (signal.actuator && state === "offline") {
    return <span className="signal-status tone-bad">{unavailableText(device)}{signal.status && <> <code className="mono code-soft">{signal.status}</code></>}</span>;
  }
  if (state === "offline") {
    const info = deviceStatusInfo(device?.status ?? "");
    return <span className={`tone-${info.tone}`}>{device?.status === "offline" ? "设备离线" : info.label}</span>;
  }
  if (!signal.status) return <Missing />;
  const known = own(SIGNAL_STATUS, signal.status);
  if (!known) return <code className="mono" title="页面不认识的状态，原样显示">{signal.status}</code>;
  return (
    <span className={`signal-status tone-${known.tone}`}>
      {state === "busy" && <span className="spinner small quiet" aria-hidden />}
      {known.label} <code className="mono code-soft">{signal.status}</code>
    </span>
  );
}

/** Output rows: the last action (what, result, how long ago); while unavailable it stays as 「上次」. */
function ActuatorValue({ signal, device, now, actionState }: { signal: Signal; device: Device | undefined; now: number; actionState: ActionState }) {
  const summary = signal.actuator!;
  const parts = actuatorParts(signal.id, summary, actionState);
  if (rowState(signal, device) === "offline") {
    return (
      <span className="value-off">
        <span className="muted">—</span> <span className="small text-bad">不可用</span>
        {parts && (
          <span className="small muted last-value">
            上次：{parts.what}{parts.outcome && <>，{own(OUTCOME_LABELS, parts.outcome as Outcome) ?? parts.outcome}</>}
            {summary.lastTsMs !== null && <>，<Time ms={summary.lastTsMs} now={now} relative /></>}
          </span>
        )}
      </span>
    );
  }
  if (!parts) return <span className="muted">还没有动作</span>;
  return (
    <span className="actuator-value">
      <span className="actuator-what" title={parts.what}>{parts.what}</span>
      {parts.outcome && <OutcomeText outcome={parts.outcome} />}
      {summary.lastTsMs !== null && <span className="small muted"><Time ms={summary.lastTsMs} now={now} relative /></span>}
    </span>
  );
}

function OriginCell({ signal }: { signal: Signal }) {
  if (signal.origin === "simulated") return <SimBadge />;
  if (signal.origin === "replay") return <ReplayBadge title="数据来自文件回放" />;
  if (signal.origin === "real") return <Badge title="来自真实设备">实测</Badge>;
  return <Missing />;
}

function ValueCell({ signal, device, now, actionState }: { signal: Signal; device: Device | undefined; now: number; actionState: ActionState }) {
  if (signal.actuator) return <ActuatorValue signal={signal} device={device} now={now} actionState={actionState} />;
  const state = rowState(signal, device);
  if (state === "placeholder") return <Missing />;
  if (state === "offline") {
    const last = valueText(signal, signal.lastValue);
    return (
      <span className="value-off">
        <span className="muted">—</span>{" "}
        <span className={`small ${device?.status === "offline" ? "text-bad" : "muted"}`}>{device?.status === "offline" ? "离线，无数据" : "无数据"}</span>
        {last && (
          <span className="small muted last-value">
            上次：{last}{signal.lastTsMs !== null && <>，<Time ms={signal.lastTsMs} now={now} /></>}
          </span>
        )}
      </span>
    );
  }
  const text = valueText(signal, signal.value) ?? signal.summary;
  return text ? <span className="num">{text}</span> : <Missing />;
}

function AgeCell({ signal, now }: { signal: Signal; now: number }) {
  const age = signalAge(signal, now);
  if (age === null) return <Missing />;
  const stale = isStale(signal, now);
  return (
    <span className={stale ? "text-warn" : undefined} title={signal.status === "idle" ? "空闲，未在取流：不判断过期" : `超过 ${duration(signal.staleAfterMs)}算过期`}>
      <span className="num age">{duration(age)}</span>{stale && <span className="stale-tag">过期</span>}
    </span>
  );
}

function SignalTable({ devices, signals, filter, setFilter, now, actionState }: {
  devices: Device[]; signals: Signal[]; filter: SignalFilter; setFilter: (filter: SignalFilter) => void; now: number; actionState: ActionState;
}) {
  const [open, setOpen] = useState<Set<string>>(() => new Set());
  const byId = new Map(devices.map((device) => [device.id, device]));
  const rows = filterSignals(signals, devices, filter, now);
  const abnormal = signals.filter((signal) => isAbnormal(signal, byId.get(signal.deviceId), now)).length;
  const toggle = (key: string) => setOpen((current) => {
    const next = new Set(current);
    if (next.has(key)) next.delete(key);
    else next.add(key);
    return next;
  });
  const onKey = (event: KeyboardEvent<HTMLTableRowElement>, key: string) => {
    if (event.target !== event.currentTarget) return;
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      toggle(key);
    }
  };
  return (
    <Panel title="信号总表" id="signals" className="signals-panel"
      actions={<>
        <Segmented label="按设备筛选" value={filter.device ?? "__all"}
          onChange={(value) => setFilter({ ...filter, device: value === "__all" ? null : value })}
          options={[{ value: "__all", label: "全部" }, ...devices.map((device) => ({ value: device.id, label: device.name }))]} />
        <label className="check">
          <input type="checkbox" checked={filter.abnormal} onChange={(event) => setFilter({ ...filter, abnormal: event.target.checked })} />
          只看异常<span className="num muted">（{abnormal}）</span>
        </label>
      </>}>
      <table className="table signal-table">
        <colgroup>
          <col className="c-device" /><col className="c-name" /><col className="c-value" /><col className="c-time" />
          <col className="c-age" /><col className="c-status" /><col className="c-origin" />
        </colgroup>
        <thead>
          <tr><th>设备</th><th>信号</th><th>最近值</th><th>采样时间</th><th>数据龄</th><th>状态</th><th>来源</th></tr>
        </thead>
        <tbody>
          {rows.length === 0 && (
            <tr><td colSpan={7} className="muted">{filter.abnormal ? "没有异常的信号。" : "没有信号。"}</td></tr>
          )}
          {rows.map((signal) => {
            const device = byId.get(signal.deviceId);
            const state = rowState(signal, device);
            const expanded = open.has(signal.key);
            return [
              <tr key={signal.key} id={signalRowId(signal.key)} tabIndex={0} aria-expanded={expanded}
                className={`clickable signal-row row-${state}${expanded ? " selected" : ""}`}
                title={expanded ? "收起原始数据" : "展开原始数据"}
                onClick={() => { if (!window.getSelection()?.toString()) toggle(signal.key); }}
                onKeyDown={(event) => onKey(event, signal.key)}>
                <td className="nowrap clip-cell">
                  <span className="caret" aria-hidden>{expanded ? "▾" : "▸"}</span>{device?.name ?? signal.deviceId}
                </td>
                <td className="clip-cell">{signal.name} <code className="mono code-soft">{signal.id}</code></td>
                <td><ValueCell signal={signal} device={device} now={now} actionState={actionState} /></td>
                <td className="nowrap">
                  {signal.actuator
                    ? signal.actuator.lastTsMs !== null && state !== "offline"
                      ? <span title="最近一次动作的时间"><Time ms={signal.actuator.lastTsMs} now={now} /></span> : <Missing />
                    : signal.tsMs !== null ? <Time ms={signal.tsMs} now={now} /> : <Missing />}
                </td>
                <td className="nowrap">
                  {state === "placeholder" ? <Missing />
                    : signal.actuator ? <span className="muted" title="动作不是读数，没有数据龄，不判断过期">—</span>
                    : <AgeCell signal={signal} now={now} />}
                </td>
                <td className="wrap-cell"><StatusCell signal={signal} device={device} /></td>
                <td className="nowrap">{state === "placeholder" || state === "offline" ? <Missing /> : <OriginCell signal={signal} />}</td>
              </tr>,
              expanded && (
                <tr key={`${signal.key}-raw`} className="signal-raw">
                  <td colSpan={7}><JsonView value={signal.raw} /></td>
                </tr>
              ),
            ];
          })}
        </tbody>
      </table>
      <div className="small muted table-foot">
        显示 <span className="num">{rows.length}</span> / <span className="num">{signals.length}</span> 行。点一行或按 Enter 展开原始数据。
        {filter.device && <> <button type="button" className="link-button" onClick={() => setFilter({ ...filter, device: null })}>取消设备筛选</button></>}
      </div>
    </Panel>
  );
}
