import { own } from "./lookup";
/**
 * Devices and signals: GET /dashboard/devices and the device_status stream event.
 *
 * Shapes follow docs/dashboard-service-contract.md, 「设备和信号」. Everything that depends on the wire shape is in
 * this file: the Wire* types, adaptDevices / adaptDeviceEvent, and the constants used when the service leaves a value
 * out. The page only reads the models below.
 *
 * A signal is identified by device_id + signal_id (Signal.key). The same signal_id can appear under two devices:
 * with a simulated environment the three readings are attached to `local` while `main` keeps its own rows.
 *
 * The rows oled, servo and speaker are the board's outputs (lib/actions.ts): their summary is the last action
 * ({last_kind, last_result, last_ts_ms}) and they have no data age.
 */

import { ACTUATOR_STATUS, adaptActuatorSummary, type ActuatorSummary } from "./actions";

// ---------------------------------------------------------------------------------------------------------------
// Wire shape

export interface WireDevice {
  device_id: string;
  name?: string | null;
  model?: string | null;
  /** "board" for the ESP32 boards, "host" for this computer. */
  kind?: string | null;
  status: string;
  host?: string | null;
  port?: number | null;
  last_seen_ms?: number | null;
  offline_since_ms?: number | null;
  consecutive_failures?: number | null;
  attempts?: number | null;
  last_error?: string | null;
  last_error_ms?: number | null;
  hint?: string | null;
  firmware_version?: string | null;
  uptime_s?: number | null;
  rssi_dbm?: number | null;
  free_heap_bytes?: number | null;
  wifi_reconnects?: number | null;
  /** Offline intervals intersecting the last 24 hours, newest first, at most 50; an open one has to_ms null. */
  offline_intervals?: { from_ms: number; to_ms: number | null }[];
}

export interface WireSignal {
  signal_id: string;
  device_id: string;
  name?: string | null;
  unit?: string | null;
  value?: number | null;
  summary?: unknown;
  ts_ms?: number | null;
  status?: string | null;
  data_origin?: string | null;
  stale_after_s?: number | null;
  placeholder?: boolean | null;
  last_value?: number | null;
  last_ts_ms?: number | null;
  /** Name of the matching /health source, so the status bar can point at this row. */
  source?: string | null;
}

// ---------------------------------------------------------------------------------------------------------------
// Page model

export type DeviceStatus = "online" | "offline" | "unconfigured" | "never_seen";
export type DataOriginKind = "real" | "simulated" | "replay";

export interface Device {
  id: string;
  name: string;
  model: string | null;
  /** This computer: no Wi-Fi or firmware rows. */
  host: boolean;
  known: boolean;
  /** One of DeviceStatus, or the service's code as-is when it is new to the page. */
  status: string;
  address: string | null;
  lastSeenMs: number | null;
  offlineSinceMs: number | null;
  failures: number | null;
  attempts: number | null;
  lastError: string | null;
  lastErrorMs: number | null;
  hint: string | null;
  firmware: string | null;
  uptimeS: number | null;
  rssiDbm: number | null;
  freeHeapBytes: number | null;
  wifiReconnects: number | null;
  /** From the service; null when the answer has no offline_intervals (older service). */
  offlineIntervals: Interval[] | null;
  /** Camera board (Arduino firmware) microphone and protection data; null for other devices and older firmware. */
  camera: CameraTelemetry | null;
  raw: unknown;
}

/** `camera` of a device row (contract: 设备 → Arduino 固件). Missing fields stay null. */
export interface CameraTelemetry {
  micOk: boolean | null;
  micHasListener: boolean | null;
  micSampleRate: number | null;
  audioBytesSent: number | null;
  audioPort: number | null;
  chipTempC: number | null;
  streamSeconds: number | null;
  lastStreamEnd: string | null;
  resetReason: string | null;
}

const flag = (value: unknown): boolean | null => (typeof value === "boolean" ? value : null);

