import { Fragment, useLayoutEffect, useRef, type ReactNode } from "react";
import { OledPreview } from "../sections/Actions";
import type { Reading } from "../lib/sensors";
import { Co2Chart } from "./Co2Chart";
import { MODEL_ACTIONS } from "../lib/decisionModel";
import { useTween } from "./useTween";
import {
  CLASS_TEXT, LONG_REPLY, goneTurns, PHASE_TEXT, TRANSCRIPT_TURNS, SCENES, goalShare, goalText, sessionElapsed, SCENE_BLOCKS, clock, latency, pct, ppm, signedPp, type AirView, type Block, type ChatLine, type CompareColumn,
  type DecisionView, type Origin, type PerceptionView, type ProbabilityBar, type ReminderView, type Scene, type ScreenView,
  type SessionView, type VersionStep, type AfterSessionView, isChinese, isLongSummary,
} from "./model";

export interface CompareData {
  left: CompareColumn;
  right: CompareColumn;
  same: boolean;
  /** The situation both versions decided on, in words. */
  situation: string | null;
}

export interface RecordData {
  now: number;
  /** Service time minus browser time, so session clocks follow the service. */
  session: SessionView;
  mode: string | null;
  screen: ScreenView | null;
  lastLine: { user: string | null; reply: string | null } | null;
  perception: PerceptionView | null;
  camera: { node: ReactNode; state: string | null };
  readings: Reading[];
  air: AirView;
  decision: DecisionView | null;
  reminder: ReminderView | null;
  chat: ChatLine[];
  engine: "local" | "openai_realtime" | null;
  step: VersionStep | null;
  compare: CompareData | null;
  compareState: "loading" | "failed" | "ready" | "none";
  /** Scene 5: the last finished session's summary and the profile entries it added or changed. */
  after: AfterSessionView;
  origin: Origin;
  status: string | null;
}

export const SHORTCUTS: [string, string][] = [
  ["0", "Overview"], ["1", "Start studying"], ["2", "Focused"], ["3", "Time for a break"], ["4", "Chat and memory"],
  ["5", "Learns from you"], ["?", "Show or hide this help"],
];

/** The recording screen of one scene. Pure: everything comes in through `data`. */
export function RecordScreen({ scene, help, data }: { scene: Scene; help: boolean; data: RecordData }) {
  const blocks = SCENE_BLOCKS[scene];
  const title = SCENES.find((s) => s.id === scene)!.title;
  const has = (block: Block) => blocks.includes(block);
  return (
    <div className="rec-screen" data-scene={scene}>
      <header className="rec-top">
        <div className="rec-brand">StudyMate</div>
        <h1 className="rec-title">{title}</h1>
        <div className="rec-top-right">
          {data.origin.simulated && <span className="rec-flag sim">Simulated data</span>}
          {data.origin.replay && <span className="rec-flag replay">Replayed video</span>}
          {data.mode && <span className="rec-mode" data-block="mode">{data.mode}</span>}
          <SessionClock session={data.session} now={data.now} compact />
        </div>
      </header>
      {/* Keyed by scene: the body fades in afresh; the header above stays put. */}
      <main key={scene} className={`rec-body rec-layout-${scene}`}>
        <div className="rec-main">
          {has("doll") && <DollBlock screen={data.screen} />}
          {has("camera") && <CameraBlock camera={data.camera} perception={data.perception} />}
          {has("reminder") && <ReminderBlock reminder={data.reminder} />}
          {has("transcript") && <TranscriptBlock lines={data.chat} engine={data.engine} />}
          {has("compare") && <CompareBlock compare={data.compare} state={data.compareState} step={data.step} />}
          {(has("summary") || has("profile")) && (
            <div className="rec-after">
              {has("summary") && <SummaryBlock after={data.after} />}
              {has("profile") && <ProfileBlock after={data.after} />}
            </div>
          )}
        </div>
        <div className="rec-side">
          {has("session") && <SessionBlock session={data.session} now={data.now} mode={data.mode} />}
          {has("co2") && <Co2Block readings={data.readings} air={data.air} now={data.now} reminder={scene === 3 ? data.reminder : null} />}
          {has("lastLine") && <LastLineBlock line={data.lastLine} />}
          {has("decision") && <DecisionBlock decision={data.decision} />}
          {has("air") && <AirBlock air={data.air} reminder={data.reminder} />}
          {has("latency") && <LatencyBlock lines={data.chat} />}
          {has("version") && <VersionBlock step={data.step} />}
          {has("changes") && <ChangesBlock step={data.step} />}
        </div>
      </main>
      <footer className="rec-foot">
        <span className="rec-status" role="status">{data.status ?? ""}</span>
        {data.origin.demo && <span className="rec-demo" data-block="demo">Demo timing</span>}
      </footer>
      {help && (
        <div className="rec-help" role="dialog" aria-label="Keyboard shortcuts">
          <dl>
            {SHORTCUTS.map(([key, what]) => (
              <div key={key} className="rec-help-row"><dt><kbd>{key}</kbd></dt><dd>{what}</dd></div>
            ))}
          </dl>
        </div>
      )}
    </div>
  );
}

