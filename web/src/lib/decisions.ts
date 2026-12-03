import type { DecisionRecord } from "../api/types";

/**
 * Splits a newest-first decision list at a freeze cutoff. While the reader is scrolled away from the top the
 * feed is frozen at the newest decision they had; later ones are held back and only counted, so rows never move
 * under the reader. A null cutoff means the feed follows live.
 */
export function holdNewer<T extends Pick<DecisionRecord, "ts_ms" | "decision_id">>(
  list: T[], cutoff: { ts: number; ids: Set<string> } | null,
): { shown: T[]; held: number } {
  if (!cutoff) return { shown: list, held: 0 };
  const shown: T[] = [];
  let held = 0;
  for (const item of list) {
    // Same-millisecond decisions count as new unless they were already on screen.
    if (item.ts_ms > cutoff.ts || (item.ts_ms === cutoff.ts && !cutoff.ids.has(item.decision_id))) held += 1;
    else shown.push(item);
  }
  return { shown, held };
}

export function freezeAt<T extends Pick<DecisionRecord, "ts_ms" | "decision_id">>(shown: T[]) {
  const ts = shown.length ? Math.max(...shown.map((d) => d.ts_ms)) : -Infinity;
  return { ts, ids: new Set(shown.filter((d) => d.ts_ms === ts).map((d) => d.decision_id)) };
}

/**
 * Quiet decisions chose not to prompt (silent, deferred). The 「只看非安静」 filter and the faded row style both use
 * this one rule. A shadow suggestion (not emitted in baseline) is not quiet: it is what the policy would have said.
 */
export function isQuiet(decision: Pick<DecisionRecord, "action">): boolean {
  return decision.action === "silent" || decision.action === "deferred";
}

/** The feed's filters: newest first, optionally without quiet decisions and limited to the current session. */
export function filterDecisions<T extends Pick<DecisionRecord, "action" | "ts_ms" | "session_id">>(
  decisions: T[], options: { onlyActive: boolean; currentOnly: boolean; sessionId: string | null },
): T[] {
  return [...decisions]
    .sort((a, b) => b.ts_ms - a.ts_ms)
    .filter((d) => (!options.onlyActive || !isQuiet(d)) && (!options.currentOnly || d.session_id === options.sessionId));
}

/** Inserts new decisions and replaces ones already known by decision_id with their latest version. */
export function upsertDecisions<T extends Pick<DecisionRecord, "decision_id">>(current: T[], incoming: T[]): T[] {
  if (!incoming.length) return current;
  const latest = new Map(incoming.map((d) => [d.decision_id, d]));
  const merged = current.map((d) => {
    const next = latest.get(d.decision_id);
    if (!next) return d;
    latest.delete(d.decision_id);
    return next;
  });
  return merged.concat([...latest.values()]);
}

/**
 * Scroll position after the feed's box moved down by `delta` px (something above it grew). Shifting by `delta`
 * keeps rows at the same screen position, but rows near the top of the visible feed would then sit above its new
 * top edge, out of view. So the shift stops where the first row that was fully visible is again the first visible
 * row. Moving up (delta < 0) just compensates.
 */
export function anchorScroll(previous: number, delta: number, rowOffsets: number[]): number {
  if (delta <= 0) return Math.max(0, previous + delta);
  const firstVisible = rowOffsets.find((offset) => offset >= previous);
  const full = previous + delta;
  return firstVisible === undefined ? full : Math.min(full, firstVisible);
}
