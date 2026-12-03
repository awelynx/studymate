import { useEffect, useMemo, useRef, useState } from "react";
import type { Reading } from "../lib/sensors";
import { fullTime, shortTime } from "../lib/time";

export interface Series {
  key: "co2" | "temperature" | "humidity";
  title: string;
  unit: string;
  digits: number;
  /** Smallest y-axis span, so sensor noise is not magnified. */
  minSpan: number;
}

const GAP_MS = 5 * 60_000;

/** A stretch without readings. "offline": the device was offline (known from its status); "missing": no data. */
export interface Gap { from: number; to: number; kind: "offline" | "missing" }

/**
 * Gaps to draw: the device's offline intervals, plus any longer pause between readings (and the stretch since the
 * last reading). Where a pause overlaps an offline interval, the offline part is 「离线」 and only the rest stays
 * 「无数据」. The line is never drawn across a gap and nothing is filled in.
 */
export function chartGaps(readings: Reading[], range: [number, number], offline: { from: number; to: number }[], gapMs: number): Gap[] {
  const offlineGaps: Gap[] = offline
    .filter((gap) => gap.to > range[0] && gap.from < range[1])
    .map((gap) => ({ from: Math.max(gap.from, range[0]), to: Math.min(gap.to, range[1]), kind: "offline" as const }));
  const pauses: { from: number; to: number }[] = [];
  // Before the first reading in the window, too (e.g. the service started later than the window does).
  const first = readings.length ? readings[0].ts : null;
  if (first !== null && first - range[0] > gapMs) pauses.push({ from: range[0], to: first });
  for (let i = 1; i < readings.length; i += 1) {
    if (readings[i].ts - readings[i - 1].ts > gapMs) pauses.push({ from: readings[i - 1].ts, to: readings[i].ts });
  }
  const last = readings.length ? readings[readings.length - 1].ts : null;
  if (last !== null && range[1] - last > gapMs) pauses.push({ from: last, to: range[1] });
  const missing: Gap[] = [];
  for (const pause of pauses) {
    let pieces = [pause];
    for (const gap of offlineGaps) {
      pieces = pieces.flatMap((piece) => [
        { from: piece.from, to: Math.min(piece.to, gap.from) },
        { from: Math.max(piece.from, gap.to), to: piece.to },
      ]).filter((piece) => piece.to - piece.from > 1000);
    }
    missing.push(...pieces.map((piece) => ({ ...piece, kind: "missing" as const })));
  }
  return [...offlineGaps, ...missing].sort((a, b) => a.from - b.from);
}

function breaksBetween(a: number, b: number, gaps: Gap[], gapMs: number): boolean {
  return b - a > gapMs || gaps.some((gap) => gap.from < b && gap.to > a);
}
const ROW_HEIGHT = 72;
const PAD = { left: 76, right: 12, top: 8, bottom: 6 };

