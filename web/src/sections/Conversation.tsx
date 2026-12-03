import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { api } from "../api/client";
import { useNow, useStore } from "../store";
import { ErrorLine, Loading, Time } from "../components/ui";
import { sharedValue, useShared } from "../lib/route";
import {
  ENGINE_LABELS, PHASE_LABELS, adaptDetail, adaptPage, adaptRecord, conversationEngine, conversationStatus, currentConversation, displayPiece,
  DEFAULT_LIMITS, endReasonText, endShort, endTone, engineOf, latencyText, limitsOf, limitsText, replayView, startFailure, startedWith,
  type ConvPhase, type Limits, type ConvTurn, type ConversationDetail, type ConversationIdentity, type ConversationRecord, type ConversationView, type Engine,
  type StartFailure,
} from "../lib/conversation";
import { MicIcon } from "./VoiceTalk";
import { VoiceNotReady } from "./VoiceNotReady";

const REQUEST_TIMEOUT_MS = 8_000;

/** Records read from GET /voice/conversations/{id}, by id. Shared so a remount (drawer, layout switch) keeps them. */
const details = sharedValue<Record<string, ConversationDetail>>({});
/** What the conversation tab shows: the live conversation, the history list, or one record. */
type Pane = { kind: "live" } | { kind: "history" } | { kind: "replay"; id: string };
const pane = sharedValue<Pane>({ kind: "live" });
/** The answer of a start request until the conversation shows up in events or /health. */
const startAnswer = sharedValue<{ id: string; startedMs: number | null; engine: Engine | null; limits: Limits | null } | null>(null);
/** The engine of each conversation as the service reported it (start answer, /health while running, record). */
const engines = sharedValue<Record<string, Engine>>({});
const stopAnswer = sharedValue<ConversationRecord | null>(null);
const detailRequests = new Map<string, Promise<ConversationDetail>>();

function loadDetail(id: string): Promise<ConversationDetail> {
  const pending = detailRequests.get(id);
  if (pending) return pending;
  const request = api.conversation(id, AbortSignal.timeout(REQUEST_TIMEOUT_MS)).then((body) => {
    const detail = adaptDetail(body);
    if (!detail) throw new Error("服务返回的对话记录格式不对");
    details.set({ ...details.get(), [id]: detail });
    return detail;
  }).finally(() => detailRequests.delete(id));
  detailRequests.set(id, request);
  return request;
}

export interface ConversationState {
  view: ConversationView | null;
  engine: Engine | null;
  active: boolean;
  /** The shown conversation's limits when known, else the configured ones a new conversation would get. */
  limits: Limits;
  /**
   * The shown conversation's own limits (start answer, started event, /health while running, record); null when none
   * of them said, so an ended conversation is not explained with today's configuration.
   */
  ownLimits?: Limits | null;
}

/**
 * The conversation the panel shows, from events, /health and (when the page joined late or missed the end) the
 * record. Shared by the drawer tab and the status of the messages tab.
 */
