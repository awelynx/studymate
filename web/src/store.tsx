import {
  createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode,
} from "react";
import { ApiError, api, request } from "./api/client";
import type { DashboardConfig, DecisionRecord, Health, ProbeOptions, Snapshot, StreamEvent } from "./api/types";
import { emptyLog, mergeEvents, seedCursor, streamUrl, type EventLog } from "./lib/events";
import { addReadings, mergeReadings, readingFromInput, type Reading } from "./lib/sensors";
import { upsertDecisions } from "./lib/decisions";
import { readModelChange, type ModelChange } from "./lib/decisionModel";
import { initialLoads } from "./lib/initialLoads";
import { latestPerceptionEvent, type Enrollment, type PerceptionStatus } from "./lib/perception";
import {
  applyEnrollmentEvents, applyLastEnrollment, enrollmentAfterRestart, enrollmentDeadline, interruptedBy,
  observePendingEnrollment, rejectEnrollment, serverNowOf, startEnrollment, type EnrollmentInterrupted, type EnrollmentTrack,
} from "./lib/enrollment";
import { perceptionOrder } from "./lib/perceptionSource";
import { readStream } from "./lib/sse";
import { EpochGuard, firstGeneration, nextGeneration, type EpochReset, type Generation } from "./lib/epoch";
import {
  NOTICE_FADE_MS, addNotice, clearAfterReconnect, dropFaded, resolveNotices, type Notice,
} from "./lib/notices";
import {
  adaptDeviceEvent, adaptDevices, applySnapshot, applyUpdate, emptyDeviceState, type DeviceState,
} from "./lib/devices";
import { applyVoiceEvent, type VoiceWindows } from "./lib/voice";
import {
  ClockOffset, adaptTurnSnapshot, applyStageEvent, applyStageQuery, dialogueHealth, emptyStage, isStalled, withOffset,
  type StageState,
} from "./lib/voiceDialogue";
import {
  INTERACTION_KINDS, applyHealth, applyPanelResult, applyStreamEvents, emptyInteraction, readPanelAnswer, type InteractionMode,
  type InteractionState, type PanelAnswer,
} from "./lib/interactionMode";
import {
  actionUpdatesFrom, adaptActionPage, applyActions, emptyActionState, type ActionRecord, type ActionState,
} from "./lib/actions";

const EVENT_CAP = 20_000;
const READING_KEEP_MS = 24 * 60 * 60_000;
const HEALTH_POLL_MS = 3_000;

/**
 * GET /dashboard/devices plus device_status events. `phase` describes the last request: "missing" is a 404 (the
 * service has no device endpoint yet), "unavailable" a 503, "error" anything else. Data from an earlier answer
 * stays in `state` whatever the last request did.
 */
export interface Devices {
  state: DeviceState;
  phase: "loading" | "ready" | "missing" | "unavailable" | "error";
  error: string | null;
  /** When the current data was last confirmed by a GET answer or an event. */
  updatedAt: number | null;
  loaded: boolean;
}

/**
 * GET /dashboard/actions plus action_result events; same phases as Devices. `nextCursor` pages to older actions.
 */
export interface Actions {
  state: ActionState;
  phase: "loading" | "ready" | "missing" | "unavailable" | "error";
  error: string | null;
  loaded: boolean;
  nextCursor: string | null;
  loadingMore: boolean;
}

/** Actions per GET page. */
const ACTIONS_PAGE = 100;

export type Connection =
  | { status: "connecting"; attempt: number }
  | { status: "open"; since: number }
  | { status: "retrying"; attempt: number; error: string; since: number; nextAt: number };

export type { Notice } from "./lib/notices";

export interface Loadable<T> {
  value: T | null;
  error: string | null;
  loading: boolean;
}

