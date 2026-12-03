const HEADER_LIMIT = 1024;
const FRAME_LIMIT = 1024 * 1024;

function headerEnd(bytes: Uint8Array): number {
  for (let index = 0; index <= bytes.length - 4; index++) {
    if (bytes[index] === 13 && bytes[index + 1] === 10 && bytes[index + 2] === 13 && bytes[index + 3] === 10) {
      return index;
    }
  }
  return -1;
}

/** XIAO's MJPEG parts each carry a Content-Length; TCP chunks need not align with parts. */
export async function* jpegFrames(body: ReadableStream<Uint8Array>): AsyncGenerator<Uint8Array> {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let pending = new Uint8Array(0);
  let expected = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) return;
      const combined = new Uint8Array(pending.length + value.length);
      combined.set(pending);
      combined.set(value, pending.length);
      pending = combined;

      while (pending.length > 0) {
        if (expected === 0) {
          const end = headerEnd(pending);
          if (end < 0 && pending.length <= HEADER_LIMIT) break;
          if (end < 0 || end > HEADER_LIMIT) throw new Error("camera_invalid_stream");
          const headers = decoder.decode(pending.subarray(0, end));
          const length = /^Content-Length: *(\d+) *\r?$/im.exec(headers);
          expected = Number(length?.[1]);
          if (!Number.isInteger(expected) || expected < 1 || expected > FRAME_LIMIT) {
            throw new Error("camera_invalid_stream");
          }
          pending = pending.slice(end + 4);
        }
        if (pending.length < expected) break;
        const frame = pending.slice(0, expected);
        pending = pending.slice(expected);
        expected = 0;
        yield frame;
      }
    }
  } finally {
    await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
}

/** Nothing drawn for this long after connecting, or since the last frame, counts as 「无信号」: wait on or retry. */
export const NO_SIGNAL_MS = 3_000;
/** Close an open preview after this long without a decoded frame (the service ends the stream at the same mark). */
export const SERVICE_STALL_MS = 8_000;
/** How often GET /dashboard/camera-preview/status is read while the preview is on. */
export const RELAY_POLL_MS = 1_000;

/** No good GET /dashboard/camera-preview/status for this long: 「服务无响应」, and the last cooling or thermal hold is dropped. */
export const RELAY_SILENT_MS = 10_000;
/** One status read gives up after this long, so a hung request still counts toward RELAY_SILENT_MS. */
export const RELAY_READ_TIMEOUT_MS = 3_000;

/**
 * The preview's own states. `connecting`: the request is out. `waiting`: the service answered with a stream but no
 * frame has arrived yet. `playing`: frames are being drawn. `nosignal`: the stream is open but no frame for
 * NO_SIGNAL_MS. `failed`: the request was refused or the stream broke, ended, or exceeded the stall deadline.
 * From the relay's status: `cooling` and `thermal` (the board is cooling down or in thermal hold), `reconnecting`
 * (camera_unavailable with retrying=true: the service keeps reconnecting); in all three the stream stays open, no
 * frames come, and the stall rules wait. `unresponsive`: the status has not been readable for RELAY_SILENT_MS.
 */
export type PreviewPhase =
  | "off" | "connecting" | "waiting" | "playing" | "nosignal" | "failed" | "cooling" | "thermal" | "reconnecting" | "unresponsive";

/**
 * The panel's stall rules for one open stream: 「无信号」 NO_SIGNAL_MS after the last frame (or after the stream
 * opened), then close at SERVICE_STALL_MS. While the relay reports cooling, thermal hold or reconnecting no frames
 * are expected, so both wait; when the hold ends they start again from that moment.
 */
export class StallWatch {
  private warning: ReturnType<typeof setTimeout> | undefined;
  private deadline: ReturnType<typeof setTimeout> | undefined;
  private held = false;
  private open = false;

  constructor(private readonly on: { nosignal: () => void; stall: () => void }) {}

  /** The stream opened, or a frame was drawn: the clocks start over. */
  frame(): void {
    this.open = true;
    this.arm();
  }