export function useConversation(): ConversationState {
  const { log, health, connection } = useStore();
  const [cache] = useShared(details);
  const [answer, setAnswer] = useShared(startAnswer);
  const [stopped] = useShared(stopAnswer);
  const [knownEngines, setEngines] = useShared(engines);
  const known = useRef<ConversationIdentity | null>(null);
  const knownLimits = useRef<{ id: string; limits: Limits } | null>(null);
  const voice = health.value?.voice;
  const status = conversationStatus(voice);
  const latestSeq = health.value?.latest_event_seq ?? null;
  const answeredEvent = answer && log.events.some((event) => event.kind === "voice_conversation"
    && event.data.conversation_id === answer.id);
  // An idle poll may have been issued before the start request was accepted.
  const waitingForStart = answer !== null && !answeredEvent && !status?.active;
  const snapshot = useMemo(() => ({ status, latestSeq }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [status?.active, status?.id, status?.phase, status?.startedMs, latestSeq]);
  const recent = answer ?? known.current;
  const currentHealth = waitingForStart ? null : snapshot;
  const firstPass = currentConversation(log.events, currentHealth, null, recent, stopped);
  const detail = firstPass ? cache[firstPass.id] ?? null : null;
  const view = useMemo(() => currentConversation(log.events, currentHealth, detail, recent, stopped),
    [log.events, currentHealth, detail, recent, stopped]);

  // Read the record when the page joined mid-conversation (its start is not in the page's events) or when the
  // conversation ended without the page hearing why. An earlier running record cannot supply final metadata.
  const id = view?.id ?? null;
  const hasStart = useMemo(() => id !== null && log.events.some((event) =>
    event.kind === "voice_conversation" && event.data.conversation_id === id && event.data.phase === "started"), [log.events, id]);
  // Running: /health names this conversation's engine. Otherwise the start answer or the record does.
  const runningEngine = status?.active && status.id !== null ? status.engine : null;
  const started = useMemo(() => startedWith(log.events, id), [log.events, id]);
  const recordEngine = (detail?.id === id ? detail.engine : null) ?? (stopped?.id === id ? stopped.engine : null)
    ?? started?.engine ?? null;
  useEffect(() => {
    const learned: [string | null, Engine | null][] = [
      [status?.active ? status.id : null, runningEngine], [id, recordEngine], [answer?.id ?? null, answer?.engine ?? null],
    ];
    const add = learned.filter((pair): pair is [string, Engine] => pair[0] !== null && pair[1] !== null && knownEngines[pair[0]] !== pair[1]);
    if (add.length) setEngines({ ...engines.get(), ...Object.fromEntries(add) });
  }, [status?.active, status?.id, runningEngine, id, recordEngine, answer, knownEngines, setEngines]);
  const legacyEngine = status?.engine == null ? conversationEngine(voice) : null;
  const engineKnown = id !== null && (knownEngines[id] ?? recordEngine
    ?? (status?.id === id ? runningEngine : null) ?? (answer?.id === id ? answer.engine : null)) != null;
  const needs = view !== null && ((!detail && (!hasStart || (!engineKnown && legacyEngine === null)))
    || (view.phase === "ended" && detail?.endedMs == null
      && (!hasStart || view.endReason === null || (!engineKnown && legacyEngine === null))));
  useEffect(() => {
    if (needs && id !== null) void loadDetail(id).catch(() => undefined);
  }, [needs, id, health.value, connection.status]);

  useEffect(() => {
    if (answer && view?.id === answer.id && (!waitingForStart || view.endedMs !== null)) setAnswer(null);
  }, [answer, view, waitingForStart, setAnswer]);

  const shown: ConversationView | null = answer && (!view || view.id !== answer.id)
    ? { id: answer.id, startedMs: answer.startedMs, phase: "started", endedMs: null, endReason: null, turns: [], costUsd: null }
    : view;
  useEffect(() => {
    if (shown && known.current?.id !== shown.id) known.current = { id: shown.id, startedMs: shown.startedMs };
  }, [shown]);
  const shownId = shown?.id ?? null;
  const shownStart = shownId === id ? started : startedWith(log.events, shownId);
  const shownRecord = (detail?.id === shownId ? detail : null) ?? (stopped?.id === shownId ? stopped : null);
  const liveLimits = (status?.active && status.id === shownId ? status.limits : null)
    ?? (answer?.id === shownId ? answer.limits : null) ?? shownStart?.limits ?? shownRecord?.limits ?? null;
  useEffect(() => {
    if (shownId && liveLimits) knownLimits.current = { id: shownId, limits: liveLimits };
  }, [shownId, liveLimits]);
  const active = shown !== null && shown.phase !== "ended";
  // A conversation's own engine when known; with none shown, the engine a new conversation would use.
  const shownEngine = shown === null ? null : knownEngines[shown.id] ?? (shown.id === id ? recordEngine : null)
    ?? (answer?.id === shown.id ? answer.engine : null) ?? (shown.costUsd != null && shown.costUsd > 0 ? "openai_realtime" : null);
  const engine = shownEngine ?? (shown === null ? status?.engine : active && status?.id === shownId ? runningEngine : null) ?? legacyEngine;
  const ownLimits = shownId === null ? null : liveLimits ?? (knownLimits.current?.id === shownId ? knownLimits.current.limits : null);
  const limits = ownLimits ?? status?.limits ?? DEFAULT_LIMITS;
  return { view: shown, engine, active, limits, ownLimits };
}

/** The conversation tab of the chat drawer. */
export function ConversationPane({ open, conversation, voiceReady = true }: {
  open: boolean; conversation: ConversationState; voiceReady?: boolean;
}) {
  const [current] = useShared(pane);
  if (current.kind === "history") return <HistoryList />;
  if (current.kind === "replay") return <Replay id={current.id} />;
  return <LivePane open={open} conversation={conversation} voiceReady={voiceReady} />;
}

function LivePane({ open, conversation: { view, engine, active, limits, ownLimits = null }, voiceReady }: {
  open: boolean; conversation: ConversationState; voiceReady: boolean;
}) {
  const { refreshHealth, notify, resolve } = useStore();
  const [, setPane] = useShared(pane);
  const [, setAnswer] = useShared(startAnswer);
  const [pending, setPending] = useState<"start" | "stop" | null>(null);
  const [failure, setFailure] = useState<(StartFailure & { action: "start" | "stop" }) | null>(null);
  const now = useNow(1000);

  const toggle = useCallback(async () => {
    if (pending) return;
    const action = active ? "stop" : "start";
    setPending(action);
    setFailure(null);
    try {
      if (action === "start") {
        const body = await api.conversationStart(AbortSignal.timeout(REQUEST_TIMEOUT_MS)) as Record<string, unknown>;
        const id = typeof body?.conversation_id === "string" ? body.conversation_id : null;
        if (id) {
          setAnswer({
            id, startedMs: typeof body.started_ms === "number" ? body.started_ms : null, engine: engineOf(body.engine), limits: limitsOf(body),
          });
        }
      } else {
        const record = adaptRecord(await api.conversationStop(AbortSignal.timeout(REQUEST_TIMEOUT_MS)));
        if (record?.endedMs != null) stopAnswer.set(record);
      }
      resolve(`conversation-${action}`);
    } catch (error) {
      const reason = startFailure(error);
      setFailure({ ...reason, action });
      if (reason.code === null) notify(`conversation-${action}`, error);
    } finally {
      setPending(null);
      refreshHealth();
    }
  }, [active, pending, refreshHealth, notify, resolve, setAnswer]);

  const phase: ConvPhase | null = view?.phase ?? null;
  const elapsed = view?.startedMs != null ? (view.endedMs ?? now) - view.startedMs : null;
  const stateLabel = pending === "start" ? "正在开启" : pending === "stop" ? "正在结束" : phase && active ? PHASE_LABELS[phase] : phase === "ended" ? PHASE_LABELS.ended : "未开启";
  const stateKey = pending ?? (active && phase ? phase : "off");
  return (
    <div className="cv-pane">
      <div className="cv-bar">
        <button type="button" role="switch" aria-checked={active} className={`cv-switch${active ? " on" : ""}`}
          disabled={pending !== null || (!voiceReady && !active)} onClick={() => void toggle()}>
          <span className="cv-track" aria-hidden><span className="cv-thumb" /></span>
          <span className="cv-switch-label">对话模式</span>
        </button>
        <span className={`cv-state cv-state-${stateKey}`} role="status" aria-live="polite">
          <PhaseSign phase={stateKey} />
          <span className="cv-state-label">{stateLabel}</span>
        </span>
        <span className="spacer" />
        {elapsed !== null && active && <span className="cv-elapsed num" title="对话已进行">{clock(elapsed)}</span>}
        {engine && <EngineMark engine={engine} />}
        <button type="button" className="button compact" onClick={() => setPane({ kind: "history" })}>历史</button>
      </div>
      {failure && (
        <div className="cv-failure" role="alert">
          <span className="cv-failure-title">{failure.action === "start" ? "没能开启" : "没能结束"}</span>
          <span>{failure.text}</span>
          {failure.code && <code className="mono">{failure.code}</code>}
        </div>
      )}
      {!voiceReady && <VoiceNotReady conversation />}
      {view ? (
        <Transcript view={view} live open={open} />
      ) : !voiceReady ? null : (
        <div className="cv-empty">
          <MicIcon size={20} />
          <p>打开「对话模式」后直接说话，说完停一下它就会回答，可以一直聊下去，不用按键。</p>
          <p className="muted small">{limitsText(limits)}文字记录保存在运行服务的电脑上，录音不保存。</p>
        </div>
      )}
      {view?.phase === "ended" && <EndLine view={view} limits={ownLimits} />}
    </div>
  );
}

const clock = (ms: number) => {
  const total = Math.max(0, Math.floor(ms / 1000));
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}`;
};

function EngineMark({ engine }: { engine: Engine }) {
  return (
    <span className={`cv-engine cv-engine-${engine}`}
      title={engine === "local" ? "识别、生成和合成都在运行服务的电脑上" : "声音发送到 OpenAI Realtime，按用量计费"}>
      {ENGINE_LABELS[engine]}
    </span>
  );
}

/** Each state has its own sign, so it never relies on colour alone. Same box size in every state. */
function PhaseSign({ phase }: { phase: string }) {
  return (
    <span className={`cv-sign cv-sign-${phase}`} aria-hidden>
      <i /><i /><i />
    </span>
  );
}

function EndLine({ view, replay = false, limits }: { view: ConversationView; replay?: boolean; limits: Limits | null }) {
  const tone = endTone(view.endReason);
  const length = view.startedMs !== null && view.endedMs !== null ? clock(view.endedMs - view.startedMs) : null;
  const turns = view.turns.filter((turn) => turn.user || turn.pieces.length).length;
  return (
    <div className={`cv-end cv-end-${tone}`} role={replay ? undefined : "status"}>
      <span className="cv-end-title">{endReasonText(view.endReason, limits)}</span>
      <span className="cv-end-meta num">
        {length && <>时长 {length}</>}{length && " · "}{turns} 轮
        {view.costUsd !== null && view.costUsd > 0 && <> · 约 ${view.costUsd.toFixed(3)}</>}
      </span>
    </div>
  );
}

/**
 * The conversation as text. Each assistant piece is its own span and fades in once when it arrives; text already
 * shown never moves (the reply line and the timing line keep their height before their content arrives). The view
 * follows new text only while the reader is at the bottom.
 */
function Transcript({ view, live, open = true }: { view: ConversationView; live: boolean; open?: boolean }) {
  const scroller = useRef<HTMLDivElement>(null);
  const following = useRef(true);
  const [fresh, setFresh] = useState(false);
  // Pieces present when this transcript mounted are not animated again (going back to the tab, a replay).
  const seen = useRef<{ id: string; counts: Map<number, number> } | null>(null);
  if (seen.current === null || seen.current.id !== view.id || !live) {
    seen.current = { id: view.id, counts: new Map(view.turns.map((turn) => [turn.turn, turn.pieces.length])) };
  }
  const counts = seen.current.counts;
  const last = view.turns[view.turns.length - 1];
  const contentKey = `${view.id}:${view.turns.length}:${last?.user.length}:${last?.pieces.length}:${last?.timings ? 1 : 0}:${view.phase}`;
  const frame = useRef(0);
  useLayoutEffect(() => {
    const element = scroller.current;
    if (!element || !open) return;
    if (following.current) {
      cancelAnimationFrame(frame.current);
      frame.current = requestAnimationFrame(() => { element.scrollTop = element.scrollHeight; });
    } else {
      setFresh(true);
    }
  }, [contentKey, open]);
  useEffect(() => () => cancelAnimationFrame(frame.current), []);
  // A new conversation starts at the bottom.
  useEffect(() => { following.current = true; setFresh(false); }, [view.id]);

  const onScroll = () => {
    const element = scroller.current;
    if (!element) return;
    const gap = element.scrollHeight - element.scrollTop - element.clientHeight;
    const line = parseFloat(getComputedStyle(element).fontSize || "18") * 1.65;
    if (gap < line) {
      following.current = true;
      setFresh(false);
    } else if (gap > line * 3) {
      following.current = false;
    }
  };
  const toLatest = () => {
    const element = scroller.current;
    following.current = true;
    setFresh(false);
    if (element) element.scrollTop = element.scrollHeight;
  };

  const current = last && last.status === "running" ? last : null;
  const phase = live ? view.phase : "ended";
  // The turn being spoken or thought about before its first transcript event: a placeholder row of the same shape,
  // replaced in place by the real one.
  const placeholder = !current && (phase === "user_speaking" || phase === "thinking" || phase === "speaking");
  const waitingReply = current !== null && (phase === "thinking" || phase === "speaking");
  return (
    <div className="cv-scroll-wrap">
      <div className={`cv-scroll${live ? "" : " static"}`} ref={scroller} onScroll={onScroll}
        onWheel={(event) => { if (event.deltaY < 0) following.current = false; }}
        tabIndex={0} aria-label={live ? "对话文字" : "对话记录"}>
        {view.turns.map((turn) => (
          <TurnLines key={turn.turn} turn={turn} shownBefore={counts.get(turn.turn) ?? 0} animate={live}
            waiting={waitingReply && turn === current} />
        ))}
        {placeholder && (
          <div className="cv-turn" aria-hidden>
            <div className="cv-line cv-user"><span className="cv-who">你</span>
              <span className="cv-text cv-hint">{phase === "user_speaking" ? "正在说…" : "识别中…"}</span></div>
            {phase !== "user_speaking" && <div className="cv-line cv-agent"><span className="cv-who">它</span><span className="cv-text cv-hint">…</span></div>}
            <div className="cv-meta small" />
          </div>
        )}
        {(phase === "listening" || phase === "started") && !current && (
          <p className="cv-listening" aria-hidden>{phase === "started" ? "提示音之后就可以说话" : "说吧，我在听"}</p>
        )}
        {view.turns.length === 0 && !live && <p className="muted">这段对话没有留下文字。</p>}
      </div>
      {fresh && <button type="button" className="new-pill bottom" onClick={toLatest}>新内容</button>}
    </div>
  );
}

const STATUS_NOTES: Partial<Record<ConvTurn["status"], string>> = { cancelled: "未说完", error: "出错中断" };

function TurnLines({ turn, shownBefore, animate, waiting }: { turn: ConvTurn; shownBefore: number; animate: boolean; waiting: boolean }) {
  const latency = latencyText(turn.timings?.first_audio_ms ?? null);
  const note = STATUS_NOTES[turn.status];
  const hasReply = turn.pieces.length > 0;
  return (
    <div className="cv-turn">
      <div className="cv-line cv-user">
        <span className="cv-who">你</span>
        <span className={`cv-text${turn.userFinal ? "" : " partial"}`}>{turn.user || <span className="cv-hint">正在说…</span>}</span>
      </div>
      {(hasReply || waiting) && (
        <div className="cv-line cv-agent">
          <span className="cv-who">它</span>
          <span className="cv-text">
            {hasReply ? turn.pieces.map((piece, index) => (
              <span key={index} className={animate && index >= shownBefore ? "cv-piece in" : "cv-piece"}>{displayPiece(turn.pieces[index - 1], piece)}</span>
            )) : <span className="cv-hint">…</span>}
          </span>
        </div>
      )}
      <div className="cv-meta small">
        {latency && <span className="num" title="估计：你说完到它开口（含判定说完的静音时间）">{latency}</span>}
        {note && <span className="cv-note">{note}</span>}
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------------------------------------------
// History

/** Each row explains its end with that conversation's own limits (contract: kept on the record since it started). */
function HistoryList() {
  const [, setPane] = useShared(pane);
  const [rows, setRows] = useState<ConversationRecord[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setError(null);
    api.conversations(200, controller.signal)
      .then((body) => setRows(adaptPage(body).conversations))
      .catch((err: unknown) => { if (!controller.signal.aborted) setError(err instanceof Error ? err.message : String(err)); });
    return () => controller.abort();
  }, [attempt]);
  return (
    <div className="cv-pane">
      <div className="cv-bar">
        <button type="button" className="button compact" onClick={() => setPane({ kind: "live" })}>← 返回对话</button>
        <h3 className="cv-pane-title">历史对话</h3>
      </div>
      <div className="cv-history">
        {error && (
          <div className="cv-failure" role="alert">
            <span className="cv-failure-title">读取失败</span><span>{error}</span>
            <button type="button" className="button compact" onClick={() => setAttempt((n) => n + 1)}>重试</button>
          </div>
        )}
        {!rows && !error && <Loading>读取历史对话…</Loading>}
        {rows && rows.length === 0 && <p className="muted cv-history-empty">还没有连续对话的记录。</p>}
        {rows && rows.length > 0 && (
          <ul className="cv-history-list">
            {rows.map((row) => (
              <li key={row.id}>
                <button type="button" className="cv-history-row" onClick={() => setPane({ kind: "replay", id: row.id })}>
                  <span className="cv-history-when">
                    <Time ms={row.startedMs} />
                    <EngineTag engine={row.engine} />
                  </span>
                  <span className="cv-history-facts num">
                    {row.endedMs !== null ? clock(row.endedMs - row.startedMs) : "进行中"} · {row.turnCount} 轮
                    {row.costUsd !== null && row.costUsd > 0 && <> · ${row.costUsd.toFixed(3)}</>}
                  </span>
                  <span className={`cv-history-reason cv-end-${endTone(row.endReason)}`}>
                    {row.endedMs === null ? "进行中" : endShort(row.endReason, row.limits ?? null)}
                  </span>
                </button>
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  );
}

/** A history row's engine as the list reports it (本机运行 / 云端); nothing from older services without it. */
export function EngineTag({ engine }: { engine: Engine | null }) {
  if (!engine) return null;
  return <span className={`cv-history-engine cv-history-engine-${engine === "local" ? "local" : "cloud"}`}>{ENGINE_LABELS[engine]}</span>;
}

function Replay({ id }: { id: string }) {
  const [, setPane] = useShared(pane);
  const [detail, setDetail] = useState<ConversationDetail | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let stale = false;
    setError(null);
    loadDetail(id).then((value) => { if (!stale) setDetail(value); })
      .catch((err: unknown) => { if (!stale) setError(err instanceof Error ? err.message : String(err)); });
    return () => { stale = true; };
  }, [id, attempt]);
  const view = detail ? replayView(detail) : null;
  const engine = detail ? conversationEngine(undefined, detail) : null;
  return (
    <div className="cv-pane cv-replay">
      <div className="cv-bar">
        <button type="button" className="button compact" onClick={() => setPane({ kind: "history" })}>← 历史对话</button>
        <span className="cv-readonly">回看 · 只读</span>
        <span className="spacer" />
        {detail && <span className="small muted"><Time ms={detail.startedMs} /></span>}
        {engine && <EngineMark engine={engine} />}
      </div>
      {error && (
        <div className="cv-failure" role="alert">
          <span className="cv-failure-title">读取失败</span><span>{error}</span>
          <button type="button" className="button compact" onClick={() => setAttempt((n) => n + 1)}>重试</button>
        </div>
      )}
      {!view && !error && <Loading>读取对话记录…</Loading>}
      {view && <Transcript view={view} live={false} />}
      {view && view.phase === "ended" && <EndLine view={view} replay limits={detail?.limits ?? null} />}
      {view && view.phase !== "ended" && <ErrorLine>这段对话还在进行，回看只显示读取那一刻的内容。</ErrorLine>}
    </div>
  );
}

/** Opens the conversation tab's live view (used by the messages tab and when a conversation starts). */
export const showLiveConversation = () => pane.set({ kind: "live" });