export function adaptCamera(raw: unknown): CameraTelemetry | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const c = raw as Record<string, unknown>;
  return {
    micOk: flag(c.mic_ok), micHasListener: flag(c.mic_has_listener), micSampleRate: num(c.mic_sample_rate),
    audioBytesSent: num(c.audio_bytes_sent), audioPort: num(c.audio_port), chipTempC: num(c.chip_temp_c),
    streamSeconds: num(c.stream_seconds), lastStreamEnd: str(c.last_stream_end), resetReason: str(c.reset_reason),
  };
}

export interface Interval { from: number; to: number | null }

export interface Signal {
  key: string;
  id: string;
  deviceId: string;
  name: string;
  unit: string | null;
  digits: number;
  /** Current value; always null while the device is not online. */
  value: number | null;
  /** Readable summary for signals without a number (frames, perception snapshots). */
  summary: string | null;
  tsMs: number | null;
  status: string | null;
  origin: DataOriginKind | null;
  staleAfterMs: number;
  placeholder: boolean;
  lastValue: number | null;
  lastTsMs: number | null;
  source: string | null;
  /** Output rows (oled, servo, speaker) that are wired: the last action, kept while the board is away. */
  actuator: ActuatorSummary | null;
  raw: unknown;
}

export interface DevicesModel {
  asOfSeq: number;
  devices: Device[];
  signals: Signal[];
}

// ---------------------------------------------------------------------------------------------------------------
// Constants

/**
 * Device ids the page knows, in display order. Names and models are read from the service (`name`, `model`); without
 * them the card shows the id. The id is only used for order and, when `kind` is missing, to tell this computer apart.
 */
export const DEVICE_ORDER = ["main", "camera", "local"];
export const HOST_DEVICE = "local";

/** Data age after which a signal is 「过期」 when the service gives no stale_after_s. */
export const DEFAULT_STALE_MS: Record<string, number> = {
  co2_ppm: 120_000,
  temperature_c: 120_000,
  humidity_pct: 120_000,
  camera_frame: 10_000,
  perception_snapshot: 20_000,
};
export const FALLBACK_STALE_MS = 60_000;

interface KnownSignal { name: string; deviceId: string; unit: string | null; digits: number; placeholder?: boolean }
export const KNOWN_SIGNALS: Record<string, KnownSignal> = {
  co2_ppm: { name: "CO₂", deviceId: "main", unit: "ppm", digits: 0 },
  temperature_c: { name: "温度", deviceId: "main", unit: "°C", digits: 1 },
  humidity_pct: { name: "湿度", deviceId: "main", unit: "%", digits: 1 },
  camera_frame: { name: "视频帧", deviceId: "camera", unit: null, digits: 0 },
  perception_snapshot: { name: "感知快照", deviceId: "local", unit: null, digits: 0 },
  oled: { name: "OLED 屏幕", deviceId: "main", unit: null, digits: 0, placeholder: true },
  servo: { name: "舵机", deviceId: "main", unit: null, digits: 0, placeholder: true },
  speaker: { name: "扬声器", deviceId: "main", unit: null, digits: 0, placeholder: true },
  button: { name: "按键", deviceId: "main", unit: null, digits: 0, placeholder: true },
};
export const SIGNAL_ORDER = Object.keys(KNOWN_SIGNALS);
export const ENVIRONMENT_SIGNALS = ["co2_ppm", "temperature_c", "humidity_pct"];
/** The board's outputs; not readings, so never stale. */
export const ACTUATOR_SIGNALS = ["oled", "servo", "speaker"];

export const DEVICE_STATUS: Record<DeviceStatus, { label: string; tone: "ok" | "bad" | "muted" | "warn" }> = {
  online: { label: "在线", tone: "ok" },
  offline: { label: "离线", tone: "bad" },
  unconfigured: { label: "未配置", tone: "muted" },
  never_seen: { label: "从未连上", tone: "warn" },
};