  /** The relay's hold started (true) or ended (false). Returns whether an open stream resumed waiting. */
  hold(held: boolean): boolean {
    if (held === this.held) return false;
    this.held = held;
    if (held) { this.clear(); return false; }
    if (!this.open) return false;
    this.arm();
    return true;
  }

  stop(): void {
    this.open = false;
    this.clear();
  }

  private arm(): void {
    this.clear();
    if (this.held) return;
    this.warning = setTimeout(this.on.nosignal, NO_SIGNAL_MS);
    this.deadline = setTimeout(() => { this.stop(); this.on.stall(); }, SERVICE_STALL_MS);
  }

  private clear(): void {
    clearTimeout(this.warning);
    clearTimeout(this.deadline);
  }
}

// ---------------------------------------------------------------------------------------------------------------
// GET /dashboard/camera-preview/status: the shared relay's state (docs/dashboard-service-contract.md)

export type RelayState = "idle" | "connecting" | "streaming" | "cooling" | "thermal_hold" | "camera_unavailable";
const RELAY_STATES = new Set<string>(["idle", "connecting", "streaming", "cooling", "thermal_hold", "camera_unavailable"]);

export interface RelayStatus {
  status: RelayState;
  /** Seconds left of the cooldown; only for cooling and thermal_hold. */
  remainingSeconds: number | null;
  /** Why the camera is unavailable (`reason`, or the older `error` with the same value); null otherwise. */
  reason: string | null;
  /** The service keeps reconnecting. Only camera_unavailable with `retrying: false` is terminal. */
  retrying: boolean | null;
  /**
   * Milliseconds from the response to the next planned reconnect (`next_retry_ms - server_now_ms`, both on the
   * service's clock); null when none is planned or one is under way. Never compared with the browser's own clock.
   */
  retryInMs: number | null;
  /** The scheduled time on the service clock, to detect a new attempt within the same state. */
  nextRetryMs: number | null;
  /** When the current state began, on the service's clock (Unix ms); only used to tell readings apart. */
  sinceMs: number | null;
}

const int = (value: unknown): number | null => (typeof value === "number" && Number.isFinite(value) ? Math.round(value) : null);

export function adaptRelayStatus(raw: unknown): RelayStatus | null {
  if (!raw || typeof raw !== "object") return null;
  const body = raw as Record<string, unknown>;
  if (typeof body.status !== "string" || !RELAY_STATES.has(body.status)) return null;
  const status = body.status as RelayState;
  const held = status === "cooling" || status === "thermal_hold";
  const remaining = int(body.remaining_seconds);
  const reason = typeof body.reason === "string" ? body.reason : typeof body.error === "string" ? body.error : null;
  const nextRetry = int(body.next_retry_ms);
  const serverNow = int(body.server_now_ms);
  return {
    status,
    remainingSeconds: held && remaining !== null ? Math.max(0, remaining) : null,
    reason,
    retrying: typeof body.retrying === "boolean" ? body.retrying : null,
    retryInMs: nextRetry !== null && serverNow !== null ? Math.max(0, nextRetry - serverNow) : null,
    nextRetryMs: nextRetry,
    sinceMs: int(body.since_ms),
  };
}

/**
 * The same reading for display purposes. The scheduled time can move without a change in state or reason.
 * Compare that time rather than the decreasing duration while waiting for the same retry.
 */
export const sameRelayStatus = (a: RelayStatus | null, b: RelayStatus | null): boolean =>
  a === b || (!!a && !!b && a.status === b.status && a.remainingSeconds === b.remainingSeconds && a.reason === b.reason
    && a.retrying === b.retrying && a.sinceMs === b.sinceMs && a.nextRetryMs === b.nextRetryMs
    && (a.retryInMs === null) === (b.retryInMs === null));

/** Whether a camera_unavailable reading is the service giving up: no reconnect planned, retry is the user's. */
export const relayTerminal = (status: RelayStatus | null): boolean =>
  status?.status === "camera_unavailable" && status.retrying === false;

