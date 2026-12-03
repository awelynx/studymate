import { useEffect, useLayoutEffect, useRef, useState } from "react";
import type { Reading } from "../lib/sensors";
import { ppm } from "./model";

export const CHART_WINDOW_MS = 10 * 60_000;
/** Readings further apart than this are not joined: the line breaks instead of inventing the stretch between. */
const GAP_MS = 60_000;
const useChartLayout = typeof window === "undefined" ? useEffect : useLayoutEffect;

function useSize<T extends HTMLElement>(fallback: { width: number; height: number }) {
  const ref = useRef<T>(null);
  const [size, setSize] = useState(fallback);
  useChartLayout(() => {
    const element = ref.current;
    if (!element) return;
    const measure = () => {
      const { width, height } = element.getBoundingClientRect();
      if (width <= 0 || height <= 0) return;
      const w = Math.floor(width);
      const h = Math.floor(height);
      setSize((current) => current.width === w && current.height === h ? current : { width: w, height: h });
    };
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  return [ref, size] as const;
}

/**
 * Upper end of the y-axis: 1,600 ppm unless readings go higher, then the next 400 above them. The scale only moves
 * when a reading leaves it, so the line does not breathe with every sample.
 */
export function yTop(readings: Reading[]): number {
  const peak = Math.max(0, ...readings.map((r) => r.co2 ?? 0));
  return peak <= 1500 ? 1600 : Math.ceil((peak + 100) / 400) * 400;
}

/**
 * CO₂ over the last ten minutes with a fixed 400-ppm floor and an optional marker for the reminder.
 */
export function Co2Chart({ readings, now, marker = null }: {
  readings: Reading[];
  now: number;
  marker?: { ts: number; label: string } | null;
}) {
  const [ref, { width, height }] = useSize<HTMLDivElement>({ width: 760, height: 320 });
  const from = now - CHART_WINDOW_MS;
  const shown = readings.filter((r) => r.co2 !== null && r.ts >= from - GAP_MS && r.ts <= now);
  const top = yTop(shown);
  const bottom = 400;
  const pad = { left: 84, right: 28, top: 18, bottom: 40 };
  const w = Math.max(10, width - pad.left - pad.right);
  const h = Math.max(10, height - pad.top - pad.bottom);
  const x = (ts: number) => pad.left + ((ts - from) / CHART_WINDOW_MS) * w;
  const y = (v: number) => pad.top + (1 - (Math.max(bottom, Math.min(top, v)) - bottom) / (top - bottom)) * h;
  let path = "";
  shown.forEach((r, i) => {
    const joined = i > 0 && r.ts - shown[i - 1].ts <= GAP_MS;
    path += `${joined ? "L" : "M"}${x(r.ts).toFixed(1)},${y(r.co2!).toFixed(1)}`;
  });
  const last = shown.length ? shown[shown.length - 1] : null;
  const ticks: number[] = [];
  for (let v = bottom; v <= top; v += 400) ticks.push(v);
  const minutes = [10, 5, 0];
  const markerX = marker && marker.ts >= from && marker.ts <= now ? x(marker.ts) : null;
  const markerAtEnd = markerX !== null && markerX > pad.left + w / 2;
  return (
    <div className="rec-chart" ref={ref}>
      <svg width={width} height={height} role="img"
        aria-label={last ? `CO₂ over the last 10 minutes, latest plotted sample ${ppm(last.co2!)} ppm` : "CO₂ over the last 10 minutes, no readings"}>
        {ticks.map((v) => (
          <g key={v}>
            <line x1={pad.left} x2={pad.left + w} y1={y(v)} y2={y(v)} className="rec-grid" />
            <text x={pad.left - 14} y={y(v)} className="rec-axis" textAnchor="end" dominantBaseline="middle">{ppm(v)}</text>
          </g>
        ))}
        <defs>
          <clipPath id="rec-plot"><rect x={pad.left} y={pad.top - 8} width={w + 8} height={h + 16} /></clipPath>
        </defs>
        {minutes.map((m) => (
          <text key={m} x={x(now - m * 60_000)} y={pad.top + h + 28} className="rec-axis"
            textAnchor={m === 10 ? "start" : m === 0 ? "end" : "middle"}>{m === 0 ? "now" : `−${m} min`}</text>
        ))}
        {marker && markerX !== null && (
          <g>
            <line x1={markerX} x2={markerX} y1={pad.top} y2={pad.top + h} className="rec-marker" />
            <text x={markerX + (markerAtEnd ? -8 : 8)} y={pad.top + 14} textAnchor={markerAtEnd ? "end" : "start"}
              className="rec-marker-label">{marker.label}</text>
          </g>
        )}
        <g clipPath="url(#rec-plot)">
          {path && <path d={path} className="rec-line" />}
          {last && <circle cx={x(last.ts)} cy={y(last.co2!)} r={6} className="rec-dot" />}
        </g>
      </svg>
      {!shown.length && <p className="rec-chart-empty">No CO₂ readings in the last 10 minutes</p>}
    </div>
  );
}
