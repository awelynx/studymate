import type { InputEvent, StreamEvent } from "../api/types";

export interface Reading {
  id: string;
  ts: number;
  co2: number | null;
  temperature: number | null;
  humidity: number | null;
  /** data_origin of the reading (or of the environment slot for stream readings); null when unknown. */
  origin?: "real" | "simulated" | null;
}

export type WindowKind = "10m" | "1h" | "session";

export const WINDOWS: { kind: WindowKind; label: string }[] = [
  { kind: "10m", label: "10 分钟" },
  { kind: "1h", label: "1 小时" },
  { kind: "session", label: "本段" },
];

const originOf = (value: unknown) => (value === "real" || value === "simulated" ? value : null);

/** Readings of one environment source: the main board's real readings, or the simulated ones attached to local. */
export function readingsFor(readings: Reading[], origin: "real" | "simulated" | null): Reading[] {
  if (origin === null) return readings;
  return readings.filter((reading) => !reading.origin || reading.origin === origin);
}

const num = (value: unknown) => (typeof value === "number" && Number.isFinite(value) ? value : null);

/** Valid environment readings carried by `state` stream events, keyed by environment_event_id. */
export function readingFrom(event: StreamEvent): Reading | null {
  if (event.kind !== "state") return null;
  const state = event.data.state as Record<string, unknown> | undefined;
  if (!state || state.environment_available !== true) return null;
  const id = state.environment_event_id;
  const ts = num(state.environment_ts_ms);
  if (typeof id !== "string" || ts === null) return null;
  const slots = event.data.slots as Record<string, { data_origin?: unknown }> | undefined;
  return {
    id, ts, origin: originOf(slots?.environment?.data_origin),
    co2: num(state.co2_ppm),
    temperature: num(state.temperature_c),
    humidity: num(state.humidity_pct),
  };
}

/** A valid EnvReading row from GET /events/environment; the id matches the state's environment_event_id. */
export function readingFromInput(event: InputEvent): Reading | null {
  if (event.type !== "EnvReading" || event.payload.status !== "valid") return null;
  return {
    id: event.event_id, ts: event.ts_ms, origin: originOf(event.data_origin),
    co2: num(event.payload.co2_ppm),
    temperature: num(event.payload.temperature_c),
    humidity: num(event.payload.humidity_pct),
  };
}

export function addReadings(current: Reading[], events: StreamEvent[], keepMs: number, now: number): Reading[] {
  return mergeReadings(current, events.map(readingFrom), keepMs, now);
}

/** Adds readings not seen yet (by id), drops those older than keepMs and keeps time order. */
export function mergeReadings(current: Reading[], incoming: (Reading | null)[], keepMs: number, now: number): Reading[] {
  const known = new Set(current.map((reading) => reading.id));
  const additions: Reading[] = [];
  for (const reading of incoming) {
    if (reading && !known.has(reading.id)) {
      known.add(reading.id);
      additions.push(reading);
    }
  }
  if (!additions.length) return current;
  return current.concat(additions).filter((reading) => reading.ts >= now - keepMs).sort((a, b) => a.ts - b.ts);
}

/**
 * Time range shown for a window. "session" starts at the current session start; it is null when no session
 * is running, and the chart shows an explanation instead.
 */
export function windowRange(kind: WindowKind, now: number, sessionStart: number | null): [number, number] | null {
  if (kind === "10m") return [now - 10 * 60_000, now];
  if (kind === "1h") return [now - 60 * 60_000, now];
  if (sessionStart === null) return null;
  return [Math.min(sessionStart, now - 60_000), now];
}

export function inRange(readings: Reading[], range: [number, number]): Reading[] {
  return readings.filter((reading) => reading.ts >= range[0] && reading.ts <= range[1]);
}

export interface CurrentEnvironment {
  co2: number | null;
  temperature: number | null;
  humidity: number | null;
  /** Why there is no current reading: the device is offline or otherwise not connected, or the state has none. */
  missing: "offline" | "not_connected" | "no_reading" | null;
}

/**
 * The home tiles' values. Only a reading the service marks available, from a device that is online (or not
 * described by the devices endpoint), counts as current. The state may still hold the last values after the device
 * went away; those are never returned here and never turned into 0.
 */
export function currentEnvironment(state: Record<string, unknown>, deviceStatus: string | null): CurrentEnvironment {
  const deviceDown = deviceStatus !== null && deviceStatus !== "online";
  const available = state.environment_available === true && !deviceDown;
  const pick = (value: unknown) => (available ? num(value) : null);
  return {
    co2: pick(state.co2_ppm),
    temperature: pick(state.temperature_c),
    humidity: pick(state.humidity_pct),
    missing: available ? null : deviceDown ? (deviceStatus === "offline" ? "offline" : "not_connected") : "no_reading",
  };
}