export const SIGNAL_STATUS: Record<string, { label: string; tone: "ok" | "warn" | "bad" | "muted" }> = {
  valid: { label: "正常", tone: "ok" },
  warming_up: { label: "预热中", tone: "warn" },
  crc_error: { label: "校验错误", tone: "bad" },
  sensor_missing: { label: "传感器缺失", tone: "bad" },
  // The camera board is not streaming because nobody is watching: a normal resting state, never stale.
  idle: { label: "空闲，未在取流", tone: "muted" },
  camera_error: { label: "摄像头错误", tone: "bad" },
  stale: { label: "过期", tone: "warn" },
  offline: { label: "离线", tone: "bad" },
  never_seen: { label: "从未连上", tone: "warn" },
  unconfigured: { label: "未配置", tone: "muted" },
  not_connected: { label: "未接入", tone: "muted" },
  ...ACTUATOR_STATUS,
};

export const ORIGIN_LABELS: Record<DataOriginKind, string> = { real: "实测", simulated: "模拟", replay: "回放" };

export const UNCONFIGURED_TEXT = "服务配置里没有这块设备的地址";

/**
 * Wi-Fi strength: one bar plus one for each threshold reached (dBm). 「强」 from -60, 「中」 from -70, 「弱」 below.
 */
export const RSSI_BAR_THRESHOLDS = [-70, -60, -50];
export const RSSI_STRONG = -60;
export const RSSI_MEDIUM = -70;
export const RSSI_TITLE = `四格：-50 dBm 及以上 4 格，-60 起 3 格，-70 起 2 格，更低 1 格。强：≥ ${RSSI_STRONG} dBm；中：${RSSI_MEDIUM} 到 ${RSSI_STRONG - 1} dBm；弱：< ${RSSI_MEDIUM} dBm`;

// ---------------------------------------------------------------------------------------------------------------
// Adapter

type Obj = Record<string, unknown>;
const obj = (value: unknown): Obj => (value && typeof value === "object" && !Array.isArray(value) ? value as Obj : {});
const num = (value: unknown): number | null => (typeof value === "number" && Number.isFinite(value) ? value : null);
const str = (value: unknown): string | null => (typeof value === "string" && value !== "" ? value : null);

function address(host: string | null, port: number | null): string | null {
  if (!host) return null;
  const bracketed = host.includes(":") && !host.startsWith("[") ? `[${host}]` : host;
  return port === null ? host : `${bracketed}:${port}`;
}

export function adaptDevice(raw: unknown): Device | null {
  const body = obj(raw);
  const id = str(body.device_id);
  if (!id) return null;
  const kind = str(body.kind);
  return {
    id,
    name: str(body.name) ?? id,
    model: str(body.model),
    host: kind ? kind === "host" : id === HOST_DEVICE,
    known: DEVICE_ORDER.includes(id),
    status: str(body.status) ?? "unknown",
    address: address(str(body.host), num(body.port)),
    lastSeenMs: num(body.last_seen_ms),
    offlineSinceMs: num(body.offline_since_ms),
    failures: num(body.consecutive_failures),
    attempts: num(body.attempts),
    lastError: str(body.last_error),
    lastErrorMs: num(body.last_error_ms),
    hint: str(body.hint),
    firmware: str(body.firmware_version),
    uptimeS: num(body.uptime_s),
    rssiDbm: num(body.rssi_dbm),
    freeHeapBytes: num(body.free_heap_bytes),
    wifiReconnects: num(body.wifi_reconnects),
    offlineIntervals: Array.isArray(body.offline_intervals) ? intervals(body.offline_intervals) : null,
    camera: adaptCamera(body.camera),
    raw,
  };
}

function intervals(list: unknown[]): Interval[] {
  return list.flatMap((item) => {
    const row = obj(item);
    const from = num(row.from_ms);
    const to = num(row.to_ms);
    return from === null ? [] : [{ from, to }];
  });
}

/** Sorted, with overlapping or touching intervals joined; an open interval (to null) runs to `now`. */
export function mergeIntervals(list: Interval[], now: number): { from: number; to: number }[] {
  const closed = list
    .map((gap) => ({ from: gap.from, to: gap.to ?? now }))
    .filter((gap) => gap.to > gap.from)
    .sort((a, b) => a.from - b.from);
  const merged: { from: number; to: number }[] = [];
  for (const gap of closed) {
    const last = merged[merged.length - 1];
    if (last && gap.from <= last.to) last.to = Math.max(last.to, gap.to);
    else merged.push({ ...gap });
  }
  return merged;
}

