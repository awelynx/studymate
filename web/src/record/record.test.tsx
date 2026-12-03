import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import recordCss from "./record.css?raw";
import { ApiError, api } from "../api/client";
import { RecordScreen, type RecordData } from "./RecordScreen";
import {
  SCENES, SCENE_BLOCKS, airOf, goneTurns, airRecoveryOf, goalShare, goalText, applyKey, channelRows, chatLines, compareColumn, decisionOf, isRecordHash, originOf,
  latestReminderAttempt, perceptionOf, reminderOf, screenOf, sentences, sessionOf, statusLine, versionName, versionStep, type Scene,
  afterSessionOf, SUMMARY_PENDING, PROFILE_PENDING, isLongSummary, PROFILE_ITEMS,
} from "./model";
import { initialScene, loadLatestEndedRecord } from "./RecordView";
import { parseHash } from "../lib/route";
import { adaptVersions } from "../lib/decisionModel";
import type { ConsolidationRecord, DecisionRecord, Health, ProfileEntry, SessionRecord, Snapshot } from "../api/types";
import type { ActionRecord } from "../lib/actions";

const T = 1_800_000_000_000;
const MIN = 60_000;
const text = (html: string) => html.replace(/<[^>]+>/g, " ").replace(/&#x27;/g, "'").replace(/&gt;/g, ">").replace(/\s+/g, " ");

const decision = (over: Partial<DecisionRecord>): DecisionRecord => ({
  decision_id: "d1", session_id: "s1", ts_ms: T - 5 * MIN, mode: "live", interaction_mode: "focus", candidate: "pause_check",
  action: "silent", variant: null, score: null, rule: null, benefit: null, acceptance_probability: null, config_version: "c",
  snapshot: { co2_ppm: 900, state: "engaged", continuous_ms: 20 * MIN }, reason: "", emitted: false, contains_simulated_data: false,
  personalized_probabilities: { silent: 0.82, ventilate: 0.09, short_rest: 0.05, wrapup: 0.02, selfcheck: 0.02 },
  model_version: "mvp+p4", ...over,
});
const quiet = decision({});
const reminder = decision({
  decision_id: "d2", ts_ms: T - 3 * MIN, interaction_mode: "buddy", action: "suggest_break", variant: "ventilate",
  snapshot: { co2_ppm: 1210, state: "pause", continuous_ms: 32 * MIN },
  personalized_probabilities: { silent: 0.12, ventilate: 0.71, short_rest: 0.1, wrapup: 0.04, selfcheck: 0.03 },
  planned_outputs: ["display", "gesture", "sound", "voice"], delivered_outputs: ["display", "gesture", "sound", "voice"], suppressed_outputs: [],
  feedback: "accept", feedback_source: "voice", feedback_ts_ms: T - 2.5 * MIN,
});

const versionsWire = {
  current_version: "mvp+p4",
  versions: [
    { version: "mvp", kind: "base" },
    { version: "mvp+p3", kind: "linear", parent_version: "mvp", created_ms: T - 86_400_000, new_labels: 9, changes: [] },
    {
      version: "mvp+p4", ordinal: 4, kind: "linear", parent_version: "mvp+p3", created_ms: T, new_labels: 18,
      before: { log_loss: 0.91, false_interruptions: 4, agreements: 41, labels: 60, silent_labels: 21 },
      after: { log_loss: 0.87, false_interruptions: 2, agreements: 45, labels: 60, silent_labels: 21 },
      changes: [
        { context: "co2_rising", action: "ventilate", delta_pp: 12.04, en: "CO₂ rising: ventilate +12.0 percentage points.", zh: "x" },
        { context: "focus", action: "silent", delta_pp: 6.5, en: "", zh: "x" },
        { context: "evening", action: "short_rest", delta_pp: -3.21, en: "Evening: short rest -3.2 percentage points.", zh: "x" },
      ],
    },
  ],
  last_update: null,
};

const actions: ActionRecord[] = [{
  id: "a1", seq: 3, tsMs: T - MIN, target: "oled", kind: "display", trigger: "decision", decisionId: null, groupId: null,
  result: "ok", error: null, durationMs: 40, detail: "expression:happy", timeoutMs: null, requestId: null, audit: null, raw: null,
}];

const snapshot: Snapshot = {
  session_id: "s1", started_ms: T - 12 * MIN, phase: "active", note: "Signals", mode: "live", profile_version: null,
  state: { goal_ms: 25 * MIN, co2_high: false, perception: { activity: "screen_study", target_status: "verified", facial_expression: "neutral", online: true } },
  pending_probes: [], slots: {},
};

const summaryOf = (method: ConsolidationRecord["method"], summary: string): ConsolidationRecord => ({
  session_id: "s0", created_ms: T - 30 * MIN, effective_ms: 42 * MIN,
  statistics: {} as ConsolidationRecord["statistics"], summary, method, error: null, model_elapsed_ms: null, contains_simulated_data: false,
});
const sessionRecord = (over: Partial<SessionRecord> = {}): SessionRecord => ({
  session_id: "s0", started_ms: T - 80 * MIN, ended_ms: T - 31 * MIN, timezone: "America/New_York", goal_minutes: 45, note: null,
  mode: "live", data_origin: "real", contains_simulated_data: false, time: { effective_ms: 42 * MIN } as SessionRecord["time"],
  environment: {} as SessionRecord["environment"], decisions: [], probes: [],
  summary: summaryOf("model", "Studied signals for 42 minutes with one break. Accepted the window reminder."),
  profile_proposals: [
    { proposal_id: "p1", entry_id: "e1", status: "accepted", reason: null, action: "created" },
    { proposal_id: "p2", entry_id: "e2", status: "accepted", reason: null, action: "updated" },
    { proposal_id: "p3", entry_id: "e3", status: "accepted", reason: null, action: "retired" },
    { proposal_id: "p4", entry_id: null, status: "rejected", reason: "missing_evidence", action: null },
  ],
  config_version: "c", profile_version: "p", quality: {} as SessionRecord["quality"], ...over,
});
const entry = (over: Partial<ProfileEntry>): ProfileEntry => ({
  entry_id: "e1", text: "Opens the window when CO₂ climbs past 1,200 ppm", category: "habit", evidence: ["d2", "d7"], sample_count: 4,
  source: "consolidation", status: "active", created_ms: T - 31 * MIN, updated_ms: T - 31 * MIN, ...over,
});
const profileEntries: ProfileEntry[] = [
  entry({}),
  entry({ entry_id: "e2", text: "Prefers short breaks in the evening", category: "preference", sample_count: 2, status: "watching",
    created_ms: T - 86_400_000, updated_ms: T - 31 * MIN - 1 }),
  entry({ entry_id: "e3", text: "Studies best before noon", status: "retired" }),
  entry({ entry_id: "e9", text: "Untouched by this session", status: "active" }),
];

function fullData(over: Partial<RecordData> = {}): RecordData {
  const readings = Array.from({ length: 20 }, (_, i) => ({ id: `r${i}`, ts: T - (19 - i) * 30_000, co2: 900 + i * 15, temperature: 22, humidity: 40 }));
  const versions = adaptVersions(versionsWire);
  const step = versionStep(versions);
  return {
    now: T,
    session: sessionOf(snapshot),
    mode: "Buddy mode",
    screen: screenOf(actions),
    lastLine: { user: "Let's study signals for twenty-five minutes.", reply: "Twenty-five minutes on signals. Starting now." },
    perception: perceptionOf(snapshot),
    camera: { node: null, state: null },
    readings,
    air: airOf(readings, reminder.ts_ms, 1185, true, false),
    decision: decisionOf(quiet),
    reminder: reminderOf(reminder),
    chat: chatLines([{ turn: 1, user: "How long have I studied today?", userFinal: true, pieces: ["Fifty-two minutes in two sessions."],
      assistantFinal: true, status: "completed", timings: { first_audio_ms: 1820 } }]),
    engine: "local",
    step,
    compare: {
      left: compareColumn({ version: "mvp+p3", action: "silent", variant: null, rule: null, probabilities: { silent: 0.6, ventilate: 0.3 } }, "v3"),
      right: compareColumn({ version: "mvp+p4", action: "suggest_break", variant: "ventilate", rule: null, probabilities: { silent: 0.2, ventilate: 0.7 } }, "v4"),
      same: false, situation: "CO₂ 1,210 ppm · paused",
    },
    compareState: "ready",
    after: afterSessionOf(sessionRecord(), profileEntries),
    origin: { demo: false, simulated: false, replay: false },
    status: null,
    ...over,
  };
}

const blocksIn = (html: string) => [...html.matchAll(/data-block="([^"]+)"/g)].map((m) => m[1]);
const render = (scene: Scene, data = fullData(), help = false) => renderToStaticMarkup(<RecordScreen scene={scene} help={help} data={data} />);

describe("route", () => {
  it("opens the recording view only on #/record", () => {
    expect(isRecordHash("#/record")).toBe(true);
    expect(isRecordHash("#/record/")).toBe(true);
    expect(isRecordHash("#/record?scene=3")).toBe(true);
    expect(isRecordHash("#/")).toBe(false);
    expect(isRecordHash("")).toBe(false);
    expect(isRecordHash("#/recording")).toBe(false);
    expect(isRecordHash("#/?focus=section:record")).toBe(false);
  });

  it("is not a panel page: the dashboard route does not know it", () => {
    expect(parseHash("#/record")).toEqual({ focus: null });
  });

  it("can open on a scene for rehearsal, and falls back to the overview", () => {
    expect(initialScene("#/record?scene=3")).toBe(3);
    expect(initialScene("#/record")).toBe(0);
    expect(initialScene("#/record?scene=9")).toBe(0);
    expect(initialScene("#/record?scene=")).toBe(0);
  });
});

describe("keys", () => {
  const start = { scene: 0 as Scene, help: false };
  it("switches scenes with 0–5 only", () => {
    expect(applyKey(start, "3")).toEqual({ scene: 3, help: false });
    expect(applyKey({ scene: 3, help: false }, "0")).toEqual({ scene: 0, help: false });
    expect(applyKey(start, "6")).toBeNull();
    expect(applyKey(start, "a")).toBeNull();
    expect(applyKey(start, "0")).toBeNull();
  });

  it("leaves browser shortcuts alone", () => {
    expect(applyKey(start, "1", { meta: true })).toBeNull();
    expect(applyKey(start, "1", { ctrl: true })).toBeNull();
    expect(applyKey(start, "?", { alt: true })).toBeNull();
  });

  it("toggles help with ?, closes it with Escape, and a scene key closes it too", () => {
    const open = applyKey(start, "?")!;
    expect(open.help).toBe(true);
    expect(applyKey(open, "?")!.help).toBe(false);
    expect(applyKey(open, "Escape")!.help).toBe(false);
    expect(applyKey(start, "Escape")).toBeNull();
    expect(applyKey(open, "2")).toEqual({ scene: 2, help: false });
  });
});

describe("scenes", () => {
  it("each scene shows exactly its own blocks", () => {
    for (const { id } of SCENES) {
      const shown = blocksIn(render(id)).filter((b) => !["mode", "clock", "demo"].includes(b));
      const expected = SCENE_BLOCKS[id];
      expect(new Set(shown), `scene ${id}`).toEqual(new Set(expected.flatMap((b) => {
        if (b === "camera") return ["camera", "perception"];
        if (b === "reminder") return ["reminder", "response"];
        if (b === "transcript") return ["transcript", "ondevice"];
        return [b];
      })));
    }
  });

  it("keeps shared blocks in the same column across scenes", () => {
    for (const scene of [0, 2, 3] as Scene[]) {
      const html = render(scene);
      const side = html.slice(html.indexOf('class="rec-side"'));
      expect(side, `scene ${scene}`).toContain('data-block="co2"');
    }
    for (const scene of [0, 1] as Scene[]) {
      const html = render(scene);
      expect(html.slice(html.indexOf('class="rec-main"'), html.indexOf('class="rec-side"'))).toContain('data-block="doll"');
    }
  });

  it("has no buttons or controls on screen", () => {
    for (const { id } of SCENES) {
      const html = render(id, fullData(), true);
      expect(html).not.toMatch(/<(button|select|input|a)\b/);
    }
  });

  it("scene 1: session time against the goal, the mode, the buddy's eyes and the last words", () => {
    const plain = text(render(1));
    expect(plain).toContain("12:00 / 25 min");
    expect(plain).toContain("25 min goal");
    expect(plain).toContain("Buddy mode");
    expect(plain).toContain("Eyes: Happy");
    expect(plain).toContain("Let's study signals for twenty-five minutes.");
    expect(plain).toContain("Twenty-five minutes on signals.");
  });

  it("scene 2: perception, CO₂ and a quiet decision with the model's probabilities", () => {
    const plain = text(render(2));
    expect(plain).toContain("Person You");
    expect(plain).toContain("Looking at the screen");
    expect(plain).toContain("Face Neutral");
    expect(plain).toContain("Stay quiet");
    expect(plain).toContain("82%");
    expect(plain).not.toContain("1,000 ppm");
  });

  it("scene 3: the reminder, its mode and channels, the answer and the air coming back", () => {
    const plain = text(render(3));
    expect(plain).toContain("Open the window");
    expect(plain).toContain("Mode Buddy mode");
    expect(plain).toMatch(/Screen.*Raise hand.*Chime.*Voice/);
    expect(plain).toContain("Accepted by voice");
    expect(plain).toContain("1,210 ppm");
  });

  it("scene 4: the conversation, the on-device mark and the time to answer", () => {
    const plain = text(render(4));
    expect(plain).toContain("How long have I studied today?");
    expect(plain).toContain("On-device");
    expect(plain).toContain("1.8 s");
    expect(text(render(4, fullData({ engine: "openai_realtime" })))).not.toContain("On-device");
  });

  it("scene 5: v3 → v4, the three changes in the screen's words, and the same moment under both", () => {
    const plain = text(render(5));
    expect(plain).toMatch(/v3 → v4/);
    expect(plain).toContain("18 new answers");
    expect(plain).toContain("Needless interruptions 4 → 2");
    expect(plain).toContain("CO₂ rising Open the window +12.0 pts");
    expect(plain).toContain("Focus mode Stay quiet +6.5 pts");
    expect(plain).toContain("Evening Short break −3.2 pts");
    expect(plain).not.toContain("ventilate");
    expect(plain).toContain("It now decides differently");
    const same = fullData();
    same.compare = { ...same.compare!, same: true };
    expect(text(render(5, same))).toContain("Same decision");
  });
});

describe("session goal", () => {
  const goal = 25 * MIN;
  it("reads 「/ 25 min」 before the goal and 「goal met」 once elapsed reaches it", () => {
    expect(goalText(12 * MIN, goal, "header")).toEqual({ text: " / 25 min", met: false });
    expect(goalText(12 * MIN, goal, "card")).toEqual({ text: "25 min goal", met: false });
    expect(goalText(goal, goal, "header")).toEqual({ text: " · 25 min goal met", met: true });
    expect(goalText(46 * MIN, goal, "card")).toEqual({ text: "25 min goal met", met: true });
    expect(goalText(46 * MIN, null, "header")).toBeNull();
  });

  it("fills the progress bar and never overflows it", () => {
    expect(goalShare(12.5 * MIN, goal)).toBe(0.5);
    expect(goalShare(46 * MIN, goal)).toBe(1);
    expect(goalShare(null, goal)).toBeNull();
  });

  it("uses the service's active time after breaks and during a pause", () => {
    const paused = sessionOf({ ...snapshot, phase: "paused", state: { goal_ms: goal, continuous_ms: 10 * MIN } });
    const data = fullData({ now: T + goal, session: paused });
    expect(text(render(1, data))).toContain("10:00 / 25 min");
    expect(text(render(4, data))).toContain("10:00 / 25 min");
  });

  it("never shows a running clock next to 「/ 25 min」 once past the goal", () => {
    const past = fullData({ session: { ...sessionOf(snapshot), startedMs: T - (46 * MIN + 2000) } });
    const header = text(render(4, past));
    expect(header).toContain("46:02");
    expect(header).toContain("25 min goal met");
    expect(header).not.toContain("/ 25 min");
    const card = render(1, past);
    expect(text(card)).toContain("25 min goal met");
    expect(text(card)).not.toContain("/ 25 min");
    expect(card).toContain("transform:scaleX(1)");
    expect(card).toContain('aria-label="Goal met"');
    // Before the goal both keep the target beside the clock.
    expect(text(render(4))).toContain("12:00 / 25 min");
    expect(text(render(1))).toContain("25 min goal");
  });
});

describe("header clock", () => {
  const headerOf = (html: string) => html.slice(0, html.indexOf("</header>"));
  it("sits in the header in every scene, scene 1 included, and the Session card has no clock of its own", () => {
    for (const { id } of SCENES) {
      const html = render(id);
      expect(headerOf(html), `scene ${id}`).toContain('data-block="clock"');
      expect(html.match(/class="rec-clock num/g)?.length, `scene ${id}`).toBe(1);
    }
    const card = render(1);
    const session = card.slice(card.indexOf('data-block="session"'), card.indexOf('data-block="lastLine"'));
    expect(text(session)).not.toContain("12:00");
    expect(text(session)).toContain("25 min goal");
    expect(session).toContain("rec-progress");
    expect(text(session)).toContain("Topic Signals");
  });
});

describe("accessible names", () => {
  it("names the reused OLED preview and the camera in English", () => {
    const html = render(1);
    expect(html).toContain('role="img" aria-label="Buddy&#x27;s screen: eyes happy"');
    const textScreen = fullData({ screen: { ...fullData().screen!, lines: ["Focus", "25:00"], eyes: null, label: "Text" } });
    expect(render(0, textScreen)).toContain('aria-label="Buddy&#x27;s screen showing: Focus / 25:00"');
    const camera = render(2, fullData({ camera: { node: <img alt="" />, state: null } }));
    expect(camera).toContain('role="img" aria-label="Camera view with what perception sees"');
  });
});

describe("long conversations", () => {
  const long = "Signals homework, about an hour and ten minutes, mostly on the Fourier series problems. You took both window breaks, and the second one came right after the CO₂ reading passed twelve hundred. Today you are a little ahead of that pace.";
  const turns = Array.from({ length: 6 }, (_, i) => ({
    turn: i + 1, user: `Question number ${i + 1}?`, userFinal: true, pieces: [i === 5 ? long : `Short answer ${i + 1}.`],
    assistantFinal: true, status: "completed" as const, timings: { first_audio_ms: 1500 + i * 100 },
  }));

  it("keeps the newest turns whole at the bottom and lets older ones leave through the faded top", () => {
    const html = render(4, fullData({ chat: chatLines(turns) }));
    const plain = text(html);
    expect(plain).not.toContain("Question number 2?");
    for (const n of [3, 4, 5, 6]) expect(plain).toContain(`Question number ${n}?`);
    // The whole of the latest reply, sentence by sentence, nothing trimmed.
    expect(plain).toContain("Signals homework, about an hour and ten minutes, mostly on the Fourier series problems.");
    expect(plain).toContain("the second one came right after the CO₂ reading passed twelve hundred.");
    expect(html).toContain('class="rec-turns long"');
  });

  it("fades out whole turns that run off the top, never the newest", () => {
    expect(goneTurns([-420, -12, 0, 180])).toEqual([true, true, false, false]);
    expect(goneTurns([-300])).toEqual([false]);
    expect(goneTurns([])).toEqual([]);
  });

  it("keeps the normal size for short turns", () => {
    expect(render(4)).toContain('class="rec-turns"');
  });

  it("describes the measured latency for what it is", () => {
    expect(text(render(4))).toContain("from when you stop talking to when it starts to reply");
    expect(text(render(4))).not.toContain("first word");
  });
});

describe("scene 5 reads the service's round-2 fields", () => {
  it("labels versions by ordinal and changes by delta_pp, not by name or the service's sentence", () => {
    const wire = {
      current_version: "linear-b", current_ordinal: 7, last_update: null,
      versions: [
        { version: "mvp", kind: "base", ordinal: 0 },
        { version: "linear-a", kind: "linear", ordinal: 6, parent_version: "mvp" },
        {
          version: "linear-b", kind: "linear", ordinal: 7, parent_version: "linear-a", new_labels: 5,
          changes: [{ context: "co2_high", action: "ventilate", delta_pp: 9.44, en: "CO₂ high: ventilate +1.0 percentage points.", zh: "" }],
        },
      ],
    };
    const step = versionStep(adaptVersions(wire))!;
    expect([step.fromLabel, step.toLabel]).toEqual(["v6", "v7"]);
    expect(step.changes).toEqual([{ where: "CO₂ high", what: "Open the window", deltaPp: 9.44 }]);
    const plain = text(render(5, fullData({ step })));
    expect(plain).toMatch(/v6 → v7/);
    expect(plain).toContain("CO₂ high Open the window +9.4 pts");
    expect(plain).not.toContain("+1.0");
    // A name that looks like a version number does not win over the ordinal.
    expect(versionName("mvp+p4", "mvp", 9)).toBe("v9");
  });
});

describe("scene 5: after the session", () => {
  it("shows a model summary and a template summary alike, never the method", () => {
    for (const method of ["model", "template"] as const) {
      const words = method === "model" ? "Studied signals for 42 minutes with one break." : "有效学习42.00分钟，休息1次。未发出建议。没有自评。";
      const after = afterSessionOf(sessionRecord({ summary: summaryOf(method, words) }), profileEntries);
      expect(after.summary).toBe(words);
      const html = render(5, fullData({ after }));
      const plain = text(html);
      expect(plain).toContain(words);
      expect(plain).toContain("42 min studied");
      const block = text(html.slice(html.indexOf('data-block="summary"'), html.indexOf('data-block="profile"')));
      expect(block).not.toMatch(/\b(model|template|method)\b/i);
      expect(html.includes('lang="zh"')).toBe(method === "template");
    }
  });

  it("lists only the session's entries that are in use or still being checked, with their basis in words", () => {
    const after = afterSessionOf(sessionRecord(), profileEntries);
    expect(after.profile.map((p) => p.id)).toEqual(["e1", "e2"]);
    const plain = text(render(5, fullData({ after })));
    expect(plain).toContain("Opens the window when CO₂ climbs past 1,200 ppm");
    expect(plain).toContain("In use New · based on 4 observations");
    expect(plain).toContain("Still checking Updated · based on 2 observations");
    expect(plain).not.toContain("Studies best before noon");
    expect(plain).not.toContain("Untouched by this session");
    for (const raw of ["active", "watching", "retired", "sample_count", "consolidation"]) expect(plain).not.toContain(raw);
    expect(afterSessionOf(sessionRecord(), [entry({ sample_count: 1 })]).profile[0].basis).toBe("based on 1 observation");
    // At most two, the most recently changed first.
    const three = [entry({ updated_ms: T - 3 }), entry({ entry_id: "e2", updated_ms: T - 1 }), entry({ entry_id: "e3", updated_ms: T - 2 })];
    const created = sessionRecord({ profile_proposals: ["e1", "e2", "e3"].map((id) => (
      { proposal_id: id, entry_id: id, status: "accepted" as const, reason: null, action: "created" as const })) });
    expect(afterSessionOf(created, three).profile.map((p) => p.id)).toEqual(["e2", "e3"]);
  });

  it("shows short placeholders when there is no finished session, no summary or no profile change", () => {
    const none = afterSessionOf(null, null);
    expect(none).toMatchObject({ summary: null, summaryEmpty: SUMMARY_PENDING, profile: [], profileEmpty: PROFILE_PENDING, studied: null });
    const plain = text(render(5, fullData({ after: none })));
    expect(plain).toContain("Summary appears after the session ends");
    expect(plain).toContain("Profile updates appear after the session ends");
    // Still the version, changes and comparison in their places.
    expect(blocksIn(render(5, fullData({ after: none })))).toEqual(expect.arrayContaining(["compare", "summary", "profile", "version", "changes"]));
    expect(afterSessionOf(sessionRecord({ summary: null }), profileEntries).summaryEmpty).toBe(SUMMARY_PENDING);
    expect(afterSessionOf(sessionRecord({ summary: summaryOf("skipped", "") }), []).summaryEmpty).toBe("Too short for a summary");
    expect(afterSessionOf(sessionRecord({ profile_proposals: [] }), profileEntries).profileEmpty).toBe("No profile changes this session");
    expect(afterSessionOf(sessionRecord(), null)).toMatchObject({ summary: sessionRecord().summary?.summary, profileEmpty: PROFILE_PENDING });
  });

  it("keeps a zero sample count and takes New or Updated from the proposal's action, not from timestamps", () => {
    // Timestamps say the opposite of the actions; the actions win.
    const entries = [entry({ sample_count: 0, created_ms: T - 1, updated_ms: T }),
      entry({ entry_id: "e2", sample_count: 1, created_ms: T, updated_ms: T })];
    expect(afterSessionOf(sessionRecord(), entries).profile.map(({ change, basis }) => ({ change, basis }))).toEqual([
      { change: "New", basis: "based on 0 observations" }, { change: "Updated", basis: "based on 1 observation" },
    ]);
  });

  it("leaves out unchanged outcomes, lets created win over updated, and keeps older proposals without a change word", () => {
    const proposals = (list: [string, SessionRecord["profile_proposals"][number]["action"]][]) => list.map(([entry_id, action], i) => (
      { proposal_id: `q${i}`, entry_id, status: "accepted" as const, reason: null, action }));
    const entries = [entry({ updated_ms: T - 3 }), entry({ entry_id: "e2", updated_ms: T - 2 }), entry({ entry_id: "e4", updated_ms: T - 1 })];
    const both = afterSessionOf(sessionRecord({ profile_proposals: proposals([["e1", "created"], ["e1", "updated"], ["e2", "unchanged"]]) }), entries);
    expect(both.profile.map((p) => [p.id, p.change])).toEqual([["e1", "New"]]);
    const old = afterSessionOf(sessionRecord({ profile_proposals: proposals([["e4", null]]) }), entries);
    expect(old.profile.map((p) => [p.id, p.change])).toEqual([["e4", ""]]);
    const plain = text(render(5, fullData({ after: old })));
    expect(plain).toContain("In use based on 4 observations");
    expect(plain).not.toContain("In use · ");
    const unchanged = afterSessionOf(sessionRecord({ profile_proposals: proposals([["e1", "unchanged"]]) }), entries);
    expect(unchanged.profile).toEqual([]);
    expect(unchanged.profileEmpty).toBe("No profile changes this session");
  });

  it("prefers the English summary and entry text and falls back to the Chinese ones", () => {
    const en = summaryOf("model", "有效学习42分钟。");
    const record = sessionRecord({ summary: { ...en, summary_en: "Studied for 42 minutes." } });
    const entries = [entry({ text: "开窗通常会接受", text_en: "Usually accepts opening the window" }),
      entry({ entry_id: "e2", text: "晚上更愿意短休", text_en: "  ", updated_ms: T - 31 * MIN - 1 })];
    const after = afterSessionOf(record, entries);
    expect(after.summary).toBe("Studied for 42 minutes.");
    expect(after.profile.map((p) => p.text)).toEqual(["Usually accepts opening the window", "晚上更愿意短休"]);
    expect(afterSessionOf(sessionRecord({ summary: { ...en, summary_en: null } }), []).summary).toBe("有效学习42分钟。");
    expect(afterSessionOf(sessionRecord({ summary: en }), []).summary).toBe("有效学习42分钟。");
    // A skipped record has no summary in either language.
    expect(afterSessionOf(sessionRecord({ summary: { ...summaryOf("skipped", ""), summary_en: null } }), []).summary).toBeNull();
    const html = render(5, fullData({ after }));
    expect(html).toContain("Studied for 42 minutes.");
    expect(html.match(/lang="zh"/g)?.length).toBe(1);
  });

  it("reads the most recently ended session across dates and waits if its record is unavailable", async () => {
    const old = sessionRecord({ session_id: "old", started_ms: T - 20 * 86_400_000, ended_ms: T - 19 * 86_400_000 });
    const newer = sessionRecord({ session_id: "newer", started_ms: T - 2 * MIN, ended_ms: T - MIN });
    const versions = vi.spyOn(api, "profileVersions").mockResolvedValue([
      { version: "current", session_id: null, cutoff_ms: T, frozen: false },
      { version: "running", session_id: "running", cutoff_ms: T - 1, frozen: true },
      { version: "newer", session_id: "newer", cutoff_ms: newer.started_ms, frozen: true },
      { version: "old", session_id: "old", cutoff_ms: old.started_ms, frozen: true },
    ]);
    const record = vi.spyOn(api, "record")
      .mockRejectedValueOnce(new ApiError("GET", "/records/newer", 404, "session record is not available"))
      .mockResolvedValueOnce(newer);
    try {
      await expect(loadLatestEndedRecord("running")).resolves.toBeNull();
      await expect(loadLatestEndedRecord("running")).resolves.toBe(newer);
      expect(record.mock.calls).toEqual([["newer"], ["newer"]]);
      record.mockRejectedValueOnce(new ApiError("GET", "/records/newer", 503, "unavailable"));
      await expect(loadLatestEndedRecord("running")).rejects.toMatchObject({ status: 503 });
      versions.mockResolvedValue([{ version: "old", session_id: "old", cutoff_ms: old.started_ms, frozen: true }]);
      record.mockResolvedValueOnce(old);
      await expect(loadLatestEndedRecord(null)).resolves.toBe(old);
      versions.mockResolvedValue([]);
      await expect(loadLatestEndedRecord(null)).resolves.toBeNull();
    } finally {
      record.mockRestore();
      versions.mockRestore();
    }
  });

  it("marks a demo or simulated finished session", () => {
    expect(originOf(null, null, { record: { config_profile: "demo", contains_simulated_data: true } }))
      .toEqual({ demo: true, simulated: true, replay: false });
  });
});

describe("demo and data marks", () => {
  it("shows Demo timing in the corner for the demo profile, in every scene", () => {
    const demo = fullData({ origin: originOf({ config_profile: "demo", slots: {} } as unknown as Health, null) });
    for (const { id } of SCENES) expect(text(render(id, demo))).toContain("Demo timing");
    expect(text(render(2))).not.toContain("Demo timing");
  });

  it("keeps the simulated and replay marks", () => {
    const origin = originOf(
      { config_profile: "standard", slots: { environment: { source: "simulated", data_origin: "simulated" } } } as unknown as Health,
      { ...snapshot, state: { perception: { replay: true } } },
    );
    expect(origin).toEqual({ demo: false, simulated: true, replay: true });
    const plain = text(render(0, fullData({ origin })));
    expect(plain).toContain("Simulated data");
    expect(plain).toContain("Replayed video");
  });

  it("keeps the provenance of a historical decision even with real live inputs", () => {
    expect(originOf(null, snapshot, { decision: decision({ config_profile: "demo", contains_simulated_data: true, contains_replay_data: true }) }))
      .toEqual({ demo: true, simulated: true, replay: true });
  });
});

describe("errors", () => {
  it("says one short English line and nothing from the developer side", () => {
    const status = statusLine({ healthOk: false, healthError: true, stream: "retrying" });
    expect(status).toBe("Can't reach StudyMate. Retrying…");
    const html = render(2, fullData({ status, decision: null, perception: null, readings: [], air: airOf([], null, null, false, false) }));
    const plain = text(html);
    expect(plain).toContain("Can't reach StudyMate. Retrying…");
    for (const dev of ["/health", "seq", "#", "Error", "500", "ApiError", "返回"]) expect(plain).not.toContain(dev);
    expect(statusLine({ healthOk: true, healthError: false, stream: "open" })).toBeNull();
    expect(statusLine({ healthOk: true, healthError: false, stream: "retrying" })).toBe("Reconnecting to live updates…");
    expect(statusLine({ healthOk: true, healthError: false, stream: "open", dataError: true })).toBe("Some study data is unavailable.");
  });

  it("shows calm empty states instead of raw codes", () => {
    const empty = fullData({ step: null, compare: null, compareState: "failed", chat: [], decision: null, reminder: null });
    expect(text(render(5, empty))).toContain("Couldn't replay this moment");
    expect(text(render(4, empty))).toContain("Tap the buddy to start talking");
    expect(text(render(3, empty))).toContain("No reminder yet");
  });
});

describe("model", () => {
  it("names versions for viewers", () => {
    expect(versionName("mvp+p4", "mvp")).toBe("v4");
    expect(versionName("linear-2026", "mvp", 4)).toBe("v4");
    expect(versionName("mvp", "mvp")).toBe("Base");
  });

  it("shows the last acknowledged OLED action without inventing eyes", () => {
    expect(screenOf([])).toBeNull();
    expect(text(render(1, fullData({ screen: null })))).toContain("No screen update yet");
    const text2 = screenOf([{ ...actions[0], id: "b", tsMs: T, detail: "Focus\n25:00" }, actions[0]]);
    expect(text2?.lines).toEqual(["Focus", "25:00"]);
    const failed = screenOf([{ ...actions[0], id: "b", tsMs: T, detail: "Focus\n25:00", result: "failed" }, actions[0]]);
    expect(failed?.label).toBe("Happy");
    expect(screenOf([{ ...actions[0], result: null }])).toBeNull();
    expect(screenOf([{ ...actions[0], detail: "Listening" }])).toMatchObject({ eyes: null, label: "Listening" });
  });

  it("lists channels in a fixed order with the reason one was held back", () => {
    const rows = channelRows({ planned: ["voice", "display"], delivered: ["display"], suppressed: [{ kind: "voice", reason: "interaction_mode_focus" }] });
    expect(rows.map((r) => [r.label, r.sent, r.why])).toEqual([["Screen", true, null], ["Voice", false, "Focus mode keeps it silent"]]);
  });

  it("names a rule that decided before the model, without its code", () => {
    const ruled = decisionOf(decision({ personalized_probabilities: null, hard_rule: "conversation_active" }))!;
    expect(ruled.bars).toEqual([]);
    expect(ruled.rule).toBe("In a conversation");
    expect(decisionOf(decision({ personalized_probabilities: null, hard_rule: "mystery_code" }))!.rule).toBe("Decided by a rule");
  });

  it("shows a reply sentence by sentence, holding back the unfinished one", () => {
    expect(sentences("Fifty-two minutes. Your longest stretch was", false)).toEqual(["Fifty-two minutes."]);
    expect(sentences("Fifty-two minutes. Your longest stretch was", true)).toEqual(["Fifty-two minutes.", "Your longest stretch was"]);
    expect(sentences("Okay! I'll check back later.", false)).toEqual(["Okay!", "I'll check back later."]);
  });

  it("uses current CO₂ and a matching service cue, even when historical samples cross 1,000 ppm", () => {
    const chart = [{ id: "peak", ts: T - 3 * MIN, co2: 1210, temperature: null, humidity: null }];
    const cue = { ...actions[0], tsMs: T - MIN, decisionId: reminder.decision_id, detail: "CO2 780 ppm\nFresh air" };
    expect(airRecoveryOf(reminder, [cue])).toBe(cue);
    expect(airRecoveryOf({ ...reminder, feedback: "wait" }, [cue])).toBeNull();
    expect(airRecoveryOf(reminder, [{ ...cue, decisionId: "other" }])).toBeNull();
    expect(airOf(chart, reminder.ts_ms, 780, false, true)).toMatchObject({ now: 780, peak: 1210, recovered: true, high: false });
    expect(airOf(chart, reminder.ts_ms, 780, false, false).recovered).toBe(false);
    expect(airOf(chart, reminder.ts_ms, null, false, true).now).toBeNull();
  });

  it("keeps a shadow decision and a separate fresh-air output out of the original reminder", () => {
    const shadow = decision({ action: "suggest_break", variant: "ventilate", ts_ms: T, mode: "shadow" });
    expect(latestReminderAttempt([shadow, reminder])).toBe(reminder);
    const original = { ...actions[0], decisionId: reminder.decision_id, groupId: "original", tsMs: reminder.ts_ms,
      audit: { planned: ["display", "voice"], delivered: ["display"], suppressed: [{ kind: "voice", reason: "interaction_mode_focus" }] } };
    const followup = { ...actions[0], decisionId: reminder.decision_id, groupId: "followup", tsMs: T,
      detail: "CO2 780 ppm\nFresh air", audit: { planned: ["display", "voice"], delivered: ["display", "voice"], suppressed: [] } };
    expect(reminderOf(reminder, [followup, original])?.channels.find((c) => c.kind === "voice")).toMatchObject({ sent: false });
  });

  it("reads perception words and leaves unknown codes general", () => {
    expect(perceptionOf({ ...snapshot, state: { perception: { activity: "paper_study", target_status: "tracked", facial_expression: "smile" } } }))
      .toEqual({ person: "You", looking: "Working on paper", face: "Smiling", online: true });
    expect(perceptionOf({ ...snapshot, state: { perception: { activity: "x", target_status: "y", facial_expression: "z" } } }))
      .toEqual({ person: "Not confirmed", looking: "Not sure yet", face: "—", online: true });
    expect(perceptionOf({ ...snapshot, state: {} })).toBeNull();
    expect(perceptionOf({ ...snapshot, state: { perception: { online: false, target_status: "verified" } } })).toBeNull();
  });
});

describe("scene 5 layout budget", () => {
  // The stage is in rem at both recording sizes (16px at 1920, 12px at 1440), so one rem budget covers both.
  const css = recordCss;
  const rule = (selector: string) => {
    const at = css.indexOf(`\n${selector} {`);
    expect(at, selector).toBeGreaterThanOrEqual(0);
    return css.slice(at, css.indexOf("}", at));
  };
  const rem = (block: string, prop: string) => {
    const m = block.match(new RegExp(`(?:^|[;{\\s])${prop}:\\s*([\\d.]+)rem(?:\\s+([\\d.]+)rem)?`));
    expect(m, prop).not.toBeNull();
    return { first: Number(m![1]), second: m![2] === undefined ? Number(m![1]) : Number(m![2]) };
  };
  const num = (block: string, prop: string) => Number(block.match(new RegExp(`${prop}:\\s*([\\d.]+)`))![1]);

  it("fits two profile entries of two lines each, with their meta lines, inside the row with room to spare", () => {
    const row = rem(rule(".rec-after"), "height").first;
    const pad = rem(rule(".rec-after > .rec-block"), "padding").first;
    const headGap = rem(rule(".rec-after .rec-block-head"), "margin-bottom").first;
    const headLine = rem(rule(".rec-block-head h2"), "font-size").first * 1.25;
    const content = row - 2 * pad - headGap - headLine;
    const text = rule(".rec-profile-text");
    const textLines = rem(text, "font-size").first * num(text, "line-height") * num(text, "-webkit-line-clamp");
    const meta = rule(".rec-profile-meta");
    const metaLine = Math.max(rem(meta, "min-height").first, rem(rule(".rec-profile-status"), "height").first);
    expect(meta).not.toContain("nowrap");
    const itemGap = rem(rule(".rec-profile-list li"), "gap").first;
    const listGap = rem(rule(".rec-profile-list"), "gap").first;
    const two = 2 * (textLines + itemGap + metaLine) + listGap;
    expect(PROFILE_ITEMS).toBe(2);
    expect(content - two).toBeGreaterThanOrEqual(1);
  });

  it("clamps long text with an ellipsis and breaks unbroken words", () => {
    const shared = rule(".rec-summary-text, .rec-profile-text");
    expect(shared).toContain("overflow-wrap: anywhere");
    expect(shared).toContain("text-overflow: ellipsis");
    expect(rule(".rec-profile-text")).toContain("-webkit-line-clamp: 2");
  });

  it("sets a long summary smaller by script", () => {
    expect(isLongSummary("a".repeat(120))).toBe(false);
    expect(isLongSummary("a".repeat(150))).toBe(true);
    expect(isLongSummary("学".repeat(80))).toBe(true);
  });
});