interface Store {
  health: Loadable<Health>;
  snapshot: Loadable<Snapshot>;
  decisions: Loadable<DecisionRecord[]>;
  config: Loadable<DashboardConfig>;
  probeOptions: Loadable<ProbeOptions>;
  log: EventLog;
  readings: Reading[];
  /** Earliest time the environment history has been fetched from; null before the first load. */
  historyFrom: number | null;
  loadEnvironment: (since: number) => Promise<void>;
  connection: Connection;
  notices: Notice[];
  notify: (key: string, error: unknown) => void;
  /** The request behind `key` succeeded: its failure notice goes away. */
  resolve: (key: string) => void;
  dismiss: (id: number) => void;
  mergeChat: (events: StreamEvent[]) => void;
  /** Managed perception: initial value from GET /dashboard/perception-status, then perception_status events. */
  perception: Loadable<PerceptionStatus>;
  /** Reads the status again; the answer is applied only if no newer stream event arrived meanwhile. */
  refreshPerception: () => Promise<boolean>;
  refreshState: () => Promise<boolean>;
  refreshDecisions: () => Promise<boolean>;
  recordVersion: number;
  /** The latest decision_model_changed event from the stream (update, rollback or CLI); null until one arrives. */
  modelChange: ModelChange | null;
  devices: Devices;
  refreshDevices: () => Promise<void>;
  actions: Actions;
  refreshActions: () => Promise<void>;
  loadMoreActions: () => Promise<void>;
  /** Actions from a trigger response; stream copies with a seq win over them. */
  addActions: (records: ActionRecord[]) => void;
  /** Listening windows after spoken reminders, by decision; page memory only (transcripts are never stored). */
  voiceWindows: VoiceWindows;
  /** Free voice conversation: the round in progress, from voice_turn events and GET /voice/turn. */
  voiceStage: StageState;
  /** Reads /health now (after a change such as the wake switch) instead of waiting for the next poll. */
  refreshHealth: () => Promise<Health | null>;
  /**
   * For a settings answer with its own `epoch` and `seq` (voice, voice effect): false when it is from another
   * generation (the page starts over instead); otherwise flushes the events already received, so the answer's seq is
   * compared with all of them, and returns true. `changed` says the seq is that of the change's own event.
   */
  acceptAnswer: (epoch: unknown, seq: number | null, changed?: boolean) => boolean;
  /** 专注 / 陪伴: /health, interaction_mode_changed events and the panel's own switch. */
  interaction: InteractionState;
  /** POSTs the mode with source panel; throws the request's error so the switch can show it. */
  /** Resolves with the service's answer; `changed: false` means it already had that mode. */
  setInteractionMode: (mode: InteractionMode) => Promise<PanelAnswer>;
  /** Set after the service's epoch changed and the page read everything again; cleared by dismissEpochReset. */
  epochReset: EpochReset | null;
  dismissEpochReset: () => void;
  /** Panel enrolment requests by enrollment_id: the pending one and the results from enrollment_result events. */
  enrollment: EnrollmentTrack;
  /** POSTs an enrolment; an accepted answer's enrollment_id becomes the pending request. Throws on request errors. */
  enrollPerception: (replacing: boolean) => Promise<Enrollment>;
}

const Context = createContext<Store | null>(null);

export function useStore(): Store {
  const value = useContext(Context);
  if (!value) throw new Error("StoreProvider missing");
  return value;
}

const initial = <T,>(): Loadable<T> => ({ value: null, error: null, loading: true });

// Accept alternate phase spellings on both the initial snapshot and subsequent state events.
function normalizeSnapshot(snapshot: Snapshot): Snapshot {
  if (snapshot.phase === "studying") return { ...snapshot, phase: "active" };
  if (snapshot.phase === "pause") return { ...snapshot, phase: "paused" };
  return snapshot;
}

export function describe(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  if (error instanceof Error) return error.message;
  return String(error);
}

/**
 * The store of one service generation. When /health, a stream frame, the stream's 409 or the mode POST answer names
 * a different `epoch`, every cursor and seq-keyed cache in here (event log, interaction, actions, devices, voice,
 * enrollment) and in the sections below is stale: the provider is mounted afresh with the new epoch, which reads
 * everything again and streams from the new snapshot's cursor. A banner says so (epochReset).
 */
export function StoreProvider({ children }: { children: ReactNode }) {
  const [generation, setGeneration] = useState<Generation>(firstGeneration);
  const onEpochChange = useCallback((reset: Omit<EpochReset, "at">, interrupted: EnrollmentInterrupted | null) => {
    setGeneration((current) => nextGeneration(current, reset, Date.now(), interrupted));
  }, []);
  const dismissEpochReset = useCallback(() => setGeneration((current) => ({ ...current, reset: null })), []);
  return (
    <GenerationStore key={generation.key} epoch={generation.epoch} epochReset={generation.reset}
      interruptedEnrollment={generation.interruptedEnrollment}
      onEpochChange={onEpochChange} dismissEpochReset={dismissEpochReset}>
      {children}
    </GenerationStore>
  );
}