function Section({ block, title, aside, children, className = "" }: {
  block: Block; title: string; aside?: ReactNode; children: ReactNode; className?: string;
}) {
  return (
    <section className={`rec-block ${className}`} data-block={block} aria-label={title}>
      <header className="rec-block-head"><h2>{title}</h2>{aside}</header>
      {children}
    </section>
  );
}

const Empty = ({ children }: { children: ReactNode }) => <p className="rec-empty">{children}</p>;

/* Session */

function SessionClock({ session, now, compact = false }: { session: SessionView; now: number; compact?: boolean }) {
  const elapsed = sessionElapsed(session, now);
  if (elapsed === null) return compact ? null : <span className="rec-clock num">—</span>;
  const goal = goalText(elapsed, session.goalMs, "header");
  return (
    <span className={`rec-clock num${compact ? " compact" : ""}`} data-block={compact ? "clock" : undefined}>
      {clock(elapsed)}
      {compact && goal && <span className={`rec-clock-goal${goal.met ? " met" : ""}`}>{goal.text}</span>}
    </span>
  );
}

function SessionBlock({ session, now, mode }: { session: SessionView; now: number; mode: string | null }) {
  const elapsed = sessionElapsed(session, now);
  const share = goalShare(elapsed, session.goalMs);
  const goal = goalText(elapsed, session.goalMs, "card");
  return (
    <Section block="session" title="Session">
      {session.active ? (
        <>
          {/* The running clock lives in the header in every scene; the card carries the goal and its progress. */}
          <p className={`rec-session-goal num${goal?.met ? " met" : ""}`}>{goal ? goal.text : "No time goal"}</p>
          {share !== null && (
            <div className="rec-progress" role="img" aria-label={goal?.met ? "Goal met" : `${pct(share)} of the goal`}>
              <span style={{ transform: `scaleX(${share})` }} />
            </div>
          )}
          <dl className="rec-facts">
            {session.note && <div><dt>Topic</dt><dd>{session.note}</dd></div>}
            <div><dt>Status</dt><dd>{(session.phase && PHASE_TEXT[session.phase]) ?? "Studying"}</dd></div>
            {mode && <div><dt>Mode</dt><dd>{mode}</dd></div>}
          </dl>
        </>
      ) : <Empty>No session yet. Tap the buddy and say how long to study.</Empty>}
    </Section>
  );
}

/* Doll */

function DollBlock({ screen }: { screen: ScreenView | null }) {
  return (
    <Section block="doll" title="Last screen update" className="rec-doll">
      {screen ? (
        <>
          {(screen.lines || screen.eyes) && (
            // The shared preview names itself in Chinese for the panel; here one English name covers it (role img
            // makes everything inside presentational).
            <div className="rec-oled-frame" role="img" aria-label={oledName(screen)}>
              <OledPreview lines={screen.lines ?? ["", ""]} expression={screen.eyes} />
            </div>
          )}
          <p className="rec-caption">{screen.lines ? "Text" : `Eyes: ${screen.label}`}</p>
        </>
      ) : <Empty>No screen update yet</Empty>}
    </Section>
  );
}

function LastLineBlock({ line }: { line: RecordData["lastLine"] }) {
  return (
    <Section block="lastLine" title="Last words">
      {line && (line.user || line.reply) ? (
        <div className="rec-lines">
          {line.user && <p className="rec-say you"><span className="rec-who">You</span>{line.user}</p>}
          {line.reply && <p className="rec-say buddy"><span className="rec-who">StudyMate</span>{line.reply}</p>}
        </div>
      ) : <Empty>Nothing said yet</Empty>}
    </Section>
  );
}

/* Focus */

function CameraBlock({ camera, perception }: { camera: RecordData["camera"]; perception: PerceptionView | null }) {
  return (
    <Section block="camera" title="What the camera sees" className="rec-camera">
      <div className="rec-video" role={camera.node ? "img" : undefined} aria-label={camera.node ? "Camera view with what perception sees" : undefined}>
        {camera.node}
        {camera.state && <span className="rec-video-state">{camera.state}</span>}
      </div>
      <dl className="rec-perception" data-block="perception">
        <div><dt>Person</dt><dd>{perception?.person ?? "—"}</dd></div>
        <div><dt>Doing</dt><dd>{perception?.looking ?? "—"}</dd></div>
        <div><dt>Face</dt><dd>{perception?.face ?? "—"}</dd></div>
      </dl>
    </Section>
  );
}

