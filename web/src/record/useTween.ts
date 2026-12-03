import { useEffect, useRef, useState } from "react";

export const prefersReducedMotion = () =>
  typeof window !== "undefined" && typeof window.matchMedia === "function"
  && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

/**
 * A number that glides to its new value (exponential ease-out, ~600 ms) instead of jumping. A change during the glide
 * starts from the value on screen, so nothing snaps back. With reduced motion, or on the server, it is the value.
 */
export function useTween(target: number | null, duration = 600): number | null {
  const [shown, setShown] = useState(target);
  const current = useRef(target);
  useEffect(() => {
    if (target === null || current.current === null || prefersReducedMotion() || typeof requestAnimationFrame !== "function") {
      current.current = target;
      setShown(target);
      return;
    }
    const from = current.current;
    if (from === target) return;
    const start = performance.now();
    let frame = 0;
    const step = (t: number) => {
      const k = Math.min(1, (t - start) / duration);
      const eased = 1 - Math.pow(2, -10 * k);
      const value = k >= 1 ? target : from + (target - from) * eased;
      current.current = value;
      setShown(value);
      if (k < 1) frame = requestAnimationFrame(step);
    };
    frame = requestAnimationFrame(step);
    return () => cancelAnimationFrame(frame);
  }, [target, duration]);
  return shown;
}
