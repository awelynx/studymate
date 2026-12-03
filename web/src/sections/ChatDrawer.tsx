import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type CSSProperties } from "react";
import { api, request } from "../api/client";
import { describe, useNow, useStore } from "../store";
import { readStream } from "../lib/sse";
import { chatStreamOutcome, chatTurns, interruptedTurns, isVoiceTurn, runningTurn, turnProgress, type Turn } from "../lib/chat";
import {
  TURN_REASONS, VOICE_CODES, codeText, dialogueHealth, joinSegments, pttBlock, roundRecord, stageView, voiceFailure, voiceRounds,
  micPlace, wakeHealth, type StageView, type VoiceRound,
} from "../lib/voiceDialogue";
import { PttControl, StageBar, VoiceOnlyEntry, VoiceTag, VoiceTimings, WakeRow, wakeSwitch } from "./VoiceTalk";
import type { StreamEvent } from "../api/types";
import { Badge, Collapsible, Empty, ErrorLine, JsonView, Segmented, Time } from "../components/ui";
import { duration } from "../lib/time";
import { conversationChatIds } from "../lib/conversation";
import { sharedValue, useShared } from "../lib/route";
import { ConversationPane, showLiveConversation, useConversation } from "./Conversation";
import { VoicePicker } from "./VoicePicker";
import { VoiceNotReady, voiceReady } from "./VoiceNotReady";


/** Which part of the drawer shows: typed and push-to-talk messages, or the continuous conversation. */
type DrawerTab = "messages" | "conversation";
const drawerTab = sharedValue<DrawerTab>("messages");

/** Typed and push-to-talk turns; turns of a continuous conversation are shown by the conversation view instead. */
export function useChatTurns() {
  const { log } = useStore();
  return useMemo(() => {
    const inConversation = conversationChatIds(log.events);
    return chatTurns(log.events).filter((turn) => !inConversation.has(turn.id));
  }, [log.events]);
}

export function useVoiceRounds() {
  const { log } = useStore();
  return useMemo(() => voiceRounds(log.events), [log.events]);
}

const WIDTH_KEY = "studymate.dashboard.chatWidth";
export const CHAT_DEFAULT_WIDTH = 420;
// On a 1280 screen the default leaves the sensor and decision columns readable.
const defaultWidth = () => Math.min(CHAT_DEFAULT_WIDTH, Math.round(window.innerWidth * 0.3));
const MIN_WIDTH = 320;
// The main area keeps at least this much room, so the sensor and decision columns stay readable.
const MAIN_MIN = 880;
const maxWidth = () => Math.max(MIN_WIDTH, Math.min(720, window.innerWidth - MAIN_MIN));
const clampWidth = (value: number) => Math.min(maxWidth(), Math.max(MIN_WIDTH, Math.round(value)));