/** Cooling, thermal hold and reconnecting pause the panel's stall rules; null otherwise. All three recover by themselves. */
export function relayHold(status: RelayStatus | null): "cooling" | "thermal" | "reconnecting" | null {
  if (status?.status === "cooling") return "cooling";
  if (status?.status === "thermal_hold") return "thermal";
  if (status?.status === "camera_unavailable" && status.retrying) return "reconnecting";
  return null;
}

/**
 * What the frame shows. While enabled, an unreadable status wins over stream failures and earlier holds. A picture
 * that is still arriving stays visible, with the status shown separately by the caller.
 */
export function displayPhase(local: PreviewPhase, status: RelayStatus | null, silent = false): PreviewPhase {
  if (local === "off") return local;
  if (silent && local !== "playing") return "unresponsive";
  if (local === "failed") return local;
  return relayHold(status) ?? local;
}

/**
 * Why the preview failed. After frames, a stall the panel saw itself is told as seen: the picture stopped. Otherwise
 * a terminal camera_unavailable names the cause whenever it is known (the service's own stall also as 「画面停了」),
 * and before any frame was drawn the relay's reason names the cause (the board refused or could not be reached).
 * 「no_subscribers」 only says the panel left, and is never the cause.
 */
export function failureCode(local: string | null, status: RelayStatus | null, drewFrame: boolean): string | null {
  if (drewFrame && local === "stream_stalled") return local;
  const reason = status?.status === "camera_unavailable" ? status.reason : null;
  if (reason && reason !== "no_subscribers" && relayTerminal(status)) return reason === "camera_stalled" ? "stream_stalled" : reason;
  if (!drewFrame && reason && reason !== "no_subscribers") return reason;
  return local;
}

/**
 * A countdown's end on the local monotonic clock (performance.now). A reading gives the time left as of its
 * response; keep the deadline already counting down unless the new reading is more than a second off, so the number
 * never jumps back on a reading rounded up or one that arrived late.
 */
export function countdownDeadline(previous: number | null, remainingMs: number, now: number): number {
  const next = now + remainingMs;
  return previous !== null && Math.abs(previous - next) <= 1_000 ? previous : next;
}

export const secondsLeft = (deadline: number | null, now: number): number | null =>
  deadline === null ? null : Math.max(0, Math.ceil((deadline - now) / 1000));

/** The time left the frame counts down for a reading: the cooldown while held, the next reconnect while reconnecting. */
export function countdownMs(status: RelayStatus | null): number | null {
  const hold = relayHold(status);
  if (!status || !hold) return null;
  if (hold === "reconnecting") return status.retryInMs;
  return status.remainingSeconds === null ? null : status.remainingSeconds * 1000;
}

/**
 * Tracks the last good status read on a monotonic clock; `silent` once RELAY_SILENT_MS pass without one (counted
 * from when polling started, so a service that never answers is caught too).
 */
export class RelayWatch {
  private lastGood: number;
  constructor(start: number) { this.lastGood = start; }
  good(now: number): void { this.lastGood = now; }
  silent(now: number): boolean { return now - this.lastGood >= RELAY_SILENT_MS; }
}

const FAILURE_TEXT: Record<string, string> = {
  stream_busy: "摄像头板正被服务以外的程序取流。关掉那一处后再重试。",
  cooling: "摄像头正在冷却，稍后再重试。",
  temperature_unavailable: "摄像头板暂时读不到芯片温度，出于保护没有开始采集。",
  camera_start_failed: "摄像头板没能启动相机。",
  camera_frame_failed: "摄像头板没能采集图像。",
  camera_invalid_stream: "收到的视频流格式不对。",
  camera_unavailable: "连不上摄像头板的视频接口。",
  camera_unconfigured: "服务没有配置摄像头板的地址。",
  camera_unauthorized: "摄像头板拒绝了服务的访问，需要检查服务里摄像头板的口令。",
  camera_invalid_url: "服务里摄像头板的地址格式不对。",
  stream_stalled: `画面停了 ${SERVICE_STALL_MS / 1000} 秒，已断开。`,
  network: "请求没有得到回应，服务可能没有运行。",
};

/**
 * The cause in front of 「服务在自动重连」: the same as the failure text except where that text tells the reader to
 * act; while the service retries by itself, the follow-up belongs to the reconnect sentence.
 */
