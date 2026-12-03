import { describe, expect, it } from "vitest";
import type { StreamEvent } from "../api/types";
import { emptyLog, mergeEvents, seedCursor, streamUrl } from "./events";
import { SseParser } from "./sse";

const ev = (seq: number, kind = "state", turn_id: number | null = null): StreamEvent =>
  ({ seq, ts_ms: 1_000 + seq, kind, turn_id, data: {} });

describe("mergeEvents", () => {
  it("drops duplicates delivered again after a reconnect and keeps seq order", () => {
    let log = mergeEvents(emptyLog(), [ev(1), ev(2), ev(3)], { fromStream: true });
    expect(streamUrl(log)).toBe("/events/stream?after=3");
    // Server replays from `after`; a proxy or a retry may still repeat the boundary.
    log = mergeEvents(log, [ev(3), ev(4)], { fromStream: true });
    expect(log.events.map((e) => e.seq)).toEqual([1, 2, 3, 4]);
    expect(log.cursor).toBe(4);
  });

  it("does not advance the resume cursor for chat events received out of band", () => {
    let log = mergeEvents(emptyLog(), [ev(1), ev(2)], { fromStream: true });
    // POST /chat delivers turn events 5 and 6 before the global stream has sent 3 and 4.
    log = mergeEvents(log, [ev(5, "chat_start", 1), ev(6, "chat_end", 1)]);
    expect(log.cursor).toBe(2);
    expect(streamUrl(log)).toBe("/events/stream?after=2");
    // After reconnecting from 2 the stream sends 3..6; 5 and 6 are not duplicated.
    log = mergeEvents(log, [ev(3), ev(4), ev(5, "chat_start", 1), ev(6, "chat_end", 1), ev(7)], { fromStream: true });
    expect(log.events.map((e) => e.seq)).toEqual([1, 2, 3, 4, 5, 6, 7]);
    expect(log.cursor).toBe(7);
  });

  it("inserts late events in order and returns the same log when nothing changes", () => {
    let log = mergeEvents(emptyLog(), [ev(4), ev(2)], { fromStream: true });
    log = mergeEvents(log, [ev(3)]);
    expect(log.events.map((e) => e.seq)).toEqual([2, 3, 4]);
    expect(mergeEvents(log, [ev(3)])).toBe(log);
  });

  it("caps memory while keeping the cursor", () => {
    const log = mergeEvents(emptyLog(), [1, 2, 3, 4, 5].map((s) => ev(s)), { fromStream: true, cap: 3 });
    expect(log.events.map((e) => e.seq)).toEqual([3, 4, 5]);
    expect(log.cursor).toBe(5);
  });
});

describe("SseParser", () => {
  it("parses frames split across chunks and ignores heartbeats", () => {
    const parser = new SseParser();
    const frame = `id: 7\nevent: state\ndata: ${JSON.stringify(ev(7))}\n\n`;
    expect(parser.push(frame.slice(0, 20))).toEqual([]);
    expect(parser.push(frame.slice(20) + ": heartbeat\n\n").map((e) => e.seq)).toEqual([7]);
  });
});

describe("streamUrl", () => {
  it("tails the stream on the first connection instead of replaying the log", () => {
    expect(streamUrl(emptyLog())).toBe("/events/stream?after=latest");
    // Chat history loaded out of band does not anchor the cursor.
    expect(streamUrl(mergeEvents(emptyLog(), [ev(7, "chat_start", 1)]))).toBe("/events/stream?after=latest");
  });

  it("resumes from /health.latest_event_seq when nothing arrived before a disconnect", () => {
    expect(streamUrl(seedCursor(emptyLog(), 40))).toBe("/events/stream?after=40");
    // A cursor from the stream that is already ahead is kept.
    const log = mergeEvents(emptyLog(), [ev(41), ev(42)], { fromStream: true });
    expect(streamUrl(seedCursor(log, 40))).toBe("/events/stream?after=42");
  });
});