const ACTIVITY_LABELS: Record<string, string> = { engaged: "投入", pause: "停顿", away: "离座", unknown: "未知" };

/** Summary for a signal without a number: a string as-is; an object with frame size, rate or activity in words. */
export function summaryText(value: unknown): string | null {
  if (typeof value === "string") return value || null;
  const body = obj(value);
  const parts: string[] = [];
  const width = num(body.width);
  const height = num(body.height);
  if (width !== null && height !== null) parts.push(`${width}×${height}`);
  const fps = num(body.fps);
  if (fps !== null) parts.push(`${Number(fps.toFixed(1))} fps`);
  const activity = str(body.activity);
  if (activity) parts.push(`活动 ${own(ACTIVITY_LABELS, activity) ?? activity}`);
  const seconds = num(body.state_duration_seconds);
  if (activity && seconds !== null) parts.push(`持续 ${Math.round(seconds)} 秒`);
  return parts.length ? parts.join(" · ") : null;
}

function origin(value: unknown): DataOriginKind | null {
  return value === "real" || value === "simulated" || value === "replay" ? value : null;
}

/** One signal. While its device is not online the current value is dropped; the last one stays as 「上次」. */
export function adaptSignal(raw: unknown, device: Device | undefined): Signal | null {
  const body = obj(raw);
  const id = str(body.signal_id);
  const deviceId = str(body.device_id) ?? (id ? own(KNOWN_SIGNALS, id)?.deviceId : null) ?? null;
  if (!id || !deviceId) return null;
  const known = own(KNOWN_SIGNALS, id);
  const placeholder = body.placeholder === true || (body.placeholder === undefined && !!known?.placeholder);
  const actuator = !placeholder && ACTUATOR_SIGNALS.includes(id) ? adaptActuatorSummary(body.summary) : null;
  const staleS = num(body.stale_after_s);
  let value = num(body.value);
  let summary = summaryText(body.summary);
  let tsMs = num(body.ts_ms);
  let lastValue = num(body.last_value);
  let lastTsMs = num(body.last_ts_ms);
  // A signal of a device the answer does not describe is shown as sent.
  const online = device ? device.status === "online" : true;
  if (!online || placeholder) {
    // Never present an old reading as current: move it to 「上次」 unless the service already gave one.
    if (lastValue === null && value !== null) {
      lastValue = value;
      lastTsMs = lastTsMs ?? tsMs;
    }
    value = null;
    summary = null;
    tsMs = null;
  }
  return {
    key: `${deviceId}/${id}`,
    id,
    deviceId,
    name: str(body.name) ?? known?.name ?? id,
    unit: str(body.unit) ?? known?.unit ?? null,
    digits: known?.digits ?? 2,
    value,
    summary,
    tsMs,
    status: placeholder ? null : str(body.status),
    // Outputs can only be driven by the real board; without data_origin they count as 「实测」.
    origin: placeholder ? null : origin(body.data_origin) ?? (actuator ? "real" : null),
    staleAfterMs: staleS !== null && staleS > 0 ? staleS * 1000 : own(DEFAULT_STALE_MS, id) ?? FALLBACK_STALE_MS,
    placeholder,
    lastValue: placeholder ? null : lastValue,
    lastTsMs: placeholder ? null : lastTsMs,
    source: str(body.source),
    actuator,
    raw,
  };
}

const rank = (order: string[], id: string) => {
  const index = order.indexOf(id);
  return index === -1 ? order.length : index;
};

export function sortDevices(devices: Device[]): Device[] {
  return [...devices].sort((a, b) => rank(DEVICE_ORDER, a.id) - rank(DEVICE_ORDER, b.id) || a.id.localeCompare(b.id));
}

