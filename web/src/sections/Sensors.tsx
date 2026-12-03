import { Accelerometer } from "./Accelerometer";
import { useEffect } from "react";
import { useNow, useStore } from "../store";
import { Badge, Empty, ErrorLine, Loading, Panel, Segmented, SimBadge, Time } from "../components/ui";
import { LineChart, chartGaps, type Series } from "../components/LineChart";
import { deviceStatusInfo, environmentSource, offlineGaps, type EnvironmentSource } from "../lib/devices";
import { hrefFor, sharedValue, useShared } from "../lib/route";
import { WINDOWS, currentEnvironment, inRange, readingsFor, windowRange, type WindowKind } from "../lib/sensors";
import { useSourceRows } from "./useSourceRows";
import { SLOT_LABELS, label } from "../lib/labels";
import { ago, duration } from "../lib/time";

const SERIES: Series[] = [
  { key: "co2", title: "CO₂", unit: "ppm", digits: 0, minSpan: 20 },
  { key: "temperature", title: "温度", unit: "°C", digits: 1, minSpan: 1 },
  { key: "humidity", title: "湿度", unit: "%", digits: 1, minSpan: 2 },
];

function num(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

/** Chart window, shared by the home page and the devices page and kept across page switches. */
export const chartWindow = sharedValue<WindowKind>("10m");

/** Which device's environment signals are in use (main, or local when simulated); see lib/devices environmentSource. */
export function useEnvironmentSource(): EnvironmentSource {
  const { devices } = useStore();
  return environmentSource(devices.state);
}

/** Readings origin to draw: the in-use source's own; null when the devices endpoint has not said (draw all). */
function chartOrigin(source: EnvironmentSource): "real" | "simulated" | null {
  if (!source.device) return null;
  return source.origin === "simulated" ? "simulated" : source.origin === "real" ? "real" : null;
}

/** 「主板 · 实测」 or 「本机 · 模拟」, plus the main board's state when it is not the one supplying readings. */
export function EnvironmentSourceLine({ source }: { source: EnvironmentSource }) {
  if (!source.device) return null;
  const simulated = source.origin === "simulated";
  const main = source.main;
  const mainInfo = main ? deviceStatusInfo(main.status) : null;
  return (
    <div className="env-source small" role="status">
      <span className="muted">环境读数来源</span>{" "}
      <a href={hrefFor(`signal:${source.deviceId}/co2_ppm`)} className="env-source-name">
        {source.device.name}
      </a>{" "}
      {simulated ? <SimBadge title="环境读数来自本机模拟，附在「本机」设备下" /> : <Badge title="来自真实设备">实测</Badge>}
      {simulated && main && main.status !== "online" && (
        <span className={main.status === "offline" ? "text-bad" : "muted"}>
          ；{main.name}{mainInfo!.label}，没有实测读数
        </span>
      )}
    </div>
  );
}

export function WindowSwitch() {
  const { snapshot } = useStore();
  const [kind, setKind] = useShared(chartWindow);
  const snap = snapshot.value;
  return (
    <Segmented label="时间窗口" value={kind} onChange={setKind}
      options={WINDOWS.map((w) => ({
        value: w.kind, label: w.label,
        disabled: w.kind === "session" && !snap?.session_id,
        title: w.kind === "session" && !snap?.session_id ? "没有进行中的会话" : undefined,
      }))} />
  );
}

/**
 * The three environment curves for the shared window. Offline intervals of the environment device are gaps marked
 * 「离线」; other pauses longer than the reading validity are gaps marked 「无数据」. Nothing is interpolated.
 */
export function EnvironmentChart() {
  const { snapshot, readings, health, historyFrom, loadEnvironment, devices } = useStore();
  const [kind] = useShared(chartWindow);
  const now = useNow(1000);
  const snap = snapshot.value;
  const sessionStart = snap?.session_id ? snap.started_ms ?? null : null;
  const range = windowRange(kind, now, sessionStart);
  const rangeStart = range?.[0] ?? null;
  // Fetch history once per window choice; the window then slides forward on live readings from the stream.
  useEffect(() => {
    if (rangeStart !== null) void loadEnvironment(rangeStart);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [kind, sessionStart, loadEnvironment]);
  const loadingHistory = rangeStart !== null && (historyFrom === null || historyFrom > rangeStart + 5_000);
  const inWindow = range ? inRange(readings, range) : [];
  const source = environmentSource(devices.state);
  const validMs = (health.value?.valid_seconds ?? 300) * 1000;
  // Only the in-use source's readings: never a simulated curve under the main board's name, or the other way round.
  const visible = readingsFor(inWindow, chartOrigin(source));
  const gaps = range ? chartGaps(visible, range, offlineGaps(devices.state, source.deviceId, now), validMs) : [];
  if (!range) return <Empty>没有进行中的会话，「本段」不可用。</Empty>;
  if (visible.length === 0 && !gaps.some((gap) => gap.kind === "offline")) {
    return (
      <Empty>
        {loadingHistory ? "正在读取环境读数历史…" : readings.length === 0 ? "还没有有效的环境读数。" : "这个时间窗口内没有有效读数。"}
      </Empty>
    );
  }
  return <LineChart readings={visible} range={range} series={SERIES} gaps={gaps} gapMs={validMs} />;
}

export function Sensors() {
  const { snapshot, health, interaction } = useStore();
  const now = useNow(1000);
  const source = useEnvironmentSource();
  const snap = snapshot.value;
  const state = snap?.state ?? {};
  const envSlot = snap?.slots.environment ?? health.value?.slots.environment;
  const envSimulated = envSlot?.source === "simulated" || envSlot?.data_origin === "simulated";
  const available = state.environment_available === true;
  const envDevice = source.device;
  // Without a valid current reading the tiles show 「—」: the state may still carry the last values, which are not
  // current and must not be shown as if they were.
  const env = currentEnvironment(state, envDevice?.status ?? null);
  const deviceDown = env.missing === "offline" || env.missing === "not_connected";
  const missingText = env.missing === "offline" ? "设备离线" : env.missing === "not_connected" ? "设备未连上" : "无有效读数";

  const tiles = [
    { title: "CO₂", value: env.co2, unit: "ppm", digits: 0,
      extra: available && state.co2_high ? <Badge tone="warn">高值</Badge> : available && state.co2_rising ? <Badge tone="warn">上升</Badge> : null,
      hint: available && num(state.co2_change_ppm) !== null ? `趋势窗口内变化 ${num(state.co2_change_ppm)} ppm（${state.co2_readings} 个读数）` : undefined },
    { title: "温度", value: env.temperature, unit: "°C", digits: 1, extra: null, hint: undefined },
    { title: "湿度", value: env.humidity, unit: "%", digits: 1, extra: null, hint: undefined },
  ];

  return (
    <Panel title="传感器汇总" id="sensors"
      actions={<>
        {envSimulated && <SimBadge title="环境插槽数据来自模拟器" />}
        <WindowSwitch />
      </>}>
      <EnvironmentSourceLine source={source} />
      {snapshot.loading && !snap ? <Loading /> : (
        <div className="tiles">
          {tiles.map((tile) => (
            <div className={`tile${tile.value === null ? " tile-missing" : ""}`} key={tile.title} title={tile.hint}>
              <div className="tile-title">{tile.title}{tile.extra}</div>
              <div className="tile-value num">
                {tile.value === null ? <span className="muted">—</span> : tile.value.toFixed(tile.digits)}
                <span className="tile-unit">{tile.unit}</span>
              </div>
              {tile.value === null && (
                <div className={`small tile-missing-text ${deviceDown ? "text-bad" : "muted"}`}>
                  {deviceDown ? <a href={hrefFor(`device:${source.deviceId}`)}>{missingText}</a> : missingText}
                </div>
              )}
            </div>
          ))}
          <div className="tile tile-meta">
            <div className="tile-title">读数</div>
            <div className="small">
              {available && !deviceDown ? <>状态 <span className="mono-soft">{String(state.environment_status)}</span></>
                : deviceDown ? <span className="text-bad">{missingText}，没有当前读数</span>
                : <span className="text-bad">不可用{state.environment_latest_status ? `（最新状态 ${state.environment_latest_status}）` : ""}</span>}
            </div>
            <div className="small muted">
              {num(state.environment_ts_ms) !== null && <>{!available || deviceDown ? "上次 " : ""}<Time ms={num(state.environment_ts_ms)} now={now} />，{ago(num(state.environment_ts_ms)!, now)}</>}
            </div>
          </div>
        </div>
      )}
      {/* Environment first (tiles, then their chart or its empty line), then the accelerometer below a thin rule. */}
      <EnvironmentChart />
      <Accelerometer mainStatus={source.main?.status ?? null} now={now} taps={interaction.taps} />
    </Panel>
  );
}

/** Per-source view from GET /health; folded under the signal table. */
export function SourceTable() {
  const { health } = useStore();
  const now = useNow(1000);
  const h = health.value;
  const rows = useSourceRows(now);
  if (health.loading && !h) return <Loading>读取数据源…</Loading>;
  if (!h || !rows) return <ErrorLine>数据源不可用：{health.error}</ErrorLine>;
  return (
    <table className="table source-table">
      <thead>
        <tr>
          <th>来源</th><th>插槽</th><th className="col-kind">来源类型</th><th className="col-kind">data_origin</th><th>最后收到</th><th className="right" title="无效计数">无效</th>
        </tr>
      </thead>
      <tbody>
        {rows.length === 0 && <tr><td colSpan={6} className="muted">还没有任何来源上报数据。</td></tr>}
        {rows.map((row) => (
          <tr key={row.name} title={`来源类型 ${row.sourceType ?? "—"}，data_origin ${row.dataOrigin ?? "—"}`}>
            <td className="source-name">
              <span className="source-name-inner">
                <span className="mono-soft clip" title={row.name}>{row.name}</span>
                {row.simulated && <SimBadge />}
              </span>
            </td>
            <td className="nowrap">{row.slot ? label(SLOT_LABELS, row.slot) : <span className="muted" title="该来源不属于插槽（例如会话命令）">—</span>}</td>
            <td className="nowrap col-kind">{row.sourceType ? <span className="mono-soft">{row.sourceType}</span> : <span className="muted" title="/health 未给出来源类型">—</span>}</td>
            <td className="nowrap col-kind">{row.dataOrigin ? <span className="mono-soft">{row.dataOrigin}</span> : <span className="muted" title="/health 未给出 data_origin">—</span>}</td>
            <td className={`nowrap ${row.stale || row.deviceDown ? "text-bad" : ""}`}
              title={row.deviceDown && row.device ? `${row.device.name}${deviceStatusInfo(row.device.status).label}；时间只说明上次收到数据` : row.thresholdMs === null ? "不属于插槽，不判断超时" : `阈值 ${duration(row.thresholdMs)}`}>
              {row.deviceDown && row.device ? <>{row.device.name}{deviceStatusInfo(row.device.status).label}</>
                : <><Time ms={row.lastReceived} now={now} relative />{row.stale && <span className="small"> 超时</span>}</>}
            </td>
            <td className={`right num ${row.invalid ? "text-bad" : ""}`}>{row.invalid}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