function Bars({ bars }: { bars: ProbabilityBar[] }) {
  return (
    <div className="rec-bars">
      {bars.map((bar) => (
        <div key={bar.action} className={`rec-bar${bar.top ? " top" : ""}`}>
          <span className="rec-bar-label">{bar.label}</span>
          <span className="rec-bar-track"><span className="rec-bar-fill" style={{ transform: `scaleX(${bar.p})` }} /></span>
          <span className="rec-bar-value num">{pct(bar.p)}</span>
        </div>
      ))}
    </div>
  );
}

function DecisionBlock({ decision }: { decision: DecisionView | null }) {
  return (
    <Section block="decision" title="Decision" aside={decision?.bars.length ? <span className="rec-aside">Model probability</span> : null}>
      {decision ? (
        <>
          <p className={`rec-headline${decision.quiet ? " quiet" : ""}`}>{decision.headline}</p>
          {decision.bars.length > 0 ? <Bars bars={decision.bars} /> : decision.rule && <p className="rec-note">{decision.rule}</p>}
        </>
      ) : <Empty>No decision yet</Empty>}
    </Section>
  );
}

/* Break */

function Co2Block({ readings, air, now, reminder }: { readings: Reading[]; air: AirView; now: number; reminder: ReminderView | null }) {
  const value = useTween(air.now);
  return (
    <Section block="co2" title="CO₂" className="rec-co2" aside={
      <span className={`rec-reading num${air.high ? " high" : ""}`}>
        {value === null ? "—" : ppm(value)}<span className="rec-unit"> ppm</span>
      </span>
    }>
      <Co2Chart readings={readings} now={now} marker={reminder ? { ts: reminder.tsMs, label: "Reminder" } : null} />
    </Section>
  );
}

function ReminderBlock({ reminder }: { reminder: ReminderView | null }) {
  return (
    <Section block="reminder" title="Reminder" className="rec-reminder">
      {reminder ? (
        <>
          <p className="rec-headline">{reminder.headline}</p>
          <dl className="rec-facts">
            {reminder.mode && <div><dt>Mode</dt><dd>{reminder.mode}</dd></div>}
            {reminder.co2AtDecision !== null && <div><dt>CO₂ then</dt><dd className="num">{ppm(reminder.co2AtDecision)} ppm</dd></div>}
          </dl>
          {reminder.channels.length > 0 && (
            <ul className="rec-channels" aria-label="How it reached you">
              {reminder.channels.map((c) => (
                <li key={c.kind} className={c.sent ? "sent" : "held"}>
                  <ChannelMark sent={c.sent} />
                  <span className="rec-channel-name">{c.label}</span>
                  {c.why && <span className="rec-channel-why">{c.why}</span>}
                </li>
              ))}
            </ul>
          )}
          <div className="rec-response" data-block="response">
            <span className="rec-response-key">Your answer</span>
            {reminder.response
              ? <span className="rec-response-value">{reminder.response.text}{reminder.response.how && <span className="rec-response-how"> {reminder.response.how}</span>}</span>
              : <span className="rec-response-value waiting">Waiting</span>}
          </div>
        </>
      ) : <Empty>No reminder yet</Empty>}
    </Section>
  );
}