function GenerationStore({ children, epoch, epochReset, interruptedEnrollment, onEpochChange, dismissEpochReset }: {
  children: ReactNode; epoch: string | null; epochReset: EpochReset | null;
  /** The enrolment request the previous generation was waiting on when the service restarted. */
  interruptedEnrollment: EnrollmentInterrupted | null;
  onEpochChange: (reset: Omit<EpochReset, "at">, interrupted: EnrollmentInterrupted | null) => void; dismissEpochReset: () => void;
}) {
  // The generation this store belongs to; learnt from the first answer that names one when not passed in.
  const onEpochChangeRef = useRef(onEpochChange);
  onEpochChangeRef.current = onEpochChange;
  // A request in progress when the epoch changes will never get a result: the next generation shows it as interrupted.
  const enrollmentRef = useRef<EnrollmentTrack>(enrollmentAfterRestart(interruptedEnrollment));
  const guard = useRef<EpochGuard | null>(null);
  guard.current ??= new EpochGuard(epoch, (reset) => onEpochChangeRef.current(reset, interruptedBy(enrollmentRef.current)));
  /** Records the epoch of an answer; true when it differs from this store's (the store is being replaced). */
  const seeEpoch = useCallback((value: unknown, why: EpochReset["why"], seq?: number | null, replayEvent = false): boolean =>
    guard.current!.see(value, why, seq, replayEvent), []);
  const [health, setHealth] = useState<Loadable<Health>>(initial);
  const [snapshot, setSnapshot] = useState<Loadable<Snapshot>>(initial);
  const [decisions, setDecisions] = useState<Loadable<DecisionRecord[]>>(initial);
  const [config, setConfig] = useState<Loadable<DashboardConfig>>(initial);
  const [probeOptions, setProbeOptions] = useState<Loadable<ProbeOptions>>(initial);
  const [log, setLog] = useState<EventLog>(() => {
    const log = emptyLog();
    const cursor = epochReset?.resumeAfter;
    // A later health snapshot can include events that landed during the remount but have no query endpoint.
    return cursor == null ? log : seedCursor(log, cursor);
  });
  const [readings, setReadings] = useState<Reading[]>([]);
  const [historyFrom, setHistoryFrom] = useState<number | null>(null);
  const historyFromRef = useRef<number | null>(null);
  const [connection, setConnection] = useState<Connection>({ status: "connecting", attempt: 1 });
  const [notices, setNotices] = useState<Notice[]>([]);
  const [recordVersion, setRecordVersion] = useState(0);
  const [modelChange, setModelChange] = useState<ModelChange | null>(null);
  const [perception, setPerceptionState] = useState<Loadable<PerceptionStatus>>(initial);
  const perceptionSeq = useRef(perceptionOrder());
  const perceptionFailing = useRef(false);
  const [devices, setDevices] = useState<Devices>(
    { state: emptyDeviceState(), phase: "loading", error: null, updatedAt: null, loaded: false });
  const [actions, setActions] = useState<Actions>(
    { state: emptyActionState(), phase: "loading", error: null, loaded: false, nextCursor: null, loadingMore: false });
  const [voiceWindows, setVoiceWindows] = useState<VoiceWindows>({});
  const [voiceStage, setVoiceStage] = useState<StageState>(emptyStage);
  const [interaction, setInteraction] = useState<InteractionState>(emptyInteraction);
  const [enrollment, setEnrollment] = useState<EnrollmentTrack>(() => enrollmentAfterRestart(interruptedEnrollment));
  enrollmentRef.current = enrollment;
  /**
   * `receivedAt` is performance.now() when the answer arrived. A GET answer's `server_now_ms` minus `started_ms` is how
   * long the pending request has run; a stream event has no service clock, so a new request counts from its arrival.
   */
  const setPerception = useCallback((value: PerceptionStatus, receivedAt = performance.now()) => {
    setPerceptionState({ value, error: null, loading: false });
    const perfNow = receivedAt;
    const serviceNow = serverNowOf(value.server_now_ms);
    setEnrollment((current) => observePendingEnrollment(
      applyLastEnrollment(current, value.last_enrollment), value.pending_enrollment, serviceNow, perfNow,
      value.enrolled === true,
    ));
  }, []);
  const voiceStageRef = useRef(voiceStage);
  voiceStageRef.current = voiceStage;
  const logRef = useRef(log);
  logRef.current = log;
  const noticeId = useRef(0);
  // Aborts the current stream so it reconnects; used when /health fails because without server heartbeats a
  // proxied stream can stay open after the service has gone away.
  const dropStream = useRef<(reason: string) => void>(() => undefined);
  // Loads what happened before the page opened (decisions, state, chat history); set further down.
  const loadInitial = useRef<() => Promise<unknown>>(() => Promise.resolve());

  const notify = useCallback((key: string, error: unknown) => {
    const message = describe(error);
    setNotices((current) => addNotice(current, key, message, Date.now(), () => (noticeId.current += 1)));
  }, []);
  const resolve = useCallback((key: string) => setNotices((current) => resolveNotices(current, key, Date.now())), []);
  const dismiss = useCallback((id: number) => setNotices((current) => current.filter((n) => n.id !== id)), []);
  // Resolved notices fade briefly, then go.
  useEffect(() => {
    if (!notices.some((notice) => notice.leavingAt !== null)) return;
    const timer = window.setTimeout(() => setNotices((current) => dropFaded(current, Date.now())), NOTICE_FADE_MS + 20);
    return () => window.clearTimeout(timer);
  }, [notices]);
  // Last time /health answered; failures from before the stream dropped count as part of the outage.
  const lastHealthOk = useRef(0);

  // Events are batched so a 256-event replay page causes one render.
  // Each batch keeps its arrival time: the voice stage and the clock offset need it, not the later flush time.
  const pending = useRef<{ events: StreamEvent[]; fromStream: boolean; at: number; perf: number }[]>([]);
  const clockOffset = useRef(new ClockOffset());
  const flushTimer = useRef<number | null>(null);
  const flush = useCallback(() => {
    if (flushTimer.current !== null) window.clearTimeout(flushTimer.current);
    flushTimer.current = null;
    const batches = pending.current;
    pending.current = [];
    if (!batches.length) return;
    let next = logRef.current;
    const all: StreamEvent[] = [];
    for (const batch of batches) {
      next = mergeEvents(next, batch.events, { fromStream: batch.fromStream, cap: EVENT_CAP });
      all.push(...batch.events);
    }
    logRef.current = next;
    setLog(next);
    const now = Date.now();
    setReadings((current) => addReadings(current, all, READING_KEEP_MS, now));
    let latestState: Snapshot | null = null;
    const newDecisions: DecisionRecord[] = [];
    let records = false;
    for (const event of all) {
      if (event.kind === "state") latestState = normalizeSnapshot(event.data as unknown as Snapshot);
      if (event.kind === "decision") newDecisions.push(event.data as unknown as DecisionRecord);
      if (event.kind === "session_record") records = true;
    }
    if (latestState && batches.some((batch) => batch.fromStream)) {
      const value = latestState;
      setSnapshot({ value, error: null, loading: false });
    }
    if (newDecisions.length) {
      // A decision is published again (new seq, same id) when its feedback arrives; keep the latest version.
      setDecisions((current) => ({ ...current, value: upsertDecisions(current.value ?? [], newDecisions) }));
    }
    if (records) setRecordVersion((value) => value + 1);
    const changes = batches.filter((batch) => batch.fromStream).flatMap((batch) => batch.events)
      .filter((event) => event.kind === "decision_model_changed")
      .map((event) => readModelChange(event.data, event.seq))
      .filter((change): change is ModelChange => change !== null);
    if (changes.length) {
      const newest = changes.reduce((a, b) => (b.seq > a.seq ? b : a));
      setModelChange((current) => (current && current.seq >= newest.seq ? current : newest));
    }
    if (batches.some((batch) => batch.fromStream)) {
      const updates = all.filter((event) => event.kind === "device_status")
        .map((event) => adaptDeviceEvent(event.seq, event.data))
        .filter((update) => update !== null);
      if (updates.length) {
        setDevices((current) => {
          let state = current.state;
          for (const update of updates) state = applyUpdate(state, update, now);
          return state === current.state ? current : { ...current, state, updatedAt: now, loaded: true };
        });
      }
    }
    const streamBatches = batches.filter((batch) => batch.fromStream);
    const actionUpdates = actionUpdatesFrom(streamBatches.flatMap((batch) => batch.events));
    if (actionUpdates.actions.length || actionUpdates.groups.length) {
      setActions((current) => {
        const state = applyActions(current.state, actionUpdates.actions, actionUpdates.groups);
        return state === current.state ? current : { ...current, state };
      });
    }
    if (batches.some((batch) => batch.fromStream)) {
      const windows = all.filter((event) => event.kind === "voice_window");
      if (windows.length) {
        setVoiceWindows((current) => windows.reduce((state, event) => applyVoiceEvent(state, event.seq, event.data, now), current));
      }
    }
    if (streamBatches.length) {
      for (const batch of streamBatches) for (const event of batch.events) {
        clockOffset.current.add(event.ts_ms, batch.at);
      }
      const offset = clockOffset.current.value;
      setVoiceStage((current) => {
        let next = withOffset(current, offset);
        for (const batch of streamBatches) {
          // Rounds of a continuous conversation have their own view; the push-to-talk stage ignores them.
          for (const event of batch.events) {
            if (event.kind === "voice_turn" && event.data.trigger !== "conversation") next = applyStageEvent(next, event, batch.at);
          }
        }
        voiceStageRef.current = next;
        return next;
      });
    }
    if (streamBatches.some((batch) => batch.events.some((event) => INTERACTION_KINDS.has(event.kind)))) {
      setInteraction((current) => streamBatches.reduce((state, batch) => applyStreamEvents(state, batch.events, batch.perf), current));
    }
    if (streamBatches.some((batch) => batch.events.some((event) => event.kind === "enrollment_result"))) {
      setEnrollment((current) => streamBatches.reduce((track, batch) => applyEnrollmentEvents(track, batch.events), current));
    }
    const perceptionEvent = latestPerceptionEvent(all);
    if (perceptionEvent && batches.some((batch) => batch.fromStream)) {
      perceptionSeq.current.onEvent();
      setPerception(perceptionEvent);
    }
  }, [setPerception]);
  const enqueue = useCallback((events: StreamEvent[], fromStream: boolean) => {
    pending.current.push({ events, fromStream, at: Date.now(), perf: performance.now() });
    if (flushTimer.current === null) flushTimer.current = window.setTimeout(flush, 150);
  }, [flush]);
  // Chat streams and history carry the epoch too: frames from another generation are not merged.
  const mergeChat = useCallback((events: StreamEvent[]) => {
    if (!guard.current!.seeEvents(events)) enqueue(events, false);
  }, [enqueue]);

  // Global event stream with resume by seq.
  useEffect(() => {
    let stopped = false;
    let controller: AbortController | null = null;
    let attempt = 0;
    let firstFailure: number | null = null;
    let timer: number | null = null;
    let dropReason: string | null = null;
    dropStream.current = (why) => {
      if (controller && !controller.signal.aborted && timer === null) {
        dropReason = why;
        controller.abort();
      }
    };
    const connect = async () => {
      timer = null;
      attempt += 1;
      controller = new AbortController();
      dropReason = null;
      let reason = "连接已关闭";
      try {
        flush();
        if (!logRef.current.anchored) {
          // Seed the resume cursor so a reconnect before the first event neither replays the log nor skips events.
          try {
            const health = await api.health();
            const seq = typeof health.seq === "number" ? health.seq : health.latest_event_seq;
            if (stopped || seeEpoch(health.epoch, "health", seq)) return;
            if (typeof seq === "number") {
              logRef.current = seedCursor(logRef.current, seq);
              setLog(logRef.current);
            }
          } catch {
            // The health poll reports failures; the stream request below surfaces its own error.
          }
        }
        // Start at the health cursor when available so changes during startup are replayed too.
        // With the epoch the cursor belongs to, so a cursor from an earlier generation is refused (409), not resumed.
        const url = streamUrl(logRef.current, guard.current!.epoch);
        const response = await request("GET", url, undefined, controller.signal);
        if (seeEpoch(response.headers.get("X-StudyMate-Epoch"), "stream")) return;
        attempt = 0;
        const downSince = firstFailure === null ? null : Math.min(firstFailure, lastHealthOk.current + 1);
        firstFailure = null;
        const reconnectAt = Date.now();
        setConnection({ status: "open", since: reconnectAt });
        // Query endpoints are read after the stream is open, so nothing falls between the two. Once they are read
        // again after an outage, the failure notices raised while it lasted are cleared; one that failed again since
        // the reconnect has a later time and stays.
        const loads = loadInitial.current();
        if (downSince !== null) {
          void loads.then(() => setNotices((current) => clearAfterReconnect(current, downSince, reconnectAt, Date.now())));
        }
        await readStream(response, (events) => {
          // A frame from another generation: nothing of this delivery is applied and this store is replaced.
          if (guard.current!.seeEvents(events)) controller?.abort();
          else enqueue(events, true);
        });
      } catch (error) {
        // A 409 for a cursor from an earlier generation starts over instead of retrying.
        if (stopped || guard.current!.rejected(error)) return;
        reason = dropReason ?? describe(error);
        // Still load the initial data so its own errors are shown while the stream retries.
        loadInitial.current();
      }
      if (stopped || guard.current!.over) return;
      firstFailure ??= Date.now();
      const delay = Math.min(5_000, 1000 * 2 ** Math.min(attempt - 1, 3));
      setConnection({ status: "retrying", attempt, error: reason, since: firstFailure, nextAt: Date.now() + delay });
      timer = window.setTimeout(connect, delay);
    };
    void connect();
    return () => {
      stopped = true;
      controller?.abort();
      if (timer !== null) window.clearTimeout(timer);
    };
  }, [enqueue, flush, seeEpoch]);

  const refreshState = useCallback(async (): Promise<boolean> => {
    try {
      const value = normalizeSnapshot(await api.state());
      setSnapshot({ value, error: null, loading: false });
      resolve("state");
      return true;
    } catch (error) {
      setSnapshot((current) => ({ ...current, error: describe(error), loading: false }));
      notify("state", error);
      return false;
    }
  }, [notify, resolve]);

  // Environment history for the chart windows comes from GET /events/environment; live readings from the stream.
  const lastEnvironmentSince = useRef<number | null>(null);
  const loadEnvironment = useCallback(async (since: number) => {
    lastEnvironmentSince.current = Math.min(lastEnvironmentSince.current ?? Infinity, since);
    const loadedFrom = historyFromRef.current;
    if (loadedFrom !== null && since >= loadedFrom) return;
    const until = loadedFrom ?? Date.now();
    historyFromRef.current = since;
    try {
      const rows: Reading[] = [];
      let before: number | null = null;
      let beforeSeq: number | null = null;
      for (let page = 0; page < 20; page += 1) {
        const result = await api.environment({ since, until, before, before_seq: beforeSeq, limit: 1000 });
        for (const event of result.events) {
          const reading = readingFromInput(event);
          if (reading) rows.push(reading);
        }
        if (result.next_before === null && result.next_before_seq === null) break;
        before = result.next_before;
        beforeSeq = result.next_before_seq;
      }
      setReadings((current) => mergeReadings(current, rows, READING_KEEP_MS, Date.now()));
      setHistoryFrom(since);
      resolve("environment");
    } catch (error) {
      historyFromRef.current = loadedFrom;
      notify("environment", error);
    }
  }, [notify, resolve]);

  const refreshPerception = useCallback(async (signal?: AbortSignal): Promise<boolean> => {
    const token = perceptionSeq.current.begin();
    try {
      const value = await api.perceptionStatus(signal);
      const receivedAt = performance.now();
      // Another epoch: the service restarted. This generation ends (a request in progress becomes interrupted).
      if (seeEpoch(value.epoch, "perception")) return true;
      flush();
      perceptionFailing.current = false;
      resolve("perception-status");
      // A stream event that arrived while this request was in flight is newer; keep it.
      if (perceptionSeq.current.accept(token)) setPerception(value, receivedAt);
      else setPerceptionState((current) => ({ ...current, error: null }));
      return true;
    } catch (error) {
      setPerceptionState((current) => ({ ...current, error: describe(error), loading: false }));
      // One notice per failure streak; repeated polls during the same outage do not refresh it.
      if (!perceptionFailing.current) notify("perception-status", error);
      perceptionFailing.current = true;
      return false;
    }
  }, [flush, notify, resolve, seeEpoch, setPerception]);

  // Errors stay on the device page (no notices): a missing endpoint is an expected state while the service catches up.
  const refreshDevices = useCallback(async () => {
    try {
      const model = adaptDevices(await api.devices());
      const now = Date.now();
      setDevices((current) => ({
        state: applySnapshot(current.state, model, now), phase: "ready", error: null, updatedAt: now, loaded: true,
      }));
    } catch (error) {
      const status = error instanceof ApiError ? error.status : null;
      const phase = status === 404 ? "missing" : status === 503 ? "unavailable" : "error";
      setDevices((current) => ({ ...current, phase, error: describe(error) }));
    }
  }, []);

  // Like devices: errors stay where the actions are shown; a 404 means the service has no action endpoint yet.
  const actionPhase = (error: unknown) => {
    const status = error instanceof ApiError ? error.status : null;
    return status === 404 ? "missing" as const : status === 503 ? "unavailable" as const : "error" as const;
  };
  const refreshActions = useCallback(async () => {
    try {
      const page = adaptActionPage(await api.actions({ limit: ACTIONS_PAGE }));
      setActions((current) => ({
        ...current, state: applyActions(current.state, page.actions, page.groups), phase: "ready", error: null, loaded: true,
        // Keep the cursor of pages already loaded further down; a first load takes the answer's.
        nextCursor: current.loaded ? current.nextCursor : page.nextCursor,
      }));
    } catch (error) {
      setActions((current) => ({ ...current, phase: actionPhase(error), error: describe(error) }));
    }
  }, []);
  const actionsRef = useRef(actions);
  actionsRef.current = actions;
  const loadMoreActions = useCallback(async () => {
    const cursor = actionsRef.current.nextCursor;
    if (!cursor || actionsRef.current.loadingMore) return;
    setActions((current) => ({ ...current, loadingMore: true }));
    try {
      const page = adaptActionPage(await api.actions({ limit: ACTIONS_PAGE, cursor }));
      setActions((current) => ({
        ...current, state: applyActions(current.state, page.actions, page.groups), nextCursor: page.nextCursor, loadingMore: false,
      }));
      resolve("actions-more");
    } catch (error) {
      setActions((current) => ({ ...current, loadingMore: false, error: describe(error) }));
      notify("actions-more", error);
    }
  }, [notify, resolve]);
  const addActions = useCallback((records: ActionRecord[]) => {
    setActions((current) => {
      const state = applyActions(current.state, records);
      return state === current.state ? current : { ...current, state };
    });
  }, []);

  // GET /voice/turn restores the stage bar when the page opens mid-round or the stream reconnects. A service without
  // the endpoint (404) leaves the bar to the events alone; no notice, since that is expected for older services.
  const voiceTurnQuery = useRef(false);
  const refreshVoiceTurn = useCallback(async (options: { lost?: boolean } = {}): Promise<void> => {
    if (voiceTurnQuery.current) return;
    voiceTurnQuery.current = true;
    const issuedAt = Date.now();
    let snapshot: ReturnType<typeof adaptTurnSnapshot> = null;
    let known = true;
    try {
      const body = await api.voiceTurn(AbortSignal.timeout(5_000));
      snapshot = adaptTurnSnapshot(body);
      // A body that is neither null nor a round is not an answer about the round.
      if (body !== null && snapshot === null) known = false;
    } catch {
      known = false;
    } finally {
      voiceTurnQuery.current = false;
    }
    // Without an answer only a stall check ends the round (and says so); a load or reconnect keeps what it has.
    if (!known && !options.lost) return;
    setVoiceStage((current) => applyStageQuery(current, snapshot, { issuedAt, receivedAt: Date.now(), lost: options.lost }));
  }, []);

  // A round with no following event past its limit: ask the service once; gone (or no answer) → idle with a note.
  useEffect(() => {
    let lastCheck = 0;
    const timer = window.setInterval(() => {
      const now = Date.now();
      // At most one check every 5 s while a round stays stalled.
      if (isStalled(voiceStageRef.current.turn, now) && now - lastCheck >= 5_000) {
        lastCheck = now;
        void refreshVoiceTurn({ lost: true });
      }
    }, 1_000);
    return () => window.clearInterval(timer);
  }, [refreshVoiceTurn]);

  const refreshDecisions = useCallback(async (): Promise<boolean> => {
    try {
      const value = await api.decisions();
      // Versions already received from the stream are at least as new as the query result; keep them.
      setDecisions((current) => ({ value: upsertDecisions(value, current.value ?? []), error: null, loading: false }));
      resolve("decisions");
      return true;
    } catch (error) {
      setDecisions((current) => ({ ...current, error: describe(error), loading: false }));
      notify("decisions", error);
      return false;
    }
  }, [notify, resolve]);

  // Read once on the first stream connection; anything that failed is read again on each reconnect.
  const firstLoads = useRef<ReturnType<typeof initialLoads> | null>(null);
  firstLoads.current ??= initialLoads({
    state: () => refreshState(),
    decisions: () => refreshDecisions(),
    chatHistory: () => api.chatHistory().then(
      (events) => { mergeChat(events); resolve("chat-history"); return true; },
      (error) => { notify("chat-history", error); return false; },
    ),
    config: () => api.dashboardConfig().then(
      (value) => { setConfig({ value, error: null, loading: false }); resolve("config"); return true; },
      (error) => {
        setConfig((current) => ({ value: current.value, error: describe(error), loading: false }));
        notify("config", error);
        return false;
      },
    ),
    probeOptions: () => api.probeOptions().then(
      (value) => { setProbeOptions({ value, error: null, loading: false }); resolve("probe-options"); return true; },
      (error) => {
        setProbeOptions((current) => ({ value: current.value, error: describe(error), loading: false }));
        notify("probe-options", error);
        return false;
      },
    ),
  });
  loadInitial.current = () => {
    const loads: Promise<unknown>[] = [firstLoads.current?.run() ?? Promise.resolve()];
    // On every (re)connect: events may have been missed while the stream was down.
    loads.push(refreshPerception(), refreshDevices(), refreshActions(), refreshVoiceTurn());
    // Chart history that failed to load is fetched again as well.
    const since = lastEnvironmentSince.current;
    if (since !== null && (historyFromRef.current === null || historyFromRef.current > since)) loads.push(loadEnvironment(since));
    return Promise.allSettled(loads);
  };

  // While the event stream is down, perception changes would be missed; poll the status until it is back.
  useEffect(() => {
    if (connection.status === "open") return;
    const timer = window.setInterval(() => { void refreshPerception(); }, 3_000);
    return () => window.clearInterval(timer);
  }, [connection.status, refreshPerception]);

  const pollHealth = useRef<() => Promise<Health | null>>(async () => null);
  const healthSeq = useRef<number | null>(null);
  const refreshHealth = useCallback(() => pollHealth.current(), []);
  useEffect(() => {
    let stopped = false;
    const poll = async () => {
      try {
        const value = await api.health();
        const seq = value.seq ?? value.latest_event_seq;
        if (stopped || seeEpoch(value.epoch, "health", seq)) return null;
        // A manual refresh can finish before a poll that captured an older snapshot.
        if (seq != null && healthSeq.current !== null && seq < healthSeq.current) return null;
        healthSeq.current = seq ?? healthSeq.current;
        setHealth({ value, error: null, loading: false });
        setInteraction((current) => applyHealth(current, value, performance.now()));
        lastHealthOk.current = Date.now();
        resolve("health");
        // /health.voice.dialogue.active is the same answer as GET /voice/turn when the service sends it.
        const active = dialogueHealth(value.voice).active;
        if (active) setVoiceStage((current) => applyStageQuery(current, active, { issuedAt: Date.now(), receivedAt: Date.now() }));
        return value;
      } catch (error) {
        if (stopped) return null;
        setHealth((current) => ({ ...current, error: describe(error), loading: false }));
        notify("health", error);
        dropStream.current("健康检查失败，服务可能已停止");
        return null;
      }
    };
    pollHealth.current = poll;
    void poll();
    const timer = window.setInterval(poll, HEALTH_POLL_MS);
    return () => {
      stopped = true;
      window.clearInterval(timer);
    };
  }, [notify, resolve, seeEpoch]);

  const setInteractionMode = useCallback(async (mode: InteractionMode) => {
    flush();
    const requestCursor = logRef.current.cursor;
    const answer = readPanelAnswer(await api.setInteractionMode(mode), mode);
    // An answer from another generation cannot be compared with this page's seqs; the page starts over instead.
    if (seeEpoch(answer.epoch, "answer", answer.seq, answer.changed === true)) return answer;
    // Events already on the stream go first, so the answer's seq is compared with everything received so far.
    flush();
    const receivedAt = performance.now();
    setInteraction((current) => applyPanelResult(current, answer, requestCursor, receivedAt));
    return answer;
  }, [flush, seeEpoch]);

  const acceptAnswer = useCallback((epoch: unknown, seq: number | null, changed = false) => {
    if (seeEpoch(epoch, "answer", seq, changed)) return false;
    flush();
    return true;
  }, [flush, seeEpoch]);

  const enrollPerception = useCallback(async (replacing: boolean) => {
    const answer = await api.enrollPerception();
    // Results already on the stream are applied first, so one that beat this answer still matches its id.
    flush();
    const id = typeof answer.enrollment_id === "string" && answer.enrollment_id ? answer.enrollment_id : null;
    // source_busy carries the id of the request already running: the panel follows that one to its result.
    const origin = answer.ok ? "panel" : answer.error === "source_busy" ? "busy" : null;
    if (id) {
      // Until a status GET says how long the service has been running it, the seconds count from this answer too.
      const respondedAt = performance.now();
      setEnrollment((current) => origin
        ? startEnrollment(current, { id, startedAt: respondedAt, respondedAt, replacing, origin })
        : rejectEnrollment(current, id));
    }
    return answer;
  }, [flush]);

  // One status check per POST answer, ENROLL_OVERDUE_MS after it arrived; a later source_busy answer arms another.
  const checkingEnrollment = useRef<string | null>(null);
  useEffect(() => {
    const attempt = enrollment.pending;
    const key = attempt ? `${attempt.id}@${attempt.respondedAt}` : null;
    if (!attempt || attempt.checked || checkingEnrollment.current === key) return;
    const timer = window.setTimeout(() => {
      checkingEnrollment.current = key;
      void refreshPerception(AbortSignal.timeout(5_000)).then(() => {
        setEnrollment((current) => current.pending?.id === attempt.id && current.pending.respondedAt === attempt.respondedAt
          ? { ...current, pending: { ...current.pending, checked: true } }
          : current);
      });
    }, Math.max(0, enrollmentDeadline(attempt) - performance.now()));
    return () => window.clearTimeout(timer);
  }, [enrollment.pending, refreshPerception]);

  const value = useMemo<Store>(() => ({
    health, snapshot, decisions, config, probeOptions, log, readings, historyFrom, loadEnvironment, connection, notices, resolve,
    notify, dismiss, mergeChat, refreshState, refreshDecisions, recordVersion, modelChange, perception, refreshPerception,
    devices, refreshDevices, actions, refreshActions, loadMoreActions, addActions, voiceWindows, voiceStage, refreshHealth,
    interaction, setInteractionMode, acceptAnswer, enrollment, enrollPerception, epochReset, dismissEpochReset,
  }), [epochReset, dismissEpochReset, acceptAnswer, enrollment, enrollPerception, interaction, setInteractionMode, voiceStage, refreshHealth, devices, refreshDevices, actions, refreshActions, loadMoreActions, addActions, voiceWindows, health, snapshot, decisions, config, probeOptions, log, readings, historyFrom, loadEnvironment, connection,
    notices, notify, resolve, dismiss, mergeChat, refreshState, refreshDecisions, recordVersion, modelChange, perception, refreshPerception]);

  return <Context.Provider value={value}>{children}</Context.Provider>;
}

export function useNow(interval = 1000): number {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), interval);
    return () => window.clearInterval(timer);
  }, [interval]);
  return now;
}