export function sortSignals(signals: Signal[]): Signal[] {
  return [...signals].sort((a, b) =>
    Number(a.placeholder) - Number(b.placeholder)
    || rank(SIGNAL_ORDER, a.id) - rank(SIGNAL_ORDER, b.id)
    || rank(DEVICE_ORDER, a.deviceId) - rank(DEVICE_ORDER, b.deviceId)
    || a.key.localeCompare(b.key));
}

/**
 * Fallback only: the service returns the four not-yet-wired rows itself. They are added here just when the main
 * board is listed without them (an older service), keyed by device + signal so they never duplicate.
 */
function placeholderRows(present: Set<string>, devices: Map<string, Device>): Signal[] {
  return Object.entries(KNOWN_SIGNALS)
    .filter(([id, known]) => known.placeholder && !present.has(`${known.deviceId}/${id}`) && devices.has(known.deviceId))
    .map(([id, known]) => adaptSignal({ signal_id: id, device_id: known.deviceId, placeholder: true }, devices.get(known.deviceId))!)
    .filter(Boolean);
}

/** GET /dashboard/devices → page model. Unknown fields are ignored; bad entries are dropped. */
export function adaptDevices(raw: unknown): DevicesModel {
  const body = obj(raw);
  const devices = (Array.isArray(body.devices) ? body.devices : []).map(adaptDevice).filter((d): d is Device => !!d);
  const byId = new Map(devices.map((device) => [device.id, device]));
  const signals = (Array.isArray(body.signals) ? body.signals : [])
    .map((item) => adaptSignal(item, byId.get(str(obj(item).device_id) ?? "")))
    .filter((s): s is Signal => !!s);
  const present = new Set(signals.map((signal) => signal.key));
  return {
    asOfSeq: num(body.as_of_seq) ?? 0,
    devices: sortDevices(devices),
    signals: sortSignals([...signals, ...placeholderRows(present, byId)]),
  };
}

export interface DeviceUpdate {
  seq: number;
  device: Device;
  /** Signals of this device; null when the event does not carry them (the current ones are kept). */
  signals: Signal[] | null;
}

/** device_status stream event → update of one device. `data` is { device, signals? }. */
export function adaptDeviceEvent(seq: number, data: unknown): DeviceUpdate | null {
  const body = obj(data);
  const device = adaptDevice(body.device ?? body);
  if (!device) return null;
  const signals = Array.isArray(body.signals)
    ? body.signals.map((item) => adaptSignal({ device_id: device.id, ...obj(item) }, device)).filter((s): s is Signal => !!s)
    : null;
  return { seq, device, signals };
}

// ---------------------------------------------------------------------------------------------------------------
// Ordering: the higher seq wins, per device

export interface DeviceState {
  /** Per device: the model and the seq it was current at. */
  entries: Record<string, { device: Device; signals: Signal[]; seq: number }>;
  /** Offline intervals seen while the page was open (from offline_since_ms and the change back to online). */
  offline: Record<string, { from: number; to: number | null }[]>;
}

export const emptyDeviceState = (): DeviceState => ({ entries: {}, offline: {} });

function noteOffline(offline: DeviceState["offline"], device: Device, at: number): DeviceState["offline"] {
  const list = offline[device.id] ?? [];
  const open = list.length && list[list.length - 1].to === null ? list[list.length - 1] : null;
  if (device.status === "offline") {
    const from = device.offlineSinceMs ?? at;
    if (open) return open.from === from ? offline : { ...offline, [device.id]: [...list.slice(0, -1), { from: Math.min(open.from, from), to: null }] };
    return { ...offline, [device.id]: [...list, { from, to: null }] };
  }
  if (open) return { ...offline, [device.id]: [...list.slice(0, -1), { from: open.from, to: device.lastSeenMs ?? at }] };
  return offline;
}

