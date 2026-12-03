import type { DataOrigin, Health, SourceKind } from "../api/types";

/** The device behind a source, when the devices endpoint says which one it is. */
export interface SourceDevice { deviceId: string; name: string; status: string }

export interface SourceRow {
  name: string;
  slot: string | null;
  sourceType: SourceKind | null;
  dataOrigin: DataOrigin | null;
  lastReceived: number;
  invalid: number;
  /** null when the source has no slot (e.g. session commands); such sources are not judged stale. */
  thresholdMs: number | null;
  stale: boolean;
  simulated: boolean;
  device: SourceDevice | null;
  /** The source's device is known and not online: never counted as 「正常」, whatever last_received_ms says. */
  deviceDown: boolean;
}

export interface SourceCounts { ok: number; stale: number; down: number; unknown: number }

/** One count for the status bar, the popover and the source table, so they always agree with the devices page. */
export function sourceCounts(rows: SourceRow[]): SourceCounts {
  return {
    ok: rows.filter((r) => r.thresholdMs !== null && !r.stale && !r.deviceDown).length,
    stale: rows.filter((r) => r.stale && !r.deviceDown).length,
    down: rows.filter((r) => r.deviceDown).length,
    unknown: rows.filter((r) => r.thresholdMs === null && !r.deviceDown).length,
  };
}

/**
 * One row per source from /health. Slot, source type and data_origin come from the service; the staleness
 * threshold is signal_seconds for the personal slot and valid_seconds for the environment slot.
 */
export function sourceRows(
  health: Health, now: number, deviceOf: (name: string) => SourceDevice | null = () => null,
): SourceRow[] {
  const thresholds: Record<string, number | undefined> = {
    personal: health.signal_seconds, environment: health.valid_seconds,
  };
  return Object.entries(health.sources)
    .map(([name, source]) => {
      const slot = source.slot ?? null;
      const seconds = slot ? thresholds[slot] : undefined;
      const thresholdMs = typeof seconds === "number" ? seconds * 1000 : null;
      const sourceType = source.source_type ?? null;
      const dataOrigin = source.data_origin ?? null;
      const device = deviceOf(name);
      const deviceDown = device !== null && device.status !== "online";
      return {
        name, slot, sourceType, dataOrigin,
        lastReceived: source.last_received_ms,
        invalid: source.invalid_count,
        thresholdMs,
        stale: !deviceDown && thresholdMs !== null && now - source.last_received_ms > thresholdMs,
        simulated: sourceType === "simulated" || dataOrigin === "simulated",
        device,
        deviceDown,
      };
    })
    .sort((a, b) => (a.slot ?? "z").localeCompare(b.slot ?? "z") || a.name.localeCompare(b.name));
}
