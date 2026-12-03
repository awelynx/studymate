import type { StreamEvent } from "../api/types";
import { TERMINAL_CHAT } from "./events";

export interface Turn {
  id: number;
  message: string | null;
  startedAt: number;
  steps: StreamEvent[];
  text: string;
  end: StreamEvent | null;
  /** Latest non-terminal event of the turn; the current step started when it arrived. */
  last: StreamEvent | null;
  /** chat_start source: "text" (typed) or "voice" (push-to-talk); null when the start is not in the cache. */
  source: string | null;
}

export const isVoiceTurn = (turn: Turn) => turn.source === "voice";

export function chatTurns(events: StreamEvent[]): Turn[] {
  const turns = new Map<number, Turn>();
  for (const event of events) {
    if (event.turn_id === null || !event.kind.startsWith("chat_")) continue;
    let turn = turns.get(event.turn_id);
    if (!turn) {
      turn = { id: event.turn_id, message: null, startedAt: event.ts_ms, steps: [], text: "", end: null, last: null, source: null };
      turns.set(event.turn_id, turn);
    }
    if (typeof event.data.source === "string") turn.source = event.data.source;
    if (TERMINAL_CHAT.has(event.kind)) {
      turn.end = event;
      continue;
    }
    if (!turn.last || event.seq > turn.last.seq) turn.last = event;
    if (event.kind === "chat_start") {
      turn.message = typeof event.data.message === "string" ? event.data.message : null;
      turn.startedAt = event.ts_ms;
    } else if (event.kind === "chat_text") {
      turn.text += typeof event.data.text === "string" ? event.data.text : "";
    } else {
      turn.steps.push(event);
    }
  }
  return [...turns.values()].sort((a, b) => a.id - b.id);
}

export interface TurnProgress {
  /** What the service is doing now, derived from the turn's latest event. */
  label: string;
  stepStartedAt: number;
  turnStartedAt: number;
}

/**
 * The service runs one model call per step: chat_start → model; tool_call → the tool runs; tool_result → model
 * again with the result; chat_text → the reply is being written out and the conversation compacted.
 */
export function turnProgress(turn: Turn): TurnProgress | null {
  if (turn.end) return null;
  const last = turn.last;
  const name = last && typeof last.data.name === "string" ? last.data.name : null;
  let label = "等待模型";
  if (last?.kind === "chat_tool_call") label = `调用工具 ${name ?? ""}，等工具结果`.replace(" ，", "，");
  else if (last?.kind === "chat_tool_result") label = `已拿到 ${name ?? "工具"} 的结果，等待模型`;
  else if (last?.kind === "chat_text") label = "正在输出回复";
  return { label, stepStartedAt: last?.ts_ms ?? turn.startedAt, turnStartedAt: turn.startedAt };
}

/**
 * What one POST /chat response delivered. A stream can end without a terminal event (connection cut, proxy,
 * server restart); then the turn is not finished and the page must say so instead of treating EOF as success.
 */
export function chatStreamOutcome(events: StreamEvent[]): { turnId: number | null; terminal: boolean } {
  const start = events.find((event) => event.kind === "chat_start" && event.turn_id !== null);
  const turnId = start?.turn_id ?? events.find((event) => event.turn_id !== null)?.turn_id ?? null;
  const terminal = events.some((event) => TERMINAL_CHAT.has(event.kind) && (turnId === null || event.turn_id === turnId));
  return { turnId, terminal };
}

/**
 * The turn still in progress, if any. A turn whose POST /chat stream ended without a terminal event (EOF, read
 * error, abort) counts as interrupted, not running, until a terminal event arrives. The status-bar indicator and
 * the drawer both use this, so they cannot disagree.
 */
export function runningTurn(turns: Turn[], interrupted: ReadonlySet<number>): Turn | null {
  return turns.find((turn) => turn.end === null && !interrupted.has(turn.id)) ?? null;
}

// Interrupted turn ids for this page, shared by the drawer and the status bar.
let interruptedIds: ReadonlySet<number> = new Set();
const interruptedListeners = new Set<() => void>();
export const interruptedTurns = {
  subscribe(listener: () => void) {
    interruptedListeners.add(listener);
    return () => { interruptedListeners.delete(listener); };
  },
  get: () => interruptedIds,
  add(id: number) {
    if (interruptedIds.has(id)) return;
    interruptedIds = new Set(interruptedIds).add(id);
    interruptedListeners.forEach((listener) => listener());
  },
};