/** A GET answer applies to each device whose current data is not newer than its as_of_seq. */
export function applySnapshot(state: DeviceState, model: DevicesModel, now: number): DeviceState {
  const entries = { ...state.entries };
  let offline = state.offline;
  for (const device of model.devices) {
    const current = entries[device.id];
    if (current && current.seq > model.asOfSeq) continue;
    entries[device.id] = { device, signals: model.signals.filter((s) => s.deviceId === device.id), seq: model.asOfSeq };
    offline = noteOffline(offline, device, now);
  }
  // Signals of devices the answer does not list (unknown device ids) are kept under their own id.
  const orphans = model.signals.filter((s) => !model.devices.some((d) => d.id === s.deviceId));
  for (const signal of orphans) {
    const current = entries[signal.deviceId];
    if (current && current.seq > model.asOfSeq) continue;
    const device = current?.device ?? adaptDevice({ device_id: signal.deviceId, status: "unknown" })!;
    const others = (current?.signals ?? []).filter((s) => s.key !== signal.key);
    entries[signal.deviceId] = { device, signals: [...others, signal], seq: model.asOfSeq };
  }
  return { entries, offline };
}

/** A stream event applies only if it is newer than what the page has for that device. */
export function applyUpdate(state: DeviceState, update: DeviceUpdate, now: number): DeviceState {
  const current = state.entries[update.device.id];
  if (current && current.seq >= update.seq) return state;
  const signals = update.signals
    ?? (current?.signals ?? []).map((signal) => adaptSignal(signal.raw, update.device) ?? signal);
  return {
    entries: { ...state.entries, [update.device.id]: { device: update.device, signals, seq: update.seq } },
    offline: noteOffline(state.offline, update.device, now),
  };
}

export function devicesOf(state: DeviceState): Device[] {
  return sortDevices(Object.values(state.entries).map((entry) => entry.device));
}

export function signalsOf(state: DeviceState): Signal[] {
  const devices = new Map(Object.values(state.entries).map((entry) => [entry.device.id, entry.device]));
  const signals = Object.values(state.entries).flatMap((entry) => entry.signals);
  const present = new Set(signals.map((signal) => signal.key));
  return sortSignals([...signals, ...placeholderRows(present, devices)]);
}

// ---------------------------------------------------------------------------------------------------------------
// Derived values

export function deviceStatusInfo(status: string) {
  return own(DEVICE_STATUS, status as DeviceStatus) ?? { label: status, tone: "muted" as const };
}

export function offlineCount(devices: Device[]): number {
  return devices.filter((device) => device.status === "offline").length;
}

/** Age of the current sample; null when there is none (offline, placeholder, never sampled). */
export function signalAge(signal: Signal, now: number): number | null {
  if (signal.placeholder || signal.actuator || signal.tsMs === null) return null;
  return Math.max(0, now - signal.tsMs);
}

export function isStale(signal: Signal, now: number): boolean {
  if (signal.status === "idle" || signal.actuator) return false;
  const age = signalAge(signal, now);
  return age !== null && age > signal.staleAfterMs;
}

export type RowState = "placeholder" | "offline" | "no_data" | "ok" | "idle" | "busy" | "abnormal";

/** What the row shows, given its device. */
export function rowState(signal: Signal, device: Device | undefined): RowState {
  if (signal.placeholder) return "placeholder";
  if (device && device.status !== "online") return "offline";
  if (signal.actuator) {
    // ready / busy are normal; error and not_initialized need attention; unavailable follows the board.
    if (signal.status === "unavailable") return "offline";
    if (signal.status === "error" || signal.status === "not_initialized") return "abnormal";
    if (signal.status === "busy") return "busy";
    return "ok";
  }
  if (signal.status === "idle") return "idle";
  if (signal.status !== null && signal.status !== "valid") return "abnormal";
  if (signal.value === null && signal.summary === null && signal.tsMs === null) return "no_data";
  return "ok";
}

/** 「只看异常」: a non-normal status, stale, or no current data from a device that is not online. */
export function isAbnormal(signal: Signal, device: Device | undefined, now: number): boolean {
  const state = rowState(signal, device);
  if (state === "placeholder") return false;
  if (state === "offline" || state === "abnormal") return true;
  return isStale(signal, now);
}

export interface SignalFilter { device: string | null; abnormal: boolean }

