import { useEffect, useMemo, useState } from "react";
import { ApiError, api } from "../api/client";
import { StoreProvider, useNow, useStore } from "../store";
import { VideoProvider, useVideo } from "../sections/videoContext";
import { useConversation } from "../sections/Conversation";
import { actionsOf, groupRecordsOf } from "../lib/actions";
import { currentEnvironment, readingsFor } from "../lib/sensors";
import { adaptComparison } from "../lib/decisionModel";
import { useModelVersions } from "../sections/DecisionModel";
import { RecordScreen, type CompareData, type RecordData } from "./RecordScreen";
import { CHART_WINDOW_MS } from "./Co2Chart";
import {
  MODE_TEXT, airOf, airRecoveryOf, applyKey, isRecordHash, chatLines, compareColumn, compareTarget, decisionOf, newest, latestReminderAttempt,
  originOf, perceptionOf, ppm, reminderOf, screenOf, sessionOf, statusLine, versionStep, type KeyState, type Scene,
  afterSessionOf,
} from "./model";
import type { ProfileEntry, SessionRecord } from "../api/types";
import "./record.css";

/** Hides the pointer after it has been still this long, so it does not end up in the recording. */
export const CURSOR_IDLE_MS = 2_000;

/** `#/record?scene=3` opens on that scene; keys take over from there. */
export function initialScene(hash: string): Scene {
  const query = new URLSearchParams(hash.split("?")[1] ?? "");
  const n = Number(query.get("scene"));
  return Number.isInteger(n) && n >= 0 && n <= 5 && query.get("scene") !== "" && query.get("scene") !== null ? n as Scene : 0;
}

/** Whether the hash is #/record; follows hash changes, so the panel and the recording view swap in place. */
export function useIsRecord(): boolean {
  const [record, setRecord] = useState(() => isRecordHash(window.location.hash));
  useEffect(() => {
    const onChange = () => setRecord(isRecordHash(window.location.hash));
    window.addEventListener("hashchange", onChange);
    return () => window.removeEventListener("hashchange", onChange);
  }, []);
  return record;
}

export function RecordApp() {
  return (
    <StoreProvider>
      <VideoProvider>
        <RecordView />
      </VideoProvider>
    </StoreProvider>
  );
}

function useKeys(): KeyState {
  const [state, setState] = useState<KeyState>(() => ({ scene: initialScene(window.location.hash), help: false }));
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.repeat) return;
      setState((current) => {
        const next = applyKey(current, event.key, { ctrl: event.ctrlKey, meta: event.metaKey, alt: event.altKey });
        if (!next) return current;
        event.preventDefault();
        return next;
      });
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);
  return state;
}

function useIdleCursor(): boolean {
  const [idle, setIdle] = useState(false);
  useEffect(() => {
    let timer = window.setTimeout(() => setIdle(true), CURSOR_IDLE_MS);
    const wake = () => {
      setIdle(false);
      window.clearTimeout(timer);
      timer = window.setTimeout(() => setIdle(true), CURSOR_IDLE_MS);
    };
    window.addEventListener("pointermove", wake);
    window.addEventListener("pointerdown", wake);
    return () => {
      window.clearTimeout(timer);
      window.removeEventListener("pointermove", wake);
      window.removeEventListener("pointerdown", wake);
    };
  }, []);
  return idle;
}

