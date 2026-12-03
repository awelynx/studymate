import { useStore } from "../store";
import { devicesOf, signalsOf, sourceDevice } from "../lib/devices";
import { sourceRows, type SourceRow } from "../lib/sources";

/**
 * /health sources with the state of the device behind each one, from the same device state the devices page and
 * the 「设备」 tab use, so all of them say the same thing at any moment.
 */
export function useSourceRows(now: number): SourceRow[] | null {
  const { health, devices } = useStore();
  const h = health.value;
  if (!h) return null;
  const list = devicesOf(devices.state);
  const signals = signalsOf(devices.state);
  return sourceRows(h, now, (name) => sourceDevice(name, signals, list));
}