/** Drawer width, remembered across reloads. */
export function useChatWidth() {
  const [width, setWidth] = useState(() => {
    try {
      const stored = Number(localStorage.getItem(WIDTH_KEY));
      return Number.isFinite(stored) && stored >= MIN_WIDTH ? stored : defaultWidth();
    } catch {
      return defaultWidth();
    }
  });
  // Re-clamp when the window shrinks; the remembered width is kept and comes back when there is room.
  const [, setViewport] = useState(0);
  useEffect(() => {
    const onResize = () => setViewport(window.innerWidth);
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);
  const save = useCallback((value: number) => {
    const next = clampWidth(value);
    setWidth(next);
    try {
      localStorage.setItem(WIDTH_KEY, String(next));
    } catch {
      // Remembering the width is a convenience only.
    }
  }, []);
  return [clampWidth(width), save] as const;
}

export function ChatDrawer({ open, onClose, width, onResize, resizing, setResizing }: {
  open: boolean; onClose: () => void; width: number; onResize: (width: number) => void;
  resizing: boolean; setResizing: (value: boolean) => void;
}) {
  const { mergeChat, notify, health, voiceStage, refreshHealth, resolve } = useStore();
  const ready = voiceReady(health.value);
  const turns = useChatTurns();
  const rounds = useVoiceRounds();
  const [message, setMessage] = useState("");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [cancelling, setCancelling] = useState<number | null>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const composing = useRef(false);
  const following = useRef(true);
  const [showLatest, setShowLatest] = useState(false);
  // Turns whose POST /chat stream ended without a terminal event; shown as interrupted unless an end arrives later.
  const interrupted = useSyncExternalStore(interruptedTurns.subscribe, interruptedTurns.get, interruptedTurns.get);
  // A send the service never confirmed (no chat_start): the text stays in the input box.
  const [unconfirmed, setUnconfirmed] = useState<string | null>(null);
  const running = runningTurn(turns, interrupted);
  const now = useNow(100);
  // Text and voice exclude each other: a typed turn blocks push-to-talk, a voice round blocks sending.
  const dialogue = health.value ? dialogueHealth(health.value.voice) : null;
  const wake = wakeHealth(health.value?.voice);
  const mic = micPlace(health.value?.voice);
  // A newer /health replaces the answer of the last wake switch.
  useEffect(() => { wakeSwitch.settle(); }, [health.value]);
  const stage = stageView(voiceStage, now, { cloud: dialogue?.cloudAudio });
  const runningText = running !== null && !isVoiceTurn(running) ? running : null;
  const voiceBusy = stage.active || (running !== null && isVoiceTurn(running));
  const conversation = useConversation();
  const [tab, setTab] = useShared(drawerTab);
  // A conversation that starts (here, or found running when the page opens) brings its tab forward once.
  const shownFor = useRef<string | null>(null);
  useEffect(() => {
    const id = conversation.active ? conversation.view?.id ?? null : null;
    if (id && shownFor.current !== id) {
      shownFor.current = id;
      showLiveConversation();
      setTab("conversation");
    }
  }, [conversation.active, conversation.view?.id, setTab]);
  const block = conversation.active
    ? { code: "conversation_active", text: "连续对话进行中，结束后才能按住说话", tone: "warn" as const }
    : pttBlock(dialogue, runningText !== null || sending);
  // One timeline. A voice round is one item from the moment its capture ended (「识别中…」) through its transcript,
  // reply and end, keyed by voice_turn_id, so the placeholder bubble becomes the real one in place. Typed turns and
  // older voice turns without a voice_turn_id keep their chat id.
  const timeline = useMemo(() => {
    const byChat = new Map<number, VoiceRound>();
    for (const round of rounds.values()) if (round.chatTurnId !== null) byChat.set(round.chatTurnId, round);
    const items: { key: string; at: number; turn: Turn | null; round: VoiceRound | null }[] = [];
    const placed = new Set<string>();
    for (const turn of turns) {
      if (!isVoiceTurn(turn)) {
        items.push({ key: `c:${turn.id}`, at: turn.startedAt, turn, round: null });
        continue;
      }
      const round = byChat.get(turn.id) ?? null;
      const id = round?.voiceTurnId ?? (typeof turn.end?.data.voice_turn_id === "string" ? turn.end.data.voice_turn_id : null);
      if (id) placed.add(id);
      items.push({ key: id ? `v:${id}` : `c:${turn.id}`, at: round?.startedTs ?? turn.startedAt, turn, round: round ?? (id ? rounds.get(id) ?? null : null) });
    }
    for (const round of rounds.values()) {
      if (placed.has(round.voiceTurnId) || round.chatTurnId !== null) continue;
      // Not captured yet: the stage bar covers it. Captured without a transcript yet, or ended without one.
      if (!round.captured && !round.final) continue;
      items.push({ key: `v:${round.voiceTurnId}`, at: round.startedTs ?? round.final?.ts ?? 0, turn: null, round });
    }
    return items.sort((a, b) => a.at - b.at);
  }, [turns, rounds]);
  const drawerRef = useRef<HTMLElement>(null);
  // A closed drawer keeps its DOM for the slide-out; inert keeps it out of Tab order and assistive tech.
  useEffect(() => {
    drawerRef.current?.toggleAttribute("inert", !open);
  }, [open]);

  // Auto-scroll only while the reader is at the bottom; scrolling up stops it until they come back or click
  // 「回到最新」. Programmatic scrolls do not count as the reader leaving.
  const last = turns[turns.length - 1];
  // Voice rounds grow by transcript and played segments; the newest few are enough to notice it.
  const voiceKey = timeline.slice(-3).map((item) => item.round
    ? `${item.round.captured ? 1 : 0}.${item.round.transcript?.length ?? 0}.${item.round.segments.length}.${item.round.final?.seq ?? 0}` : "").join("/");
  const contentKey = `${turns.length}:${last?.steps.length}:${last?.text.length}:${last?.end?.seq}:${sending}:${interrupted.size}:${unconfirmed}:${timeline.length}:${voiceKey}`;
  useLayoutEffect(() => {
    const list = listRef.current;
    if (!list || !open) return;
    if (following.current) list.scrollTop = list.scrollHeight;
    else setShowLatest(true);
  }, [contentKey, open]);

  // A window or drawer resize changes the list height; a reader who was following stays at the newest message.
  useEffect(() => {
    const list = listRef.current;
    if (!list) return;
    const observer = new ResizeObserver(() => {
      if (following.current) list.scrollTop = list.scrollHeight;
    });
    observer.observe(list);
    return () => observer.disconnect();
  }, []);

  const onScroll = () => {
    const list = listRef.current;
    if (!list) return;
    const gap = list.scrollHeight - list.scrollTop - list.clientHeight;
    if (gap < 8) {
      following.current = true;
      setShowLatest(false);
    } else if (gap > 48) {
      following.current = false;
    }
  };

  const toLatest = () => {
    const list = listRef.current;
    following.current = true;
    setShowLatest(false);
    if (list) list.scrollTop = list.scrollHeight;
  };

  // Scrolling follows only if the reader was already at the bottom; sending does not pull them down.
  const send = async (override?: string) => {
    const text = (override ?? message).trim();
    if (!text || sending || running || voiceBusy || conversation.active) return;
    setSending(true);
    setError(null);
    setUnconfirmed(null);
    const delivered: StreamEvent[] = [];
    let response: Response;
    try {
      response = await request("POST", "/chat", { message: text });
    } catch (err) {
      // The request itself failed: nothing reached the service, the text is still in the input box.
      const failure = voiceFailure(err);
      setError(failure.code === "voice_busy" ? `没有发送：${VOICE_CODES.voice_busy}` : `发送失败：${describe(err)}`);
      notify("chat", err);
      setSending(false);
      return;
    }
    // Normal EOF, a read error and an aborted body all end the same way when no terminal event arrived.
    let readError: unknown = null;
    try {
      // The turn's events also arrive on the global stream; both are merged by seq.
      await readStream(response, (events) => {
        delivered.push(...events);
        // The input is cleared only once the service confirmed the turn, so its message shows in the list.
        if (events.some((event) => event.kind === "chat_start")) setMessage((current) => (current.trim() === text ? "" : current));
        mergeChat(events);
      });
    } catch (err) {
      readError = err;
    }
    const outcome = chatStreamOutcome(delivered);
    if (outcome.terminal) resolve("chat");
    if (!outcome.terminal) {
      if (outcome.turnId !== null) interruptedTurns.add(outcome.turnId);
      else {
        setMessage((current) => (current.trim() ? current : text));
        setUnconfirmed(text);
      }
      notify("chat", readError ?? new Error("对话连接中断，本轮未完成"));
    }
    setSending(false);
  };

  const cancel = async (turn: Turn) => {
    setCancelling(turn.id);
    setError(null);
    try {
      await api.cancelTurn(turn.id);
      resolve("chat-cancel");
    } catch (err) {
      setError(`取消失败：${describe(err)}`);
      notify("chat-cancel", err);
      setCancelling(null);
    }
  };
  useEffect(() => {
    if (cancelling !== null && turns.find((t) => t.id === cancelling)?.end) setCancelling(null);
  }, [turns, cancelling]);

  return (
    <aside id="chat-drawer" className={`drawer${open ? " open" : ""}${resizing ? " resizing" : ""}`}
      style={{ "--drawer-w": `${width}px` } as CSSProperties} aria-label="与 Agent 对话" ref={drawerRef}>
      <ResizeHandle width={width} onResize={onResize} onActive={setResizing} />
      <div className="drawer-inner">
        <header className="drawer-head">
          <h2>对话</h2>
          <Segmented<DrawerTab> label="对话方式" value={tab} onChange={setTab} options={[
            { value: "messages", label: "消息" },
            { value: "conversation", label: conversation.active ? "连续对话 · 进行中" : "连续对话" },
          ]} />
          <span className="spacer" />
          {ready && <VoicePicker conversation={conversation} />}
          <button type="button" className="icon-button" aria-label="收起对话" onClick={onClose}>×</button>
        </header>
        {tab === "conversation" ? <ConversationPane open={open} conversation={conversation} voiceReady={ready !== false} /> : <>
        <div className="chat-scroll">
          <div className="chat-list" ref={listRef} onScroll={onScroll}>
            {timeline.length === 0 && !sending && <Empty>还没有对话。</Empty>}
            {timeline.map(({ key, turn, round }) => (turn && !isVoiceTurn(turn) ? (
              <TurnView key={key} turn={turn} now={now} cancelling={cancelling === turn.id} onCancel={() => void cancel(turn)}
                interrupted={interrupted.has(turn.id) && turn.end === null}
                onRetry={running || sending || voiceBusy || !turn.message ? undefined : () => void send(turn.message ?? "")} />
            ) : !turn && round?.final ? (
              <VoiceOnlyEntry key={key} record={roundRecord(null, round)!} phase={round.final.phase} ts={round.final.ts} />
            ) : (
              <VoiceTurnView key={key} turn={turn} now={now} voice={round} stage={stage} cloud={dialogue?.provider === "openai"} />
            )))}
            {unconfirmed !== null && !sending && (
              <div className="terminal terminal-bad" role="alert">
                <Badge tone="bad">连接中断</Badge>
                <span>本轮未完成：服务没有确认收到这条消息，内容仍在输入框。</span>
                <button type="button" className="button compact" disabled={running !== null} onClick={() => void send()}>重试</button>
              </div>
            )}
            {sending && !running && (
              <div className="progress-line" role="status"><span className="spinner small" aria-hidden />正在发送…</div>
            )}
          </div>
          {showLatest && (
            <button type="button" className="new-pill bottom" onClick={toLatest}>回到最新</button>
          )}
        </div>
        <StageBar view={stage} cloud={dialogue?.cloudAudio ?? false} />
        <footer className="chat-input">
          {error && <ErrorLine>{error}</ErrorLine>}
          <form onSubmit={(e) => { e.preventDefault(); void send(); }}>
            <textarea value={message} rows={2} aria-label="消息"
              placeholder="输入消息，Enter 发送，Shift+Enter 换行"
              onChange={(e) => setMessage(e.target.value)}
              onCompositionStart={() => { composing.current = true; }}
              onCompositionEnd={() => { composing.current = false; }}
              onKeyDown={(e) => {
                const ime = composing.current || e.nativeEvent.isComposing || e.keyCode === 229;
                if (e.key === "Enter" && !e.shiftKey && !ime) {
                  e.preventDefault();
                  void send();
                }
              }} />
            {runningText ? (
              <button type="button" className="button danger" disabled={cancelling !== null}
                onClick={() => void cancel(runningText)}>
                {cancelling !== null ? "取消中…" : "取消本轮"}
              </button>
            ) : (
              <button type="submit" className="button primary" disabled={!message.trim() || sending || voiceBusy || conversation.active}>发送</button>
            )}
          </form>
          {runningText && (
            <div className="muted small">服务一次只处理一轮。可以先写下一条，本轮结束后再发送。</div>
          )}
          {conversation.active && !runningText && (
            <div className="input-note">连续对话进行中，文字和按住说话先暂停；可以先写下一条。</div>
          )}
          {voiceBusy && !runningText && !conversation.active && (
            <div className="input-note">{VOICE_CODES.voice_busy}；可以先写下一条。</div>
          )}
          {ready === false ? <VoiceNotReady /> : <>
          <PttControl open={open} block={block} interrupt={stage.active} now={now} stage={voiceStage} health={dialogue} mic={mic} />
          <div className="chat-conversation-entry">
            <span className="chat-conversation-text">
              <strong>连续对话</strong>
              <span className="muted">多轮免按键，边说边出文字</span>
            </span>
            <button type="button" className="button compact" onClick={() => { showLiveConversation(); setTab("conversation"); }}>
              {conversation.active ? "回到对话" : "打开"}
            </button>
          </div>
          <WakeRow wake={wake} health={dialogue} mic={mic} onChanged={refreshHealth}
            inputLoading={ready === true && (health.value?.voice as { input_reason?: unknown }).input_reason === "loading"} />
          </>}
        </footer>
        </>}
      </div>
    </aside>
  );
}

/** Drag or arrow keys to resize; no easing while dragging. Escape or a lost capture restores the start width. */
function ResizeHandle({ width, onResize, onActive }: {
  width: number; onResize: (width: number) => void; onActive: (value: boolean) => void;
}) {
  const drag = useRef<{ x: number; width: number; id: number } | null>(null);
  const end = (restore: boolean) => {
    const current = drag.current;
    drag.current = null;
    onActive(false);
    if (restore && current) onResize(current.width);
  };
  return (
    <div className="drawer-resize" role="separator" aria-orientation="vertical" aria-label="调整对话宽度"
      aria-valuenow={width} aria-valuemin={MIN_WIDTH} aria-valuemax={maxWidth()} tabIndex={0}
      onPointerDown={(e) => {
        if (e.button !== 0) return;
        e.currentTarget.setPointerCapture(e.pointerId);
        drag.current = { x: e.clientX, width, id: e.pointerId };
        onActive(true);
        e.preventDefault();
      }}
      onPointerMove={(e) => {
        const current = drag.current;
        if (current) onResize(current.width + (current.x - e.clientX));
      }}
      onPointerUp={() => end(false)}
      onPointerCancel={() => end(true)}
      onLostPointerCapture={() => { if (drag.current) end(false); }}
      onKeyDown={(e) => {
        if (e.key === "Escape" && drag.current) {
          end(true);
          return;
        }
        const step = e.shiftKey ? 64 : 16;
        if (e.key === "ArrowLeft") onResize(width + step);
        else if (e.key === "ArrowRight") onResize(width - step);
        else if (e.key === "Home") onResize(MIN_WIDTH);
        else if (e.key === "End") onResize(maxWidth());
        else return;
        e.preventDefault();
      }}
      onDoubleClick={() => onResize(defaultWidth())}
      title="拖动调整宽度，双击恢复默认" />
  );
}

/** One-line preview of a JSON value for a collapsed tool result. */
export function jsonPreview(value: unknown, max = 80): string {
  let text: string;
  try {
    text = typeof value === "string" ? value : JSON.stringify(value) ?? String(value);
  } catch {
    text = String(value);
  }
  return text.length > max ? `${text.slice(0, max)}…` : text;
}

function TurnView({ turn, now, cancelling, onCancel, interrupted, onRetry }: {
  turn: Turn; now: number; cancelling: boolean; onCancel: () => void; interrupted: boolean; onRetry?: () => void;
}) {
  const end = turn.end;
  const elapsed = end && Array.isArray(end.data.model_elapsed_ms) ? (end.data.model_elapsed_ms as number[]) : null;
  const progress = interrupted ? null : turnProgress(turn);
  const total = end ? duration(end.ts_ms - turn.startedAt) : null;
  return (
    <div className="turn">
      <div className="msg msg-user">
        <div className="msg-meta"><span>你</span><Time ms={turn.startedAt} /><span className="muted">#{turn.id}</span></div>
        <div className="msg-body">{turn.message ?? <span className="muted">（消息不在缓存中）</span>}</div>
      </div>
      {turn.steps.map((step) => (
        <div key={step.seq} className="step">
          {step.kind === "chat_tool_call" ? (
            <Collapsible summary={<><Badge tone="accent">工具调用</Badge> <code className="mono">{String(step.data.name)}</code>
              {typeof step.data.model_elapsed_ms === "number" && <span className="muted small"> 模型 {duration(step.data.model_elapsed_ms)}</span>}
              <span className="json-preview" title={jsonPreview(step.data.arguments_json, 4000)}>{jsonPreview(step.data.arguments_json, 60)}</span></>}>
              <JsonView value={tryParse(step.data.arguments_json)} />
            </Collapsible>
          ) : step.kind === "chat_tool_result" ? (
            <Collapsible summary={<><Badge>工具结果</Badge> <code className="mono">{String(step.data.name)}</code>
              <span className="json-preview" title={jsonPreview(step.data.result, 4000)}>{jsonPreview(step.data.result)}</span></>}>
              <JsonView value={step.data.result} />
            </Collapsible>
          ) : (
            <Collapsible summary={<Badge>{step.kind}</Badge>}><JsonView value={step.data} /></Collapsible>
          )}
        </div>
      ))}
      {(turn.text || end?.kind === "chat_end") && (
        <div className="msg msg-agent">
          <div className="msg-meta"><span>Agent</span>{end && <Time ms={end.ts_ms} />}</div>
          <div className="msg-body">{turn.text || String(end?.data.reply ?? "")}</div>
        </div>
      )}
      {progress && (
        <div className="progress-line">
          <span className="spinner small" aria-hidden />
          <span className="progress-label" aria-live="polite">{cancelling ? "正在取消…" : progress.label}</span>
          <span className="muted num" title="这一步已等待 / 整轮已等待">
            本步 {duration(now - progress.stepStartedAt)} · 整轮 {duration(now - progress.turnStartedAt)}
          </span>
          <span className="spacer" />
          <button type="button" className="button danger compact" disabled={cancelling} onClick={onCancel}>取消本轮</button>
        </div>
      )}
      {interrupted && (
        <div className="terminal terminal-bad" role="alert">
          <Badge tone="bad">连接中断</Badge>
          <span>本轮未完成：对话连接在结束前断开，没有收到终止事件。</span>
          {onRetry && <button type="button" className="button compact" onClick={onRetry}>重试</button>}
        </div>
      )}
      {end?.kind === "chat_error" && (
        <div className="terminal terminal-bad" role="status">
          <Badge tone="bad">出错</Badge>
          <span>本轮已终止，错误码 <code className="mono">{String(end.data.code)}</code><span className="muted">，用时 {total}</span></span>
        </div>
      )}
      {end?.kind === "chat_cancel" && (
        <div className="terminal terminal-warn" role="status">
          <Badge tone="warn">已取消</Badge>
          <span>本轮已取消，后续步骤不会执行<span className="muted">，用时 {total}</span></span>
        </div>
      )}
      {end?.kind === "chat_end" && elapsed && elapsed.length > 0 && (
        <div className="step small muted">完成，用时 {total}；模型耗时 {elapsed.map((ms) => duration(ms)).join(" + ")}</div>
      )}
    </div>
  );
}

function tryParse(value: unknown) {
  if (typeof value !== "string") return value;
  try {
    return JSON.parse(value);
  } catch {
    return value;
  }
}

/** Chinese for the trigger of a round: how it started. */
const TRIGGER_LABELS: Record<string, string> = { ptt: "按住说话", followup: "自动接话", wake: "唤醒词" };

/**
 * One voice round, from the end of capture to its end. The user bubble shows 「识别中…」 until the transcript arrives
 * and is then filled in place. The reply bubble appears with the first segment the board starts playing and grows a
 * segment at a time; at the end the stored reply replaces it silently (the same text in the normal case). The stage
 * shows while it runs; afterwards the end (interrupted, failed, its reason) and the timings, read from /chat/history
 * when the chat end carries them, else from this page's live events.
 */
function VoiceTurnView({ turn, now, voice, stage, cloud }: {
  turn: Turn | null; now: number; voice: VoiceRound | null; stage: StageView; cloud: boolean;
}) {
  const end = turn?.end ?? null;
  const startedAt = turn?.startedAt ?? voice?.startedTs ?? now;
  const total = end ? duration(end.ts_ms - startedAt) : null;
  const stored = end && typeof end.data.reply === "string" && end.data.reply ? end.data.reply : null;
  // Live segments while it plays; at the end the stored reply wins, and an interrupted round keeps what was played.
  const played = voice && voice.segments.length ? joinSegments(voice.segments, cloud) : null;
  const reply = end ? stored ?? played : played;
  const reason = end ? (typeof end.data.reason === "string" ? end.data.reason : typeof end.data.code === "string" ? end.data.code : null) : null;
  const message = turn?.message ?? voice?.transcript ?? null;
  const current = !end && voice !== null && stage.voiceTurnId === voice.voiceTurnId;
  const trigger = typeof end?.data.trigger === "string" ? end.data.trigger : voice?.trigger ?? null;
  const record = roundRecord(end?.data, voice);
  const tag = <VoiceTag />;
  return (
    <div className="turn">
      <div className="msg msg-user">
        <div className="msg-meta"><span>你</span>{tag}<Time ms={startedAt} />{turn && <span className="muted">#{turn.id}</span>}
          {trigger && trigger !== "ptt" && <span className="muted">{TRIGGER_LABELS[trigger] ?? trigger}</span>}
          {voice && voice.round > 1 && <span className="muted">第 {voice.round} 轮</span>}</div>
        <div className="msg-body">{message ?? (turn ? <span className="muted">（消息不在缓存中）</span> : <span className="msg-pending">识别中…</span>)}</div>
      </div>
      {reply && (
        <div className="msg msg-agent">
          <div className="msg-meta"><span>Agent</span>{tag}{end && <Time ms={end.ts_ms} />}</div>
          <div className="msg-body">{reply}</div>
        </div>
      )}
      {!end && (
        <div className="progress-line voice-progress">
          <span className="spinner small" aria-hidden />
          <span className="progress-label">{current ? stage.label : "语音对话进行中"}</span>
          {current && stage.detail && <span className="muted-on-accent">{stage.detail}</span>}
          <span className="muted-on-accent num">整轮 {duration(now - startedAt)}</span>
          <span className="spacer" />
          <span className="muted-on-accent small">按住说话可打断</span>
        </div>
      )}
      {end?.kind === "chat_error" && (
        <div className="terminal terminal-bad" role="status">
          <Badge tone="bad">出错</Badge>
          <span>语音这一轮已终止：{codeText(reason, TURN_REASONS) ?? "服务没有给出原因"}{reason && <> <code className="mono">{reason}</code></>}
            <span className="muted">，用时 {total}</span></span>
        </div>
      )}
      {end?.kind === "chat_cancel" && (
        <div className="terminal terminal-warn" role="status">
          <Badge tone="warn">已打断</Badge>
          <span>被新的语音对话打断，{reply ? "回复停在已播出的部分" : "回复没有播出"}
            {reason && <>（{codeText(reason, TURN_REASONS)}）</>}<span className="muted">，用时 {total}</span></span>
        </div>
      )}
      {end?.kind === "chat_end" && reason && (
        <div className="terminal terminal-quiet" role="status">
          <Badge>结束</Badge><span>{codeText(reason, TURN_REASONS)} <code className="mono">{reason}</code></span>
        </div>
      )}
      {record && (end || voice?.final) && <VoiceTimings record={record} />}
    </div>
  );
}
