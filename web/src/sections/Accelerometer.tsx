import { useEffect, useRef, useState } from "react";
import { api, ApiError } from "../api/client";
import { Badge, Time } from "../components/ui";
import { MOTION_POLL_MS, adaptMotion, deviceClockText, formatG, motionView, originMark, type MotionReading } from "../lib/accelerometer";
import { hrefFor } from "../lib/route";
import { TapLine } from "./InteractionMode";
import type { TapEvent } from "../lib/interactionMode";

/**
 * 「三轴加速度」 inside 「传感器汇总」: the main board's ADXL345, read about once a second while the board is online and
 * this row is in the viewport (IntersectionObserver); either one going away stops the reads. The time is the board's
 * sample time (`ts_ms`, with the board's own clock `device_ms` beside it); a reading without them (older firmware)
 * falls back to when the panel received it, and says so. The source mark follows `data_origin` and shows only while
 * live readings arrive: offline, warming up or failed has nothing measured to label. Not recorded anywhere.
 */
/** The source mark shows only while readings come in; offline, warming up and failed have nothing measured to mark. */
export function showsMeasured(phase: string): boolean {
  return phase === "live";
}

/** The word before the time: the board's sample time when the reading has one, otherwise when the panel received it. */
export function timeLabel(phase: string, sampled: boolean): string {
  if (sampled) return phase === "live" ? "采样" : "上次采样";
  return phase === "live" ? "收到" : "上次收到";
}

/** Whether polling should run: the board online and the row on screen. */
export const shouldPoll = (online: boolean, visible: boolean): boolean => online && visible;

/** Whether the row is in the viewport; true where IntersectionObserver does not exist, so the reading still works. */
function useInViewport(node: React.RefObject<Element>): boolean {
  const [visible, setVisible] = useState(false);
  useEffect(() => {
    const element = node.current;
    if (!element || typeof IntersectionObserver === "undefined") { setVisible(true); return; }
    const observer = new IntersectionObserver((entries) => {
      const entry = entries[entries.length - 1];
      if (entry) setVisible(entry.isIntersecting);
    });
    observer.observe(element);
    return () => observer.disconnect();
  }, [node]);
  return visible;
}

export function Accelerometer({ mainStatus, now, taps }: { mainStatus: string | null; now: number; taps?: TapEvent[] }) {
  const [reading, setReading] = useState<MotionReading | null>(null);
  const [error, setError] = useState<string | null>(null);
  // The last valid reading's time: the board's sample time when sent, otherwise when the panel received it.
  const [shownTime, setShownTime] = useState<{ ms: number; sampled: boolean; deviceMs: number | null } | null>(null);
  const row = useRef<HTMLDivElement>(null);
  const visible = useInViewport(row);
  const online = mainStatus === "online";
  const polling = shouldPoll(online, visible);

  // A board going offline or coming back starts from nothing; scrolling away keeps the last reading.
  useEffect(() => {
    setReading(null);
    setError(null);
  }, [online]);

  useEffect(() => {
    if (!polling) return;
    const shutdown = new AbortController();
    let timer = 0;
    const read = async () => {
      try {
        const next = adaptMotion(await api.accelerometer(shutdown.signal));
        if (shutdown.signal.aborted) return;
        setReading(next);
        setError(next ? null : "motion_unavailable");
        if (next?.status === "valid") {
          setShownTime(next.sampleMs !== null
            ? { ms: next.sampleMs, sampled: true, deviceMs: next.deviceMs }
            : { ms: Date.now(), sampled: false, deviceMs: next.deviceMs });
        }
      } catch (failure) {
        if (shutdown.signal.aborted) return;
        setReading(null);
        setError(failure instanceof ApiError && failure.status !== null ? failure.detail : "network");
      }
      if (!shutdown.signal.aborted) timer = window.setTimeout(() => void read(), MOTION_POLL_MS);
    };
    void read();
    return () => { shutdown.abort(); window.clearTimeout(timer); };
  }, [polling]);

  const view = motionView({ mainStatus, reading, error });
  const mark = originMark(reading?.origin ?? null);
  const values = [
    { key: "x", title: "X", value: view.axes?.[0] ?? null },
    { key: "y", title: "Y", value: view.axes?.[1] ?? null },
    { key: "z", title: "Z", value: view.axes?.[2] ?? null },
    { key: "m", title: "合成", value: view.magnitude },
  ];
  return (
    <div ref={row} className={`motion motion-${view.phase}`} role="group" aria-labelledby="motion-title" id="accelerometer">
      <div className="motion-head small">
        <span id="motion-title" className="motion-title">三轴加速度</span>
        <a href={hrefFor("device:main")} className="motion-source">主板 ADXL345</a>
        {showsMeasured(view.phase) && mark && <Badge tone={mark.tone} title={mark.title}>{mark.text}</Badge>}
        <span className={`motion-state tone-${view.tone}`} role="status">
          {view.phase === "live" && <span className="dot dot-ok live-dot" aria-hidden />}{view.label}
        </span>
        <span className="motion-time muted">
          {shownTime !== null ? (
            <span>
              {timeLabel(view.phase, shownTime.sampled)} <Time ms={shownTime.ms} now={now} />
              {shownTime.deviceMs !== null && <span className="motion-clock"> · {deviceClockText(shownTime.deviceMs)}</span>}
            </span>
          ) : null}
        </span>
      </div>
      <dl className="motion-values">
        {values.map((item) => (
          <div key={item.key} className={item.key === "m" ? "motion-magnitude" : undefined}>
            <dt>{item.title}</dt>
            <dd className="num">{item.value === null ? <span className="muted">—</span> : <>{formatG(item.value, item.key !== "m")}<span className="tile-unit">g</span></>}</dd>
          </div>
        ))}
      </dl>
      {view.reason && <p className={`motion-reason small ${view.tone === "bad" ? "text-bad" : "muted"}`}>{view.reason}</p>}
      {taps && <TapLine taps={taps} />}
    </div>
  );
}
