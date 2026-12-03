/**
 * The main board's ADXL345 in 「传感器汇总」: GET /dashboard/accelerometer (docs/dashboard-service-contract.md
 * 「设备页三轴加速度」). Live only: read about once a second while the main board is online and the row is in the
 * viewport, never recorded. Pure functions; the row itself is sections/Accelerometer.tsx.
 */

export const MOTION_POLL_MS = 1_000;

export type Axes = [number, number, number];

export interface MotionReading {
  status: "valid" | "warming_up" | "unavailable";
  /** X, Y, Z in g, gravity included; only when valid. */
  axes: Axes | null;
  /** When the board read the sample: ms since the board started (`device_ms`); null when not valid or old firmware. */
  deviceMs: number | null;
  /** The same moment as Unix ms (`ts_ms`, the service's receive time less the sample's age); null as above. */
  sampleMs: number | null;
  /** `data_origin` as sent (the contract fixes it to 「real」); null when the service does not send it. */
  origin: string | null;
}

const wholeMs = (value: unknown): number | null =>
  typeof value === "number" && Number.isInteger(value) && value >= 0 ? value : null;

export function adaptMotion(raw: unknown): MotionReading | null {
  if (!raw || typeof raw !== "object") return null;
  const body = raw as Record<string, unknown>;
  const status = body.status;
  if (status !== "valid" && status !== "warming_up" && status !== "unavailable") return null;
  const axes = Array.isArray(body.axes_g) && body.axes_g.length === 3 && body.axes_g.every((v) => typeof v === "number" && Number.isFinite(v))
    ? body.axes_g as Axes : null;
  // The service refuses a valid reading without axes and the other way round; read the same rule here.
  if ((status === "valid") !== (axes !== null)) return null;
  const valid = status === "valid";
  return {
    status, axes,
    deviceMs: valid ? wholeMs(body.device_ms) : null,
    sampleMs: valid ? wholeMs(body.ts_ms) : null,
    origin: typeof body.data_origin === "string" && body.data_origin ? body.data_origin : null,
  };
}

/** 「主板时钟 123.4 秒」: the board's own sample time, seconds since it started. */
export const deviceClockText = (deviceMs: number): string => `主板时钟 ${(deviceMs / 1000).toFixed(1)} 秒`;

export interface OriginMark { text: string; tone: string; title: string }

/**
 * The source mark from `data_origin`: 「实测」 for real, 「模拟」 and 「回放」 in their own colours, an unknown value
 * shown as sent. None without the field: the panel does not assume where a reading came from.
 */
export function originMark(origin: string | null): OriginMark | null {
  if (origin === null) return null;
  if (origin === "real") return { text: "实测", tone: "neutral", title: "data_origin: real，来自真实设备" };
  if (origin === "simulated" || origin === "sim") return { text: "模拟", tone: "sim", title: `data_origin: ${origin}，来自模拟器` };
  if (origin === "replay") return { text: "回放", tone: "replay", title: "data_origin: replay，来自文件回放" };
  return { text: origin, tone: "neutral", title: `data_origin: ${origin}` };
}

/** The magnitude in g; about 1 g at rest whatever the module's orientation. */
export const magnitude = (axes: Axes): number => Math.hypot(...axes);

/** The three cases the row tells apart, plus the reading itself. */
export type MotionPhase = "offline" | "none" | "failed" | "live";

export interface MotionView {
  phase: MotionPhase;
  /** State in words next to the title; never colour alone. */
  label: string;
  tone: "ok" | "muted" | "bad";
  /** Why, when there is no current reading; null while live. */
  reason: string | null;
  axes: Axes | null;
  magnitude: number | null;
}

const FAILURE_TEXT: Record<string, string> = {
  motion_unsupported: "主板固件没有加速度接口",
  motion_unavailable: "连不上主板的加速度接口",
  board_unconfigured: "服务没有主板地址",
};

export interface MotionInput {
  /** The main board's status from the devices endpoint; null when the service lists no main board. */
  mainStatus: string | null;
  reading: MotionReading | null;
  /** The last read's error code (the service's detail, or 「network」); null when it succeeded. */
  error: string | null;
}

export function motionView({ mainStatus, reading, error }: MotionInput): MotionView {
  const none = (reason: string): MotionView => ({ phase: "none", label: "无读数", tone: "muted", reason, axes: null, magnitude: null });
  if (mainStatus === null || mainStatus === "unconfigured") return none("服务没有配置主板");
  if (mainStatus !== "online") {
    return { phase: "offline", label: "主板离线", tone: "bad", reason: "主板在线后自动开始读取", axes: null, magnitude: null };
  }
  if (error) {
    const text = Object.prototype.hasOwnProperty.call(FAILURE_TEXT, error) ? FAILURE_TEXT[error] : "请求没有得到回应";
    return { phase: "failed", label: "读数失败", tone: "bad", reason: `${text}，每秒重试`, axes: null, magnitude: null };
  }
  if (!reading) return none("正在读取…");
  if (reading.status === "warming_up") return none("传感器刚启动，正在预热");
  if (reading.status === "unavailable" || !reading.axes) {
    return { phase: "failed", label: "读数失败", tone: "bad", reason: "主板读不到 ADXL345，每秒重试", axes: null, magnitude: null };
  }
  return { phase: "live", label: "实时", tone: "ok", reason: null, axes: reading.axes, magnitude: magnitude(reading.axes) };
}

/** Two decimals; axes carry a sign of their own width, so the numbers do not shift as they change. */
export function formatG(value: number, signed = true): string {
  const fixed = Math.abs(value).toFixed(2);
  if (!signed) return fixed;
  return `${value < 0 && fixed !== "0.00" ? "−" : "+"}${fixed}`;
}