export function filterSignals(signals: Signal[], devices: Device[], filter: SignalFilter, now: number): Signal[] {
  const byId = new Map(devices.map((device) => [device.id, device]));
  return signals.filter((signal) =>
    (filter.device === null || signal.deviceId === filter.device)
    && (!filter.abnormal || isAbnormal(signal, byId.get(signal.deviceId), now)));
}

export function rssiLevel(dbm: number): { bars: number; label: "强" | "中" | "弱" } {
  const bars = 1 + RSSI_BAR_THRESHOLDS.filter((threshold) => dbm >= threshold).length;
  return { bars, label: dbm >= RSSI_STRONG ? "强" : dbm >= RSSI_MEDIUM ? "中" : "弱" };
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(2)} MB`;
}

export function formatValue(value: number, digits: number): string {
  return value.toFixed(digits);
}

/**
 * Where the environment readings currently come from. With a simulated environment the service attaches the three
 * readings to `local` (data_origin simulated) and keeps `main`'s own rows and status; otherwise they are `main`'s.
 */
export interface EnvironmentSource {
  deviceId: string;
  device: Device | null;
  origin: DataOriginKind | null;
  /** The main board, reported separately so a simulated source never hides that the board is not online. */
  main: Device | null;
}

export function environmentSource(state: DeviceState): EnvironmentSource {
  const main = state.entries.main?.device ?? null;
  const local = state.entries.local;
  const simulated = local?.signals.find((signal) => ENVIRONMENT_SIGNALS.includes(signal.id));
  if (simulated) return { deviceId: "local", device: local.device, origin: simulated.origin, main };
  const real = state.entries.main?.signals.find((signal) => ENVIRONMENT_SIGNALS.includes(signal.id));
  return { deviceId: "main", device: main, origin: real?.origin ?? (main ? "real" : null), main };
}

/**
 * Which device or signal a /health source belongs to. Uses the signal's `source` field (the /health source name);
 * otherwise environment sources point at the CO₂ row of the device in use and personal sources at the perception
 * snapshot.
 */
export function focusForSource(name: string, slot: string | null, signals: Signal[], envDevice = "main"): string | null {
  const match = signals.find((signal) => signal.source === name);
  if (match) return `signal:${match.key}`;
  if (slot === "environment") return `signal:${envDevice}/co2_ppm`;
  if (slot === "personal") return "signal:local/perception_snapshot";
  return null;
}

/**
 * Offline intervals of a device for the chart, merged. The service's offline_intervals are authoritative (they
 * include outages from before the page opened); only without that field the page falls back to offline_since_ms
 * and the changes it observed itself. Open intervals end at `now`.
 */
export function offlineGaps(state: DeviceState, deviceId: string, now: number): { from: number; to: number }[] {
  const fromService = state.entries[deviceId]?.device.offlineIntervals;
  return mergeIntervals(fromService ?? state.offline[deviceId] ?? [], now);
}

// ---------------------------------------------------------------------------------------------------------------
// Polling of GET /dashboard/devices while the devices page is open

/** One cadence: every 5 s while the page is open (also after a failure); every 30 s while the endpoint is missing. */
export const DEVICES_POLL_MS = 5_000;
export const DEVICES_MISSING_POLL_MS = 30_000;

export function devicesPollMs(phase: string): number {
  return phase === "missing" ? DEVICES_MISSING_POLL_MS : DEVICES_POLL_MS;
}

// ---------------------------------------------------------------------------------------------------------------
// /health sources joined with device state

export type SourceDeviceState = { deviceId: string; name: string; status: string } | null;

/**
 * The device behind a /health source: the device of the signal whose `source` is that name. A source whose device
 * is not online is reported as such (「离线」 / 「从未连上」…), whatever its last_received_ms says.
 */
export function sourceDevice(name: string, signals: Signal[], devices: Device[]): SourceDeviceState {
  const signal = signals.find((item) => item.source === name);
  if (!signal) return null;
  const device = devices.find((item) => item.id === signal.deviceId);
  return device ? { deviceId: device.id, name: device.name, status: device.status } : null;
}
