import { useEffect, useMemo, useRef, useState } from "react";
import { useNow, useStore } from "../store";
import { Panel } from "../components/ui";
import {
  RELAY_POLL_MS, RELAY_READ_TIMEOUT_MS, RelayWatch, StallWatch, adaptRelayStatus, countdownDeadline, countdownMs, displayPhase,
  failureCode, jpegFrames, previewView, relayHold, relayTerminal, sameRelayStatus, secondsLeft, type PreviewPhase, type RelayStatus,
} from "../lib/cameraPreview";
import { devicesOf, type Device } from "../lib/devices";
import { sharedValue, useShared } from "../lib/route";

/** On or off survives the narrow layout switch, which remounts this block. Off when the page loads. */
const previewOn = sharedValue(false);

async function readRelayStatus(signal: AbortSignal): Promise<RelayStatus | null> {
  const response = await fetch("/dashboard/camera-preview/status", { cache: "no-store", signal });
  return response.ok ? adaptRelayStatus(await response.json()) : null;
}

/**
 * GET /dashboard/camera-preview/status once a second while `active`. A lost poll keeps the last good reading, so the
 * frame does not flip between states; RELAY_SILENT_MS without a good one is `silent` and drops that reading, so an
 * old cooling or thermal hold is not shown for a service that no longer answers. Reading it never starts the camera.
 */
function useRelayStatus(active: boolean, stopOnTerminal: React.MutableRefObject<((status: RelayStatus) => void) | null>):
  { status: RelayStatus | null; silent: boolean } {
  const [status, setStatus] = useState<RelayStatus | null>(null);
  const [silent, setSilent] = useState(false);
  useEffect(() => {
    setSilent(false);
    if (!active) { setStatus(null); return; }
    const controller = new AbortController();
    const health = new RelayWatch(performance.now());
    let timer = 0;
    const check = () => {
      if (!health.silent(performance.now())) return;
      setSilent(true);
      setStatus(null);
    };
    const watchdog = window.setInterval(check, 500);
    const poll = async () => {
      // Only a poll started with this stream already open can terminate it. A prior poll may describe an old attempt.
      const stop = stopOnTerminal.current;
      const attempt = new AbortController();
      const abort = () => attempt.abort();
      controller.signal.addEventListener("abort", abort);
      const timeout = window.setTimeout(abort, RELAY_READ_TIMEOUT_MS);
      try {
        const next = await readRelayStatus(attempt.signal);
        if (next && !controller.signal.aborted) {
          health.good(performance.now());
          setSilent(false);
          setStatus((current) => (sameRelayStatus(current, next) ? current : next));
          if (stop && stop === stopOnTerminal.current && relayTerminal(next) && next.reason !== "no_subscribers") stop(next);
        }
      } catch {
        // Keep the last reading until RELAY_SILENT_MS; the stream's own stall rules still apply.
      } finally {
        window.clearTimeout(timeout);
        controller.signal.removeEventListener("abort", abort);
      }
      if (!controller.signal.aborted) {
        check();
        timer = window.setTimeout(poll, RELAY_POLL_MS);
      }
    };
    void poll();
    return () => { controller.abort(); window.clearTimeout(timer); window.clearInterval(watchdog); };
  }, [active, stopOnTerminal]);
  return { status, silent };
}

/**
 * The camera board's picture (GET /dashboard/camera-preview, MJPEG), drawn on a canvas. Off by default; the picture
 * has no sound. The service relays one connection to the board, shared with perception when perception uses the
 * camera board, so both show the same picture. Cooling, thermal hold and reconnecting come from the relay's status and
 * pause the panel's 3 s / 8 s stall rules; only a terminal camera_unavailable (retrying=false) offers 「重试」. `inline` puts it at the top of 「视频和感知」; the panel form is only used beside
 * the narrow summary strip.
 */