function useComparison(decisionId: string | null, pair: [string, string] | null) {
  const key = decisionId && pair ? `${decisionId}|${pair[0]}|${pair[1]}` : null;
  const [result, setResult] = useState<{ key: string; value: ReturnType<typeof adaptComparison>; failed: boolean } | null>(null);
  useEffect(() => {
    if (!key || !decisionId || !pair) return;
    const controller = new AbortController();
    api.compareDecision(decisionId, pair[0], pair[1], controller.signal).then((raw) => {
      if (!controller.signal.aborted) setResult({ key, value: adaptComparison(raw, { decisionId, pair }), failed: false });
    }).catch(() => {
      if (!controller.signal.aborted) setResult({ key, value: null, failed: true });
    });
    return () => controller.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);
  if (!key) return { value: null, state: "none" as const };
  if (!result || result.key !== key) return { value: null, state: "loading" as const };
  if (result.failed || !result.value) return { value: null, state: "failed" as const };
  return { value: result.value, state: "ready" as const };
}

/** Frozen profiles index sessions newest first, independently of the browser's date and timezone. */
export async function loadLatestEndedRecord(runningId: string | null): Promise<SessionRecord | null> {
  const versions = await api.profileVersions();
  const id = versions.find((version) => version.frozen && version.session_id && version.session_id !== runningId)?.session_id;
  if (!id) return null;
  try {
    const record = await api.record(id);
    return record.ended_ms > 0 ? record : null;
  } catch (error) {
    // The latest session can end before its record is available. session_record will trigger another read.
    if (error instanceof ApiError && error.status === 404) return null;
    throw error;
  }
}

/** Read the latest finished record and its current profile entries whenever a session_record arrives. */
function useAfterSession(recordVersion: number, runningId: string | null | undefined) {
  const [state, setState] = useState<{ record: SessionRecord | null; entries: ProfileEntry[] | null; failed: boolean }>(
    { record: null, entries: null, failed: false });
  useEffect(() => {
    if (runningId === undefined) return;
    let live = true;
    void (async () => {
      try {
        const record = await loadLatestEndedRecord(runningId);
        if (!live) return;
        const touched = record?.profile_proposals?.some((p) => p.status === "accepted" && p.entry_id
          && p.action !== "unchanged" && p.action !== "retired");
        if (!touched) {
          setState({ record, entries: [], failed: false });
          return;
        }
        setState((current) => ({
          record, entries: current.record?.session_id === record?.session_id ? current.entries : null, failed: false,
        }));
        const entries = await api.profile();
        if (live) setState({ record, entries, failed: false });
      } catch {
        if (live) setState((current) => ({ ...current, failed: true }));
      }
    })();
    return () => { live = false; };
  }, [recordVersion, runningId]);
  return state;
}

function situationOf(snapshot: Record<string, unknown> | undefined, mode: string | null | undefined): string | null {
  if (!snapshot) return null;
  const parts: string[] = [];
  if (typeof snapshot.co2_ppm === "number") parts.push(`CO₂ ${ppm(snapshot.co2_ppm)} ppm`);
  if (typeof snapshot.state === "string" && snapshot.state === "pause") parts.push("paused");
  if (typeof snapshot.continuous_ms === "number") parts.push(`${Math.round(snapshot.continuous_ms / 60_000)} min in`);
  const modeText = mode ? MODE_TEXT[mode] : undefined;
  if (modeText) parts.push(modeText);
  return parts.length ? parts.join(" · ") : null;
}

export function RecordView() {
  const { scene, help } = useKeys();
  const idle = useIdleCursor();
  const now = useNow(1000);
  const store = useStore();
  const { health, snapshot, decisions, readings, connection, interaction, actions, config, notices, loadEnvironment, recordVersion } = store;
  const video = useVideo();
  const conversation = useConversation();

  useEffect(() => {
    const before = document.title;
    document.title = "StudyMate";
    return () => { document.title = before; };
  }, []);

  // Ten minutes of CO₂ for the chart, read once; the stream keeps it current.
  useEffect(() => { void loadEnvironment(Date.now() - CHART_WINDOW_MS - 60_000); }, [loadEnvironment]);

  // Service clock: the offset learnt from /health's now_ms when it arrives.
  const offset = useMemo(() => {
    const serviceNow = health.value?.now_ms;
    return typeof serviceNow === "number" ? serviceNow - Date.now() : 0;
  }, [health.value]);
  const serviceNow = now + offset;

  const { versions, error: versionsError } = useModelVersions();
  const step = useMemo(() => versionStep(versions), [versions]);
  const target = useMemo(() => compareTarget(decisions.value), [decisions.value]);
  const comparison = useComparison(target?.decision_id ?? null, step ? [step.from, step.to] : null);
  const actionRecords = useMemo(() => actionsOf(actions.state), [actions.state]);
  const finished = useAfterSession(recordVersion, snapshot.value?.session_id);
  const after = useMemo(() => afterSessionOf(finished.record, finished.entries), [finished]);

  const data: RecordData = useMemo(() => {
    const snap = snapshot.value;
    const current = (decisions.value ?? []).filter((d) => !snap?.session_id || d.session_id === snap.session_id);
    const latestDecision = newest(current);
    const reminderRecord = latestReminderAttempt(current);
    const reminder = reminderOf(reminderRecord, actionRecords, groupRecordsOf(actions.state));
    const chat = chatLines(conversation.view?.turns ?? []);
    const lastTurn = chat.length ? chat[chat.length - 1] : null;
    const modeCode = interaction.mode;
    let compare: CompareData | null = null;
    if (comparison.value && step) {
      compare = {
        left: compareColumn(comparison.value.left, step.fromLabel), right: compareColumn(comparison.value.right, step.toLabel),
        same: comparison.value.same, situation: situationOf(target?.snapshot, target?.interaction_mode),
      };
    }
    const healthOk = health.value !== null;
    const slot = snap?.slots?.environment ?? health.value?.slots?.environment;
    const origin = slot?.source === "simulated" ? "simulated" : slot?.data_origin ?? null;
    const visible = readingsFor(readings, origin).filter((r) => r.ts <= serviceNow);
    const currentCo2 = currentEnvironment(snap?.state ?? {}, null).co2;
    const cameraSources = video.sources.list;
    const videoReplay = scene === 2 && cameraSources?.reachable === true
      && cameraSources.sources.some((source) => source.id === cameraSources.current_id && source.kind === "file");
    const chartVisible = scene === 0 || scene === 2 || scene === 3;
    const failed = (key: string) => notices.some((notice) => notice.key === key && notice.leavingAt === null);
    const dataError = !!snapshot.error || (chartVisible && (!!decisions.error || failed("environment")))
      || ((scene === 0 || scene === 1 || scene === 3) && !!actions.error)
      || ((scene === 1 || scene === 4) && failed("chat-history"))
      || (scene === 5 && (!!versionsError || !!decisions.error || finished.failed));
    const videoText: Record<string, string | null> = {
      live: null, connecting: "Connecting to the camera…", unconfigured: "Camera preview is off",
      unreachable: "Camera not available", stalled: "Camera paused", unknown: "Camera status unavailable", blocked: "Camera not available",
    };
    return {
      now: serviceNow,
      session: sessionOf(snap),
      mode: modeCode ? MODE_TEXT[modeCode] ?? null : null,
      screen: screenOf(actionRecords),
      lastLine: lastTurn ? { user: lastTurn.user, reply: lastTurn.reply.join(" ") || null } : null,
      perception: perceptionOf(snap),
      camera: healthOk && !health.error
        ? { node: video.image(false), state: config.error ? "Camera not available" : videoText[video.state] ?? null }
        : { node: null, state: null },
      readings: visible,
      air: airOf(visible.filter((r) => r.ts >= serviceNow - CHART_WINDOW_MS), reminder?.tsMs ?? null,
        currentCo2, snap?.state?.co2_high === true, airRecoveryOf(reminderRecord, actionRecords) !== null),
      decision: decisionOf(latestDecision),
      reminder,
      chat,
      engine: conversation.engine,
      step,
      compare,
      compareState: comparison.state,
      after,
      origin: originOf(health.value, snap, {
        decision: scene === 5 ? target : scene === 3 ? reminderRecord : chartVisible ? latestDecision : null,
        record: scene === 5 && (after.summary || after.profile.length) ? finished.record : null,
        readings: chartVisible ? visible.filter((r) => r.ts >= serviceNow - CHART_WINDOW_MS - 60_000) : [], videoReplay,
      }),
      status: statusLine({ healthOk, healthError: health.error !== null, stream: connection.status, dataError }),
    };
  }, [snapshot, decisions, conversation, interaction.mode, comparison, target, health, readings, video,
    actionRecords, actions, config.error, connection.status, serviceNow, scene, step, versionsError, notices, after, finished]);

  return (
    <div className={`rec-root${idle ? " cursor-idle" : ""}`} lang="en">
      <RecordScreen scene={scene} help={help} data={data} />
    </div>
  );
}