const RECONNECT_CAUSE: Record<string, string> = {
  stream_busy: "摄像头板正被其他程序取流。",
};

export function reconnectCause(code: string | null): string {
  if (code && Object.prototype.hasOwnProperty.call(RECONNECT_CAUSE, code)) return RECONNECT_CAUSE[code];
  if (code && Object.prototype.hasOwnProperty.call(FAILURE_TEXT, code)) return FAILURE_TEXT[code];
  return "和摄像头板的连接断了。";
}

export function failureText(code: string | null): string {
  if (code && Object.prototype.hasOwnProperty.call(FAILURE_TEXT, code)) return FAILURE_TEXT[code];
  return "预览中断。";
}

export interface PreviewView {
  /** Short state in words, next to the switch; never colour alone. */
  label: string;
  tone: "ok" | "warn" | "bad" | "muted";
  /** Bold first line inside the frame, or null. */
  heading: string | null;
  /** Longer line inside the frame, or null when the picture is showing. */
  detail: string | null;
  retry: boolean;
  spinner: boolean;
}

/** `left`: whole seconds still to go of the relay's cooldown (cooling, thermal) or until its next reconnect. */
export function previewView(phase: PreviewPhase, code: string | null, online: boolean, left: number | null = null): PreviewView {
  switch (phase) {
    case "off":
      return online
        ? { label: "未开启", tone: "muted", heading: null, detail: "预览默认关闭，开启后由服务转发摄像头板的画面。", retry: false, spinner: false }
        : { label: "摄像头板不在线", tone: "muted", heading: null, detail: "摄像头板在线后才能开启预览。", retry: false, spinner: false };
    case "connecting":
      return { label: "连接中", tone: "muted", heading: null, detail: "正在连接摄像头板…", retry: false, spinner: true };
    case "waiting":
      return { label: "连接中", tone: "muted", heading: null, detail: "已连上，等待画面…", retry: false, spinner: true };
    case "playing":
      return { label: "直播中", tone: "ok", heading: null, detail: null, retry: false, spinner: false };
    case "nosignal":
      return {
        label: "无信号", tone: "warn", heading: "无信号",
        detail: `连接还在，${NO_SIGNAL_MS / 1000} 秒没有新画面。可以继续等，停满 ${SERVICE_STALL_MS / 1000} 秒会断开。`,
        retry: true, spinner: false,
      };
    case "cooling":
      return left
        ? { label: "冷却中", tone: "warn", heading: "摄像头板冷却中", detail: `${left} 秒后自动恢复画面，不用重试。`, retry: false, spinner: false }
        : { label: "冷却中", tone: "warn", heading: "摄像头板冷却中", detail: "冷却结束，正在恢复画面…", retry: false, spinner: true };
    case "thermal":
      return left
        ? {
          label: "过热保护", tone: "warn", heading: "过热保护",
          detail: `芯片温度过高，已暂停采集。至少还要 ${left} 秒，之后芯片降到安全温度就自动恢复，不用重试。`, retry: false, spinner: false,
        }
        : { label: "过热保护", tone: "warn", heading: "过热保护", detail: "正在等芯片降温，降到安全温度后自动恢复，不用重试。", retry: false, spinner: false };
    case "reconnecting": {
      const cause = reconnectCause(code);
      return left
        ? { label: "重连中", tone: "warn", heading: "重连中", detail: `${cause}服务在自动重连，${left} 秒后重试，不用手动重试。`, retry: false, spinner: false }
        : { label: "重连中", tone: "warn", heading: "重连中", detail: `${cause}服务正在重新连接，不用手动重试。`, retry: false, spinner: true };
    }
    case "unresponsive":
      return {
        label: "服务无响应", tone: "bad", heading: "服务无响应",
        detail: `${RELAY_SILENT_MS / 1000} 秒没有取到预览状态，服务可能已停止或卡住。服务恢复后这里会自动更新。`, retry: false, spinner: false,
      };
    case "failed":
      return { label: "连接失败", tone: "bad", heading: "连接失败", detail: failureText(code), retry: true, spinner: false };
  }
}