export function CameraPreview({ camera, inline = false }: { camera: Device | undefined; inline?: boolean }) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const [enabled, setEnabled] = useShared(previewOn);
  const [attempt, setAttempt] = useState(0);
  const [phase, setPhase] = useState<PreviewPhase>("off");
  const [code, setCode] = useState<string | null>(null);
  const stopOnTerminal = useRef<((status: RelayStatus) => void) | null>(null);
  const { status: relay, silent } = useRelayStatus(
    enabled || (camera !== undefined && camera.status !== "unconfigured"), stopOnTerminal,
  );
  const online = camera?.status === "online" || (!silent && relay?.status === "streaming");
  const relayRef = useRef(relay);
  relayRef.current = relay;
  const hold = relayHold(relay);
  const holdRef = useRef(hold);
  holdRef.current = hold;
  // The stall rules of the stream that is open now; the relay's hold pauses them.
  const watch = useRef<StallWatch | null>(null);
  // Which open attempt is current, so a late status read does not rename a newer attempt's failure.
  const current = useRef({ attempt: 0 }).current;

  useEffect(() => {
    if (!enabled) { setPhase("off"); return; }
    const attemptId = ++current.attempt;
    const controller = new AbortController();
    const { signal } = controller;
    let drewFrame = false;
    const fail = (local: string | null, terminal?: RelayStatus) => {
      stopOnTerminal.current = null;
      stall.stop();
      setCode(failureCode(local, terminal ?? relayRef.current, drewFrame));
      setPhase("failed");
      if (terminal) return;
      // The last poll may be a second old. Read again now to name the terminal cause.
      const settle = new AbortController();
      const timeout = window.setTimeout(() => settle.abort(), RELAY_READ_TIMEOUT_MS);
      void readRelayStatus(settle.signal).then((status) => {
        if (current.attempt === attemptId && relayTerminal(status)) setCode(failureCode(local, status, drewFrame));
      }, () => undefined).finally(() => window.clearTimeout(timeout));
    };
    const stall = new StallWatch({
      nosignal: () => setPhase("nosignal"),
      stall: () => { controller.abort(); fail("stream_stalled"); },
    });
    stall.hold(holdRef.current !== null);
    watch.current = stall;
    setPhase("connecting");
    setCode(null);

    async function play() {
      let response: Response;
      try {
        response = await fetch("/dashboard/camera-preview", { headers: { "X-StudyMate-Preview": "1" }, signal, cache: "no-store" });
      } catch (error) {
        if (signal.aborted) return;
        throw new Error("network", { cause: error });
      }
      if (!response.ok) {
        const error = await response.json().catch(() => null);
        throw new Error(typeof error?.detail === "string" ? error.detail : "camera_unavailable");
      }
      const draw = canvas.current?.getContext("2d");
      if (!response.body || !draw) throw new Error("camera_invalid_stream");
      stopOnTerminal.current = (terminal) => {
        controller.abort();
        fail(null, terminal);
      };
      setPhase("waiting");
      stall.frame();
      for await (const frame of jpegFrames(response.body)) {
        if (signal.aborted) break;
        const bitmap = await createImageBitmap(new Blob([frame], { type: "image/jpeg" }));
        try {
          if (signal.aborted) break;
          if (draw.canvas.width !== bitmap.width || draw.canvas.height !== bitmap.height) {
            draw.canvas.width = bitmap.width;
            draw.canvas.height = bitmap.height;
          }
          draw.drawImage(bitmap, 0, 0);
          drewFrame = true;
          setPhase("playing");
          stall.frame();
        } finally {
          bitmap.close();
        }
      }
      if (!signal.aborted) fail(null);
    }

    void play().catch((error: unknown) => {
      if (signal.aborted) return;
      fail(error instanceof Error ? error.message : null);
    });
    return () => { stopOnTerminal.current = null; watch.current = null; current.attempt += 1; stall.stop(); controller.abort(); };
  }, [enabled, attempt]);

  // After a hold the service reconnects to the board: wait for the picture again, stall rules from now.
  useEffect(() => {
    if (watch.current?.hold(hold !== null)) setPhase("waiting");
  }, [hold]);

  // Cooldowns and the next reconnect count down on the local monotonic clock from the time left each reading gave
  // (never the browser's Date against the service's clock). A new retry starts a new deadline. Rounded cooldown
  // readings only move the deadline when it is more than a second off.
  const deadlineRef = useRef<{ reading: RelayStatus; at: number } | null>(null);
  useNow(hold ? 250 : 60_000);
  const nowMono = performance.now();
  const remainingMs = silent ? null : countdownMs(relay);
  if (remainingMs === null || !relay) deadlineRef.current = null;
  else if (deadlineRef.current?.reading !== relay) {
    const at = hold === "reconnecting" ? nowMono + remainingMs : countdownDeadline(deadlineRef.current?.at ?? null, remainingMs, nowMono);
    deadlineRef.current = { reading: relay, at };
  }

  const shown = displayPhase(phase, relay, silent);
  const view = previewView(shown, shown === "reconnecting" ? relay?.reason ?? null : code, online,
    secondsLeft(deadlineRef.current?.at ?? null, nowMono));
  const statusView = silent && shown === "playing" ? previewView("unresponsive", null, online) : view;
  const live = shown === "playing" || shown === "nosignal";
  const state = (
    <span className={`camera-state small tone-${statusView.tone}`} role="status">
      {shown === "playing" && !silent && <span className="dot dot-ok live-dot" aria-hidden />}{statusView.label}
    </span>
  );
  const toggle = (
    <button className={`button compact${enabled ? "" : " primary"}`} type="button" role="switch" aria-checked={enabled}
      aria-label="摄像头板画面预览" disabled={!enabled && !online} onClick={() => setEnabled(!enabled)}>
      {enabled ? "关闭" : "开启"}
    </button>
  );
  // One 4:3 frame in every state, so the blocks below do not move when the picture starts or stops.
  const frame = (
    <div className={`video camera-frame phase-${shown}`}>
      {enabled && <canvas ref={canvas} aria-label="摄像头板实时画面" width={320} height={240} className={live ? "" : "hidden"} />}
      {view.detail && (
        <div className={shown === "nosignal" ? "video-overlay" : "video-placeholder camera-placeholder"} role={shown === "failed" ? "alert" : undefined}>
          {view.spinner && <span className="spinner" aria-hidden />}
          {view.heading && <strong>{view.heading}</strong>}
          <span>{view.detail}</span>
          {view.retry && (
            <button type="button" className={`button compact${shown === "nosignal" ? " on-scrim" : ""}`} onClick={() => setAttempt((n) => n + 1)}>
              重试
            </button>
          )}
        </div>
      )}
    </div>
  );
  const note = <p className="small muted camera-preview-note">320 × 240，最高 10 FPS，没有声音。画面经服务转发，感知选用摄像头板时用的也是这一路。</p>;

  if (inline) {
    return (
      <div className="camera-inline" id="camera-preview" role="group" aria-label="摄像头板画面">
        <div className="camera-head"><span className="camera-title">摄像头板画面</span>{state}{toggle}</div>
        {frame}
        {note}
      </div>
    );
  }
  return (
    <Panel title="摄像头板画面" id="camera-preview" className="camera-preview" actions={<>{state}{toggle}</>}>
      {frame}
      {note}
    </Panel>
  );
}

/** The camera device for the picture, when the service lists one. */
export function useCameraDevice(): Device | undefined {
  const { devices } = useStore();
  return useMemo(() => devicesOf(devices.state).find((device) => device.id === "camera"), [devices.state]);
}
