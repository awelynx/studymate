/**
 * The recording view (#/record): what each scene of the demo video shows, in English, derived from the data the
 * dashboard already reads. Everything here is pure so the scenes can be tested without a service.
 */
import { own } from "../lib/lookup";
import type { DecisionRecord, Health, ProfileEntry, SessionRecord, Snapshot } from "../api/types";
import { groupActions, type ActionRecord, type GroupRecord } from "../lib/actions";
import { outputAuditOf, type OutputAudit } from "../lib/outputs";
import {
  MODEL_ACTIONS, readProbabilities, topAction, type CompareSide, type ModelAction, type ModelVersion, type ModelVersions,
  type Probabilities,
} from "../lib/decisionModel";
import type { ConvTurn } from "../lib/conversation";
import type { Reading } from "../lib/sensors";
import { isReplay } from "../lib/videoSources";

/* Route */

/** #/record (a trailing slash or query is allowed); every other hash is the developer dashboard. */
export function isRecordHash(hash: string): boolean {
  const path = hash.replace(/^#/, "").split("?")[0].replace(/\/+$/, "");
  return path === "/record";
}

/* Scenes and keys */

export type Scene = 0 | 1 | 2 | 3 | 4 | 5;
export const SCENES: { id: Scene; key: string; title: string }[] = [
  { id: 0, key: "0", title: "Overview" },
  { id: 1, key: "1", title: "Start studying" },
  { id: 2, key: "2", title: "Focused" },
  { id: 3, key: "3", title: "Time for a break" },
  { id: 4, key: "4", title: "Chat and memory" },
  { id: 5, key: "5", title: "Learns from you" },
];

export interface KeyState { scene: Scene; help: boolean }

/**
 * The only controls of the view: 0–5 pick a scene, ? toggles the shortcut help, Escape closes it. Keys with a
 * modifier (browser shortcuts) are left alone. Returns null when the key does nothing, so the caller does not
 * prevent its default.
 */
export function applyKey(state: KeyState, key: string, modifiers: { ctrl?: boolean; meta?: boolean; alt?: boolean } = {}): KeyState | null {
  if (modifiers.ctrl || modifiers.meta || modifiers.alt) return null;
  if (/^[0-5]$/.test(key)) {
    const scene = Number(key) as Scene;
    return scene === state.scene && !state.help ? null : { scene, help: false };
  }
  if (key === "?") return { ...state, help: !state.help };
  if (key === "Escape" && state.help) return { ...state, help: false };
  return null;
}

/** What each scene shows, so tests and the layout agree on one list. */
export type Block = "doll" | "session" | "lastLine" | "camera" | "perception" | "co2" | "decision" | "reminder" | "air"
  | "transcript" | "latency" | "version" | "changes" | "compare" | "summary" | "profile";

export const SCENE_BLOCKS: Record<Scene, Block[]> = {
  0: ["doll", "co2", "decision"],
  1: ["doll", "session", "lastLine"],
  2: ["camera", "perception", "co2", "decision"],
  3: ["reminder", "co2", "air"],
  4: ["transcript", "latency"],
  5: ["compare", "summary", "profile", "version", "changes"],
};

/* Words */

export const MODE_TEXT: Record<string, string> = { focus: "Focus mode", buddy: "Buddy mode" };

const ACTIVITY_TEXT: Record<string, string> = {
  screen_study: "Looking at the screen", screen_reading: "Reading the screen", screen_typing: "Typing",
  paper_study: "Working on paper", pause: "Paused", away: "Away from the desk", unknown: "Not sure yet",
};
const TARGET_TEXT: Record<string, string> = { verified: "You", tracked: "You", unknown: "Not confirmed" };
const FACE_TEXT: Record<string, string> = {
  smile: "Smiling", brow_furrow: "Frowning", mouth_open: "Surprised", neutral: "Neutral",
};

/** The model's five classes, as the viewer reads them. */
export const CLASS_TEXT: Record<ModelAction, string> = {
  silent: "Stay quiet", ventilate: "Open the window", short_rest: "Short break", wrapup: "Wrap up", selfcheck: "Self-check",
};

/** A decision's action and variant in words. */
export function actionText(action: string | null | undefined, variant?: string | null): string {
  if (!action) return "—";
  if (action === "suggest_break" && variant && own(CLASS_TEXT, variant)) return own(CLASS_TEXT, variant)!;
  if (own(CLASS_TEXT, action)) return own(CLASS_TEXT, action)!;
  if (action === "suggest_break") return "Suggest a break";
  if (action === "suggest_wrapup") return CLASS_TEXT.wrapup;
  if (action === "deferred") return "Wait for later";
  return "Another action";
}

export const CHANNEL_TEXT: Record<string, string> = { display: "Screen", gesture: "Raise hand", sound: "Chime", voice: "Voice" };
const CHANNEL_ORDER = ["display", "gesture", "sound", "voice"];

const SUPPRESS_TEXT: Record<string, string> = {
  interaction_mode_focus: "Focus mode keeps it silent",
  voice_disabled: "Voice is off",
  voice_cache_missing: "No recording for this line",
  not_initialized: "Not set up on the board",
  board_unconfigured: "No board configured",
  board_offline: "Board offline",
  timeout: "Timed out",
  interrupted: "Service stopped",
  no_planned_outputs: "Nothing planned",
};

/** Why a rule, not the model, decided; unknown codes get one general line. */
const RULE_TEXT: Record<string, string> = {
  person_stale: "Waiting for a fresh reading",
  not_in_pause: "Only speaks up in a pause",
  rejection_cooldown: "Just declined, cooling down",
  repeated_rejection_cooldown: "Declined twice, waiting longer",
  pause_too_short: "Pause too short",
  suggestion_spacing: "Too soon after the last one",
  session_limit: "Enough reminders this session",
  same_pause: "Already asked in this pause",
  conversation_active: "In a conversation",
  state_engaged: "You are engaged",
  state_away: "You are away",
  state_unknown: "Not sure what you are doing",
};
export const ruleText = (code: string) => own(RULE_TEXT, code) ?? "Decided by a rule";

/** The doll's eyes: `expression:<name>` in a screen action's detail. */
const EYES_TEXT: Record<string, string> = {
  blink: "Blinking", happy: "Happy", tired: "Tired", listening: "Listening", focus: "Focus mode", buddy: "Buddy mode",
};

/* Numbers */

/** 1,210 ppm style: thousands separator, no decimals. */
export const ppm = (value: number) => Math.round(value).toLocaleString("en-US");

/** mm:ss under an hour, h:mm:ss above; negative reads as 0:00. */
export function clock(ms: number): string {
  const total = Math.max(0, Math.floor(ms / 1000));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const pad = (n: number) => String(n).padStart(2, "0");
  return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
}

/** 「1.8 s」 or 「640 ms」. */
export function latency(ms: number): string {
  return ms < 1000 ? `${Math.round(ms)} ms` : `${(ms / 1000).toFixed(1)} s`;
}

export const pct = (p: number) => `${(p * 100).toFixed(0)}%`;

/* Session */

export interface SessionView {
  active: boolean;
  startedMs: number | null;
  elapsedMs: number | null;
  goalMs: number | null;
  note: string | null;
  phase: string | null;
}

const num = (value: unknown): number | null => (typeof value === "number" && Number.isFinite(value) ? value : null);
const str = (value: unknown): string | null => (typeof value === "string" && value !== "" ? value : null);

export function sessionOf(snapshot: Snapshot | null): SessionView {
  if (!snapshot?.session_id) return { active: false, startedMs: null, elapsedMs: null, goalMs: null, note: null, phase: null };
  return {
    active: true,
    startedMs: num(snapshot.started_ms),
    elapsedMs: num(snapshot.state?.continuous_ms),
    goalMs: num(snapshot.state?.goal_ms),
    note: str(snapshot.note),
    phase: str(snapshot.phase),
  };
}

export function sessionElapsed(session: SessionView, now: number): number | null {
  return session.elapsedMs ?? (session.phase === "active" && session.startedMs !== null ? now - session.startedMs : null);
}

/**
 * The goal's words. Before the goal: 「/ 25 min」 beside the header clock, 「25 min goal」 in the Session card.
 * Once elapsed reaches the goal the clock keeps counting and the goal reads as met, so 46:02 never sits next to
 * 「/ 25 min」 as if something were wrong. Null without a goal.
 */
export function goalText(elapsedMs: number | null, goalMs: number | null, place: "header" | "card"): { text: string; met: boolean } | null {
  if (goalMs === null || goalMs <= 0) return null;
  const minutes = Math.round(goalMs / 60_000);
  const met = elapsedMs !== null && elapsedMs >= goalMs;
  if (met) return { text: place === "header" ? ` · ${minutes} min goal met` : `${minutes} min goal met`, met };
  return { text: place === "header" ? ` / ${minutes} min` : `${minutes} min goal`, met };
}

/** Share of the goal for the progress bar, held at full once the goal is met. */
export const goalShare = (elapsedMs: number | null, goalMs: number | null) =>
  elapsedMs !== null && goalMs ? Math.min(1, Math.max(0, elapsedMs / goalMs)) : null;

export const PHASE_TEXT: Record<string, string> = { active: "Studying", paused: "Paused", break: "On a break" };

/* Perception */

export interface PerceptionView { person: string; looking: string; face: string; online: boolean }

export function perceptionOf(snapshot: Snapshot | null): PerceptionView | null {
  const raw = snapshot?.state?.perception;
  if (!raw || typeof raw !== "object") return null;
  const p = raw as Record<string, unknown>;
  if (p.online === false) return null;
  const activity = str(p.activity) ?? "unknown";
  const target = str(p.target_status) ?? "unknown";
  const face = str(p.facial_expression);
  return {
    person: own(TARGET_TEXT, target) ?? "Not confirmed",
    looking: own(ACTIVITY_TEXT, activity) ?? "Not sure yet",
    face: face && p.expression_valid !== false ? own(FACE_TEXT, face) ?? "—" : "—",
    online: true,
  };
}

/* Data origin and demo profile */

export interface Origin { demo: boolean; simulated: boolean; replay: boolean }

export function originOf(health: Health | null, snapshot: Snapshot | null, shown: {
  decision?: DecisionRecord | null; readings?: Reading[]; videoReplay?: boolean;
  /** The finished session whose summary is on screen. */
  record?: Pick<SessionRecord, "config_profile" | "contains_simulated_data" | "contains_replay_data"> | null;
} = {}): Origin {
  const slots = Object.values({ ...health?.slots, ...snapshot?.slots });
  return {
    demo: health?.config_profile === "demo" || shown.decision?.config_profile === "demo" || shown.record?.config_profile === "demo",
    simulated: !!shown.decision?.contains_simulated_data || !!shown.record?.contains_simulated_data || !!shown.readings?.some((r) => r.origin === "simulated")
      || slots.some((slot) => slot.source === "simulated" || slot.data_origin === "simulated"),
    replay: !!shown.videoReplay || !!shown.decision?.contains_replay_data || !!shown.record?.contains_replay_data
      || isReplay(snapshot?.state?.perception as Record<string, unknown> | null | undefined),
  };
}

/* The doll's screen */

export type Eyes = "blink" | "happy" | "tired";
export interface ScreenView {
  /** Two text lines, or null when it shows eyes. */
  lines: [string, string] | null;
  /** The sketch to draw for eyes; the name the screen is showing is in `label`. */
  eyes: Eyes | null;
  label: string;
}

/** Last acknowledged OLED output. The service cannot report what is on the physical display now. */
export function screenOf(actions: ActionRecord[]): ScreenView | null {
  const latest = actions
    .filter((a) => a.target === "oled" && a.result === "ok" && a.detail !== null)
    .sort((a, b) => b.tsMs - a.tsMs)[0];
  if (!latest?.detail) return null;
  const detail = latest.detail.trim();
  const name = /^expression:(.+)$/.exec(detail)?.[1] ?? detail.toLowerCase();
  const label = own(EYES_TEXT, name);
  if (label || detail.startsWith("expression:")) {
    const eyes: Eyes | null = name === "blink" || name === "happy" || name === "tired" ? name : null;
    return { lines: null, eyes, label: label ?? "Expression" };
  }
  const [first = "", second = ""] = latest.detail.split("\n");
  return { lines: [first, second], eyes: null, label: "Text" };
}

/* Decisions */

export interface ProbabilityBar { action: ModelAction; label: string; p: number; top: boolean }

export function probabilityBars(probabilities: Probabilities | null): ProbabilityBar[] {
  if (!probabilities) return [];
  const top = topAction(probabilities);
  return MODEL_ACTIONS.filter((a) => probabilities[a] !== undefined)
    .map((action) => ({ action, label: CLASS_TEXT[action], p: probabilities[action]!, top: action === top }));
}

export interface DecisionView {
  id: string;
  tsMs: number;
  headline: string;
  quiet: boolean;
  bars: ProbabilityBar[];
  /** When a rule decided before the model: why, in words. */
  rule: string | null;
  modelVersion: string | null;
}

export function decisionProbabilities(d: DecisionRecord): Probabilities | null {
  return readProbabilities(d.personalized_probabilities) ?? readProbabilities(d.probabilities) ?? readProbabilities(d.base_probabilities);
}

export function decisionOf(d: DecisionRecord | null): DecisionView | null {
  if (!d) return null;
  const quiet = d.action === "silent" || d.action === "deferred";
  const bars = probabilityBars(decisionProbabilities(d));
  const code = d.hard_rule ?? (bars.length ? null : d.rule);
  return {
    id: d.decision_id, tsMs: d.ts_ms, headline: actionText(d.action, d.variant), quiet, bars,
    rule: code ? ruleText(code) : null, modelVersion: d.model_version ?? null,
  };
}

export const newest = (decisions: DecisionRecord[] | null) =>
  decisions && decisions.length ? [...decisions].sort((a, b) => b.ts_ms - a.ts_ms)[0] : null;

/** The newest decision that asked for something (not silent, not deferred). */
export function newestReminder(decisions: DecisionRecord[] | null): DecisionRecord | null {
  return newest((decisions ?? []).filter((d) => d.action !== "silent" && d.action !== "deferred"));
}

/** A shadow or uneventful decision should not replace a real attempt in the break scene. */
export function latestReminderAttempt(decisions: DecisionRecord[]): DecisionRecord | null {
  return newestReminder(decisions.filter((d) => d.emitted || outputAuditOf(d as unknown as Record<string, unknown>)));
}

export interface ChannelRow { kind: string; label: string; sent: boolean; why: string | null }

export interface ReminderView {
  id: string;
  tsMs: number;
  headline: string;
  mode: string | null;
  /** Every planned channel in fixed order, sent or held back with a reason. Empty for records without the audit. */
  channels: ChannelRow[];
  response: { text: string; how: string | null; tsMs: number | null } | null;
  co2AtDecision: number | null;
}

export function channelRows(audit: OutputAudit | null): ChannelRow[] {
  if (!audit) return [];
  const kinds = [...new Set([...audit.planned, ...audit.delivered, ...audit.suppressed.map((s) => s.kind)])]
    .sort((a, b) => rank(a) - rank(b));
  return kinds.map((kind) => {
    const held = audit.suppressed.find((s) => s.kind === kind);
    const sent = audit.delivered.includes(kind);
    return {
      kind, label: own(CHANNEL_TEXT, kind) ?? "Other", sent,
      why: sent ? null : held ? own(SUPPRESS_TEXT, held.reason) ?? "Held back" : "Not sent yet",
    };
  });
}
const rank = (kind: string) => {
  const i = CHANNEL_ORDER.indexOf(kind);
  return i === -1 ? CHANNEL_ORDER.length : i;
};

export function reminderOf(d: DecisionRecord | null, actions: ActionRecord[] = [], groups: GroupRecord[] = []): ReminderView | null {
  if (!d) return null;
  const answer = d.feedback === "accept" ? "Accepted" : d.feedback === "wait" ? "Not now" : null;
  const how = d.feedback_source === "voice" ? "by voice" : d.feedback_source === "panel" ? "on the panel" : null;
  const records = actions.filter((a) => a.decisionId === d.decision_id);
  const recovery = airRecoveryOf(d, records);
  // The service's decision audit spans all groups, including the later fresh-air cue.
  const original = groupActions(records, groups.filter((g) => g.decisionId === d.decision_id))
    .filter((g) => recovery === null || (g.groupId !== recovery.groupId && g.tsMs < recovery.tsMs)).at(-1);
  const audit = original?.audit ?? (recovery === null ? outputAuditOf(d as unknown as Record<string, unknown>) : null);
  return {
    id: d.decision_id, tsMs: d.ts_ms, headline: actionText(d.action, d.variant),
    mode: d.interaction_mode ? own(MODE_TEXT, d.interaction_mode) ?? null : null,
    channels: channelRows(audit),
    response: answer ? { text: answer, how, tsMs: d.feedback_ts_ms ?? null } : null,
    co2AtDecision: num(d.snapshot?.co2_ppm),
  };
}

/* Air */

export interface AirView { now: number | null; peak: number | null; high: boolean; recovered: boolean; sinceMs: number | null }

/** The service logs this cue against the accepted ventilation decision when it detects recovery. */
export function airRecoveryOf(decision: DecisionRecord | null, actions: ActionRecord[]): ActionRecord | null {
  if (decision?.variant !== "ventilate" || decision.feedback !== "accept" || decision.feedback_ts_ms == null) return null;
  const acceptedAt = decision.feedback_ts_ms;
  return actions.find((a) => a.decisionId === decision.decision_id && a.target === "oled"
    && a.tsMs >= acceptedAt && /^CO2 \d+ ppm\nFresh air$/.test(a.detail ?? "")) ?? null;
}

export function airOf(readings: Reading[], sinceMs: number | null, current: number | null, high: boolean, recovered: boolean): AirView {
  const window = sinceMs === null ? [] : readings.filter((r) => r.co2 !== null && r.ts >= sinceMs);
  const peak = window.length ? Math.max(...window.map((r) => r.co2!)) : null;
  return { now: current, peak, high, recovered: current !== null && !high && recovered, sinceMs };
}

/* Conversation */

/** A reply split into sentences; the unfinished tail is held back until it ends or the reply is final. */
export function sentences(text: string, final: boolean): string[] {
  const parts = text.match(/[^.!?]+[.!?]+["')\]]*\s*|[^.!?]+$/g) ?? [];
  const out = parts.map((p) => p.trim()).filter(Boolean);
  if (!final && out.length && !/[.!?]["')\]]*$/.test(out[out.length - 1])) out.pop();
  return out;
}

export interface ChatLine { turn: number; user: string | null; reply: string[]; latencyMs: number | null; running: boolean }

export function chatLines(turns: ConvTurn[]): ChatLine[] {
  return turns.map((t) => ({
    turn: t.turn,
    user: t.user.trim() ? t.user.trim() : null,
    reply: sentences(t.pieces.join(""), t.assistantFinal || t.status !== "running"),
    latencyMs: num(t.timings?.first_audio_ms ?? null),
    running: t.status === "running",
  }));
}

/* Decision model versions */

/** 「mvp+p4」 reads 「v4」 and the base 「Base」; any other name is shown as it is. */
export function versionName(version: string, base: string | null, ordinal: number | null = null): string {
  if (version === base) return "Base";
  if (ordinal !== null) return `v${ordinal}`;
  const match = /\+p(\d+)$/.exec(version);
  if (match) return `v${match[1]}`;
  return version;
}

export interface VersionStep {
  from: string;
  to: string;
  fromLabel: string;
  toLabel: string;
  newLabels: number;
  changes: ChangeLine[];
  replay: { interruptions: [number, number]; agreements: [number, number]; labels: number } | null;
}

const CONTEXT_TEXT: Record<string, string> = {
  bias: "Overall", early: "Early in a session", near: "Near your usual length", over: "Past your usual length",
  co2_normal: "Fresh air", co2_high: "CO₂ high", co2_rising: "CO₂ rising", energy_low: "Low energy",
  energy_normal: "Normal energy", energy_unknown: "Energy not reported", focus: "Focus mode", buddy: "Buddy mode",
  tired: "Looking tired", not_tired: "Not looking tired", morning: "Morning", afternoon: "Afternoon", evening: "Evening",
};

export interface ChangeLine { where: string; what: string; deltaPp: number }

/**
 * A change in the screen's own words: the situation, the action under the same name as on the bars, and the shift in
 * percentage points. The service's `en` sentence names the model classes (「ventilate」), which the bars do not.
 */
function changeLine(change: { context: string; action: string; deltaPp: number }): ChangeLine {
  return {
    where: own(CONTEXT_TEXT, change.context) ?? "In one situation",
    what: own(CLASS_TEXT, change.action) ?? "Another action",
    deltaPp: change.deltaPp,
  };
}

/** 「+12.0」 / 「−3.2」 with a true minus sign. */
export function signedPp(value: number): string {
  const fixed = Math.abs(value).toFixed(1);
  if (Number(fixed) === 0) return "0.0";
  return `${value > 0 ? "+" : "−"}${fixed}`;
}

/**
 * The step to the version in use: its parent → it, with the new labels, the top three changes and the replay on the
 * same labels. Null without a personal version.
 */
export function versionStep(versions: ModelVersions | null): VersionStep | null {
  if (!versions?.current) return null;
  const list = versions.versions;
  const current = list.find((v) => v.version === versions.current);
  if (!current) return null;
  const index = list.indexOf(current);
  const parent: ModelVersion | undefined = (current.parent && list.find((v) => v.version === current.parent)) || list[index - 1];
  if (!parent) return null;
  const base = list[0]?.version ?? null;
  return {
    from: parent.version, to: current.version,
    fromLabel: versionName(parent.version, base, parent.ordinal), toLabel: versionName(current.version, base, current.ordinal),
    newLabels: current.newLabels,
    changes: current.changes.slice(0, 3).map(changeLine),
    replay: current.before && current.after ? {
      interruptions: [current.before.falseInterruptions, current.after.falseInterruptions],
      agreements: [current.before.agreements, current.after.agreements],
      labels: current.after.labels,
    } : null,
  };
}

/**
 * The situation to replay under both versions: the newest reminder (the moment the video talks about), or the
 * newest decision when there was none.
 */
export function compareTarget(decisions: DecisionRecord[] | null): DecisionRecord | null {
  return newestReminder(decisions) ?? newest(decisions);
}

export interface CompareColumn { label: string; headline: string; quiet: boolean; bars: ProbabilityBar[]; rule: string | null }

export function compareColumn(side: CompareSide, label: string): CompareColumn {
  const bars = probabilityBars(side.probabilities);
  return {
    label, headline: actionText(side.action, side.variant),
    quiet: side.action === "silent" || side.action === "deferred", bars, rule: side.rule && !bars.length ? ruleText(side.rule) : null,
  };
}

/* Status line */

/**
 * One short English line when the view cannot show live data; null when all is well. Never the error text itself:
 * no codes, paths or stack traces reach the recording.
 */
export function statusLine(input: { healthOk: boolean; healthError: boolean; stream: "open" | "connecting" | "retrying"; dataError?: boolean }): string | null {
  if (input.healthError && !input.healthOk) return "Can't reach StudyMate. Retrying…";
  if (input.healthError) return "StudyMate isn't answering. Showing the last reading.";
  if (input.stream === "retrying") return "Reconnecting to live updates…";
  if (!input.healthOk) return "Connecting to StudyMate…";
  if (input.dataError) return "Some study data is unavailable.";
  return null;
}

/* Conversation layout */

/** Turns kept on screen in scene 4; older ones are faded out at the top of the list, never cut through a line. */
export const TRANSCRIPT_TURNS = 4;
/** A reply this long (characters) is set a step smaller so the latest turn fits whole. */
export const LONG_REPLY = 220;

/**
 * Which turns to fade out: the list is bottom-anchored, so a turn whose top lies above the list's top edge
 * (a negative offset) would be cut; it goes whole instead. The newest turn always stays.
 */
export function goneTurns(tops: number[]): boolean[] {
  return tops.map((top, i) => i < tops.length - 1 && top < 0);
}

/* After the session: its summary and the profile entries it added or changed */

export interface ProfileItemView {
  id: string;
  text: string;
  /** "In use" or "Still checking"; retired entries are never listed. */
  status: string;
  active: boolean;
  /** "New" or "Updated" from the proposal's action; empty for older proposals without one. */
  change: string;
  /** The entry's sample count, in words: "based on 4 observations". */
  basis: string;
}

export interface AfterSessionView {
  /** The summary text, or null while there is none to show. */
  summary: string | null;
  /** Shown in place of the summary when there is none. */
  summaryEmpty: string;
  /** Effective study time of that session, "42 min studied". */
  studied: string | null;
  profile: ProfileItemView[];
  /** Shown in place of the profile list when it is empty. */
  profileEmpty: string;
}

export const SUMMARY_PENDING = "Summary appears after the session ends";
export const PROFILE_PENDING = "Profile updates appear after the session ends";
/** A summary longer than this (characters; Chinese, other scripts) is set a step smaller so it stays whole. */
export const LONG_SUMMARY = { zh: 70, other: 140 } as const;

export function isLongSummary(text: string): boolean {
  return text.length > (isChinese(text) ? LONG_SUMMARY.zh : LONG_SUMMARY.other);
}
/** Profile entries listed at most (two lines each fit the row); the most recently changed first. */
export const PROFILE_ITEMS = 2;

const PROFILE_STATUS_TEXT: Record<string, string> = { active: "In use", watching: "Still checking" };

/**
 * The finished session's summary (written by the model or by the template; the view does not say which) and the
 * profile entries its accepted proposals added or changed, as they stand now, in use or still being checked.
 */
export function afterSessionOf(record: SessionRecord | null, entries: ProfileEntry[] | null): AfterSessionView {
  const result = record?.summary ?? null;
  const text = result && (result.method === "model" || result.method === "template") ? englishFirst(result.summary_en, result.summary) : "";
  const studiedMs = result?.effective_ms ?? record?.time?.effective_ms ?? null;
  const changes = changesOf(record);
  const profile = (entries ?? [])
    .filter((e) => changes.has(e.entry_id) && own(PROFILE_STATUS_TEXT, e.status) !== undefined && englishFirst(e.text_en, e.text))
    .sort((a, b) => b.updated_ms - a.updated_ms)
    .slice(0, PROFILE_ITEMS)
    .map((e): ProfileItemView => {
      const n = Number.isInteger(e.sample_count) && e.sample_count >= 0 ? e.sample_count : null;
      return {
        id: e.entry_id,
        text: englishFirst(e.text_en, e.text),
        status: PROFILE_STATUS_TEXT[e.status],
        active: e.status === "active",
        change: changes.get(e.entry_id) ?? "",
        basis: n === null ? "" : `based on ${n} ${n === 1 ? "observation" : "observations"}`,
      };
    });
  return {
    summary: text || null,
    summaryEmpty: result?.method === "skipped" ? "Too short for a summary" : SUMMARY_PENDING,
    studied: record && result && typeof studiedMs === "number" && studiedMs > 0 ? `${Math.max(1, Math.round(studiedMs / 60_000))} min studied` : null,
    profile,
    profileEmpty: result && entries !== null ? "No profile changes this session" : PROFILE_PENDING,
  };
}

/** The English text when the service gave a non-empty one, otherwise the Chinese original. */
export function englishFirst(english: string | null | undefined, chinese: string | null | undefined): string {
  return (typeof english === "string" && english.trim()) || (typeof chinese === "string" ? chinese.trim() : "");
}

/**
 * The entries the session's accepted proposals created or updated, with "New" or "Updated" (created wins when both
 * happened). Unchanged and retired outcomes are left out; older proposals without an action keep their entry
 * without a word for the change.
 */
function changesOf(record: SessionRecord | null): Map<string, string> {
  const changes = new Map<string, string>();
  for (const p of record?.profile_proposals ?? []) {
    if (p.status !== "accepted" || typeof p.entry_id !== "string") continue;
    const action = p.action ?? null;
    if (action === "created") changes.set(p.entry_id, "New");
    else if (action === "updated") { if (changes.get(p.entry_id) !== "New") changes.set(p.entry_id, "Updated"); }
    else if (action === null && !changes.has(p.entry_id)) changes.set(p.entry_id, "");
  }
  return changes;
}

/** Whether text is mostly Chinese, so it can be marked lang="zh" inside the English view. */
export function isChinese(text: string): boolean {
  return /[\u3400-\u9fff]/.test(text);
}
