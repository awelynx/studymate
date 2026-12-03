import type { StreamEvent } from "../api/types";

/**
 * Client copy of the service event stream.
 *
 * `cursor` is the highest seq delivered by the global /events/stream and is the only value used to resume it.
 * `anchored` says the cursor is meaningful: set once the stream delivered an event or the cursor was seeded from
 * /health.latest_event_seq. Until then the page tails the stream (after=latest) instead of replaying the log.
 * Events also arrive from POST /chat streams and /chat/history; those can be ahead of the global stream, so they
 * are merged by seq but never move the cursor (otherwise a reconnect would skip the non-chat events in between).
 */
export interface EventLog {
  events: StreamEvent[];
  seqs: Set<number>;
  cursor: number;
  anchored: boolean;
}

export const emptyLog = (): EventLog => ({ events: [], seqs: new Set(), cursor: 0, anchored: false });

/** Anchors the resume cursor at the service's latest seq; events up to it were loaded from the query endpoints. */
export function seedCursor(log: EventLog, latest: number): EventLog {
  if (log.anchored && log.cursor >= latest) return log;
  return { ...log, cursor: Math.max(log.cursor, latest), anchored: true };
}

export function mergeEvents(
  log: EventLog, incoming: StreamEvent[], options: { fromStream?: boolean; cap?: number } = {},
): EventLog {
  const fresh = incoming.filter((event) => !log.seqs.has(event.seq));
  let cursor = log.cursor;
  let anchored = log.anchored;
  if (options.fromStream) {
    for (const event of incoming) cursor = Math.max(cursor, event.seq);
    if (incoming.length) anchored = true;
  }
  if (!fresh.length) return cursor === log.cursor && anchored === log.anchored ? log : { ...log, cursor, anchored };
  const unique = new Map(fresh.map((event) => [event.seq, event]));
  const additions = [...unique.values()].sort((a, b) => a.seq - b.seq);
  const tail = log.events.length ? log.events[log.events.length - 1].seq : -Infinity;
  let events = additions[0].seq > tail
    ? log.events.concat(additions)
    : log.events.concat(additions).sort((a, b) => a.seq - b.seq);
  const seqs = new Set(log.seqs);
  for (const event of additions) seqs.add(event.seq);
  const cap = options.cap ?? Infinity;
  if (events.length > cap) {
    const dropped = events.slice(0, events.length - cap);
    events = events.slice(events.length - cap);
    for (const event of dropped) seqs.delete(event.seq);
  }
  return { events, seqs, cursor, anchored };
}

/**
 * URL used to (re)connect the global stream. Without an anchored cursor (first connection) it tails the stream:
 * what happened before is loaded from the query endpoints. Reconnects resume after the last known seq. With a known
 * epoch the service checks it and answers 409 when the cursor belongs to an earlier generation.
 */
export const streamUrl = (log: EventLog, epoch: string | null = null) =>
  `/events/stream?after=${log.anchored ? log.cursor : "latest"}${epoch ? `&epoch=${encodeURIComponent(epoch)}` : ""}`;

export const TERMINAL_CHAT = new Set(["chat_end", "chat_error", "chat_cancel"]);