function useWidth<T extends HTMLElement>() {
  const ref = useRef<T>(null);
  const [width, setWidth] = useState(600);
  useEffect(() => {
    const element = ref.current;
    if (!element) return;
    const observer = new ResizeObserver(([entry]) => setWidth(Math.max(200, entry.contentRect.width)));
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  return [ref, width] as const;
}

function domain(values: number[], minSpan: number): [number, number] {
  if (!values.length) return [0, 1];
  let min = Math.min(...values);
  let max = Math.max(...values);
  if (max - min < minSpan) {
    const middle = (min + max) / 2;
    min = middle - minSpan / 2;
    max = middle + minSpan / 2;
  }
  const pad = (max - min) * 0.12;
  return [min - pad, max + pad];
}

export function LineChart({ readings, range, series, gaps = [], gapMs = GAP_MS }: {
  readings: Reading[]; range: [number, number]; series: Series[]; gaps?: Gap[]; gapMs?: number;
}) {
  const [ref, width] = useWidth<HTMLDivElement>();
  const [hover, setHover] = useState<Reading | null>(null);
  const [hoverGap, setHoverGap] = useState<Gap | null>(null);
  const plotWidth = width - PAD.left - PAD.right;
  const x = (ts: number) => PAD.left + ((ts - range[0]) / (range[1] - range[0] || 1)) * plotWidth;
  const ticks = useMemo(() => {
    const count = Math.max(2, Math.min(6, Math.floor(plotWidth / 120)));
    return Array.from({ length: count + 1 }, (_, i) => range[0] + ((range[1] - range[0]) * i) / count);
  }, [range, plotWidth]);

  const onMove = (event: React.MouseEvent<SVGSVGElement>) => {
    const box = event.currentTarget.getBoundingClientRect();
    const ts = range[0] + ((event.clientX - box.left - PAD.left) / plotWidth) * (range[1] - range[0]);
    const gap = gaps.find((g) => ts >= g.from && ts <= g.to) ?? null;
    setHoverGap(gap);
    if (gap) {
      setHover(null);
      return;
    }
    if (!readings.length) return;
    let best = readings[0];
    for (const reading of readings) if (Math.abs(reading.ts - ts) < Math.abs(best.ts - ts)) best = reading;
    setHover(best);
  };

  const height = series.length * ROW_HEIGHT + 22;
  return (
    <div className="chart" ref={ref}>
      <div className="chart-hover small" aria-live="off">
        {hoverGap ? (
          <span className={hoverGap.kind === "offline" ? "text-bad" : "muted"}>
            <time className="num" title={fullTime(hoverGap.from)}>{shortTime(hoverGap.from)}</time>
            {" 到 "}<time className="num" title={fullTime(hoverGap.to)}>{shortTime(hoverGap.to)}</time>
            {hoverGap.kind === "offline" ? " 设备离线，没有读数" : " 没有读数"}
          </span>
        ) : hover ? (
          <>
            <time title={fullTime(hover.ts)} className="num">{shortTime(hover.ts)}</time>
            {series.map((s) => (
              <span key={s.key} className="num">{s.title} {hover[s.key]?.toFixed(s.digits) ?? "—"} {s.unit}</span>
            ))}
          </>
        ) : <span className="muted">悬停查看读数</span>}
      </div>
      <svg width={width} height={height} role="img" aria-label="传感器曲线"
        onMouseMove={onMove} onMouseLeave={() => { setHover(null); setHoverGap(null); }}>
        {gaps.map((gap) => {
          const left = x(gap.from);
          const w = Math.max(2, x(gap.to) - left);
          return (
            <g key={`${gap.kind}-${gap.from}`} className={`gap gap-${gap.kind}`}>
              <rect x={left} y={0} width={w} height={height - 18} className="gap-band" />
              {w >= (gap.kind === "offline" ? 20 : 40) && (
                <text x={left + w / 2} y={12} textAnchor="middle" className="gap-label">
                  {gap.kind === "offline" ? "离线" : "无数据"}
                </text>
              )}
            </g>
          );
        })}
        {series.map((s, row) => {
          const top = row * ROW_HEIGHT;
          const values = readings.map((r) => r[s.key]).filter((v): v is number => v !== null);
          const [lo, hi] = domain(values, s.minSpan);
          const y = (v: number) => top + PAD.top + (1 - (v - lo) / (hi - lo)) * (ROW_HEIGHT - PAD.top - PAD.bottom);
          let path = "";
          let previous: number | null = null;
          for (const reading of readings) {
            const value = reading[s.key];
            if (value === null) {
              previous = null;
              continue;
            }
            const move = previous === null || breaksBetween(previous, reading.ts, gaps, gapMs);
            path += `${move ? "M" : "L"}${x(reading.ts).toFixed(1)},${y(value).toFixed(1)}`;
            previous = reading.ts;
          }
          const gridValues = [lo + (hi - lo) * 0.15, (lo + hi) / 2, hi - (hi - lo) * 0.15];
          // Enough decimals that the three grid labels differ.
          const digits = Math.min(3, Math.max(s.digits, Math.ceil(-Math.log10((hi - lo) * 0.35))));
          return (
            <g key={s.key} className={`series series-${s.key}`}>
              <text x={4} y={top + 14} className="chart-title">{s.title}</text>
              <text x={4} y={top + 27} className="chart-unit">{s.unit}</text>
              {gridValues.map((v) => (
                <g key={v}>
                  <line x1={PAD.left} x2={width - PAD.right} y1={y(v)} y2={y(v)} className="grid" />
                  {/* No readings in the window: no scale to show. */}
                  {values.length > 0 && <text x={PAD.left - 4} y={y(v) + 3} className="axis" textAnchor="end">{v.toFixed(digits)}</text>}
                </g>
              ))}
              <path d={path} className="line" />
              {readings.length <= 40 && readings.map((r) => r[s.key] !== null && (
                <circle key={r.id} cx={x(r.ts)} cy={y(r[s.key] as number)} r={2} className="point" />
              ))}
              {hover && hover[s.key] !== null && (
                <circle cx={x(hover.ts)} cy={y(hover[s.key] as number)} r={3.5} className="point-hover" />
              )}
            </g>
          );
        })}
        {ticks.map((ts, i) => (
          <text key={ts} x={x(ts)} y={height - 4} className="axis"
            textAnchor={i === 0 ? "start" : i === ticks.length - 1 ? "end" : "middle"}>{shortTime(ts)}</text>
        ))}
        {hover && !hoverGap && <line x1={x(hover.ts)} x2={x(hover.ts)} y1={0} y2={height - 18} className="crosshair" />}
      </svg>
    </div>
  );
}