function ChannelMark({ sent }: { sent: boolean }) {
  return (
    <svg className="rec-channel-mark" viewBox="0 0 20 20" aria-hidden width="22" height="22">
      {sent
        ? <path d="M4.5 10.5l3.5 3.5 7.5-8" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" />
        : <path d="M5 10h10" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" />}
    </svg>
  );
}

function AirBlock({ air, reminder }: { air: AirView; reminder: ReminderView | null }) {
  const peak = useTween(reminder ? air.peak : null);
  const now = useTween(air.now);
  return (
    <Section block="air" title="Air">
      {air.now === null ? <Empty>No CO₂ reading</Empty> : (
        <>
          <p className={`rec-air-state${air.recovered ? " fresh" : air.high ? " high" : ""}`}>
            {air.recovered ? "Fresh again" : air.high ? "Stuffy" : "Fine"}
          </p>
          {reminder && air.peak !== null && air.peak > air.now && peak !== null && now !== null && (
            <p className="rec-air-trend num">
              {ppm(peak)} <span className="rec-arrow" aria-label="down to">→</span> {ppm(now)} <span className="rec-unit">ppm</span>
            </p>
          )}
        </>
      )}
    </Section>
  );
}

/* Chat */

/**
 * The list is bottom-anchored, so turns that do not fit run off its top edge. Each turn whose top is above that edge
 * is marked `gone` and fades out whole; the newest turn always stays. Re-checked when the turns or the size change.
 */
function useFitWholeTurns(turns: ChatLine[]) {
  const ref = useRef<HTMLOListElement>(null);
  useLayoutEffect(() => {
    const list = ref.current;
    if (!list) return;
    const fit = () => {
      const items = Array.from(list.children) as HTMLElement[];
      const gone = goneTurns(items.map((item) => item.offsetTop));
      items.forEach((item, i) => item.classList.toggle("gone", gone[i]));
    };
    fit();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(fit);
    observer.observe(list);
    return () => observer.disconnect();
  }, [turns]);
  return ref;
}

/** The buddy's screen in English words, for the record view's accessible name. */
export function oledName(screen: ScreenView): string {
  if (screen.lines) {
    const text = screen.lines.map((line) => line.trim()).filter(Boolean).join(" / ");
    return text ? `Buddy's screen showing: ${text}` : "Buddy's screen, blank";
  }
  return `Buddy's screen: eyes ${screen.label.toLowerCase()}`;
}

function TranscriptBlock({ lines, engine }: { lines: ChatLine[]; engine: RecordData["engine"] }) {
  const shown = lines.slice(-TRANSCRIPT_TURNS);
  const latest = shown[shown.length - 1];
  const long = latest !== undefined && latest.reply.join(" ").length + (latest.user?.length ?? 0) > LONG_REPLY;
  const listRef = useFitWholeTurns(shown);
  return (
    <Section block="transcript" title="Conversation" className="rec-transcript"
      aside={engine === "local" ? <span className="rec-badge" data-block="ondevice">On-device</span>
        : engine === "openai_realtime" ? <span className="rec-badge cloud">Cloud</span> : null}>
      {shown.length ? (
        // Bottom-anchored: the newest turn sits whole at the bottom; whatever no longer fits leaves through the
        // faded top edge instead of being cut by the card.
        <ol ref={listRef} className={`rec-turns${long ? " long" : ""}`}>
          {shown.map((line) => (
            <li key={line.turn} className="rec-turn">
              {line.user && <p className="rec-say you"><span className="rec-who">You</span>{line.user}</p>}
              {line.reply.length > 0 && (
                <p className="rec-say buddy">
                  <span className="rec-who">StudyMate</span>
                  {line.reply.map((sentence, i) => <span key={i} className="rec-sentence">{sentence} </span>)}
                </p>
              )}
            </li>
          ))}
        </ol>
      ) : <Empty>Tap the buddy to start talking</Empty>}
    </Section>
  );
}

function LatencyBlock({ lines }: { lines: ChatLine[] }) {
  const timed = lines.filter((l) => l.latencyMs !== null);
  const latest = timed.length ? timed[timed.length - 1] : null;
  const latestMs = useTween(latest?.latencyMs ?? null);
  return (
    <Section block="latency" title="Time to answer">
      {latest && latestMs !== null ? (
        <>
          <p className="rec-latency-now num">{latency(latestMs)}</p>
          <p className="rec-latency-caption">from when you stop talking to when it starts to reply</p>
          <ol className="rec-latency">
            {timed.slice(-5).map((l) => (
              <li key={l.turn}><span className="rec-latency-turn">Turn {l.turn}</span>
                <span className="rec-latency-value num">{latency(l.latencyMs!)}</span></li>
            ))}
          </ol>
        </>
      ) : <Empty>No timed answers yet</Empty>}
    </Section>
  );
}

/* Learns */

function VersionBlock({ step }: { step: VersionStep | null }) {
  return (
    <Section block="version" title="Decision model">
      {step ? (
        <>
          <p className="rec-version num"><span>{step.fromLabel}</span><span className="rec-arrow" aria-label="updated to">→</span><span className="now">{step.toLabel}</span></p>
          <dl className="rec-facts">
            <div><dt>Learned from</dt><dd className="num">{step.newLabels} new {step.newLabels === 1 ? "answer" : "answers"}</dd></div>
            {step.replay && (
              <>
                <div><dt>Needless interruptions</dt><dd className="num">{step.replay.interruptions[0]} → {step.replay.interruptions[1]}</dd></div>
                <div><dt>Agrees with you</dt><dd className="num">{step.replay.agreements[0]} → {step.replay.agreements[1]} of {step.replay.labels}</dd></div>
              </>
            )}
          </dl>
        </>
      ) : <Empty>No personal update yet</Empty>}
    </Section>
  );
}

function ChangesBlock({ step }: { step: VersionStep | null }) {
  return (
    <Section block="changes" title="What it learned" aside={<span className="rec-aside">change in probability</span>}>
      {step?.changes.length ? (
        <ul className="rec-changes">
          {step.changes.map((c, i) => (
            <li key={i}>
              <span className="rec-change-where">{c.where}</span>
              <span className="rec-change-what">{c.what}</span>
              <span className={`rec-change-delta num ${c.deltaPp > 0 ? "up" : "down"}`}>{signedPp(c.deltaPp)}<span className="rec-change-unit"> pts</span></span>
            </li>
          ))}
        </ul>
      ) : <Empty>No changes listed</Empty>}
    </Section>
  );
}

function CompareBlock({ compare, state, step }: { compare: CompareData | null; state: RecordData["compareState"]; step: VersionStep | null }) {
  const cols = compare ? [compare.left, compare.right] : [];
  return (
    <Section block="compare" title="Same moment, two versions" className="rec-compare"
      aside={compare?.situation ? <span className="rec-situation">{compare.situation}</span> : null}>
      {compare ? (
        <>
          {/* Fixed rows and columns, as in the panel's comparison: a new pair only changes words, bars and numbers. */}
          <div className={`rec-compare-grid${compare.same ? "" : " differs"}`}>
            <span />
            {cols.map((col, i) => <span key={i} className={`rec-compare-head num${i === 1 ? " newer" : ""}`}>{col.label}</span>)}
            <span className="rec-compare-rowhead">Decision</span>
            {cols.map((col, i) => (
              <span key={i} className={`rec-compare-decision${col.quiet ? " quiet" : ""}${i === 1 ? " newer" : ""}`}>{col.headline}</span>
            ))}
            {cols.every((col) => col.bars.length === 0)
              ? cols.some((col) => col.rule) && <span className="rec-compare-note">{cols.map((col) => col.rule ?? "—").join(" · ")}</span>
              : MODEL_ACTIONS.map((action) => (
                <Fragment key={action}>
                  <span className="rec-compare-rowhead">{CLASS_TEXT[action]}</span>
                  {cols.map((col, i) => {
                    const bar = col.bars.find((b) => b.action === action);
                    return (
                      <span key={i} className={`rec-compare-cell${bar?.top ? " top" : ""}`}>
                        <span className="rec-bar-track"><span className="rec-bar-fill" style={{ transform: `scaleX(${bar?.p ?? 0})` }} /></span>
                        <span className="rec-bar-value num">{bar ? pct(bar.p) : "—"}</span>
                      </span>
                    );
                  })}
                </Fragment>
              ))}
          </div>
          <p className={`rec-verdict${compare.same ? "" : " differs"}`}>{compare.same ? "Same decision" : "It now decides differently"}</p>
        </>
      ) : <Empty>{state === "loading" ? "Replaying this moment…" : state === "failed" ? "Couldn't replay this moment" : step ? "No moment to replay yet" : "Needs a personal update first"}</Empty>}
    </Section>
  );
}

/** The finished session in the service's own words; model or template, the view does not say which. */
function SummaryBlock({ after }: { after: AfterSessionView }) {
  return (
    <Section block="summary" title="Session summary" className="rec-summary"
      aside={after.summary && after.studied ? <span className="rec-aside num">{after.studied}</span> : null}>
      {after.summary
        ? <p className={`rec-summary-text${isLongSummary(after.summary) ? " long" : ""}`} lang={isChinese(after.summary) ? "zh" : undefined}>{after.summary}</p>
        : <Empty>{after.summaryEmpty}</Empty>}
    </Section>
  );
}

/** Profile entries the session added or changed, in use or still being checked, with how much they rest on. */
function ProfileBlock({ after }: { after: AfterSessionView }) {
  return (
    <Section block="profile" title="What it noted about you" className="rec-profile">
      {after.profile.length ? (
        <ul className="rec-profile-list">
          {after.profile.map((item) => (
            <li key={item.id}>
              <p className="rec-profile-text" lang={isChinese(item.text) ? "zh" : undefined}>{item.text}</p>
              <p className="rec-profile-meta">
                <span className={`rec-profile-status${item.active ? " active" : ""}`}>{item.status}</span>
                {(item.change || item.basis) && <span>{[item.change, item.basis].filter(Boolean).join(" · ")}</span>}
              </p>
            </li>
          ))}
        </ul>
      ) : <Empty>{after.profileEmpty}</Empty>}
    </Section>
  );
}
