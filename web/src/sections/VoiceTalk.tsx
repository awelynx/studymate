import { useEffect, useRef, useState, useSyncExternalStore, type ReactNode } from "react";
import { api } from "../api/client";
import { Badge, Time } from "../components/ui";
import {
  PTT_LIMIT_MS, PTT_WARN_MS, PttController, TURN_REASONS, WakeSwitch, bindPageReleases, cloudShare, codeText, listeningSince,
  pressPhase, pttBlock, spendLevel, timingView, formatCloudAmount, wakeReasonText,
  type DialogueHealth, type PttBlock, type PttVia, type ReleaseCause, type RoundRecord, type Stage, type StageState,
  type StageView, type WakeHealth,
} from "../lib/voiceDialogue";

/** Seconds with one decimal, for the hold timer, countdowns and summaries. */
export const seconds = (ms: number | null) => (ms === null ? "—" : `${(Math.max(0, ms) / 1000).toFixed(1)} 秒`);

const REQUEST_TIMEOUT_MS = 8_000;

export function VoiceTag() {
  return <span className="voice-tag" title="来自语音对话"><MicIcon size={11} />语音</span>;
}

/** One controller per page: the hold-to-talk gesture is a single physical button on the service computer's mic. */
export const ptt = new PttController(async (kind, voiceTurnId) => {
  const signal = AbortSignal.timeout(REQUEST_TIMEOUT_MS);
  const answer = kind === "start" ? await api.voiceTurnStart(signal) : await api.voiceTurnStop(voiceTurnId, signal);
  return answer.voice_turn_id ?? null;
}, Date.now, (voiceTurnId) => {
  // The page is going away: a keepalive request is the one that can still leave.
  try {
    void fetch("/voice/turn/stop", {
      method: "POST", keepalive: true,
      headers: voiceTurnId ? { "Content-Type": "application/json" } : undefined,
      body: voiceTurnId ? JSON.stringify({ voice_turn_id: voiceTurnId }) : undefined,
    }).catch(() => undefined);
  } catch {
    // Nothing more can be done while the page unloads.
  }
});

/** The wake switch: POST /voice/wake, the answer is what shows. */
export const wakeSwitch = new WakeSwitch((enabled) => api.voiceWake(enabled, AbortSignal.timeout(REQUEST_TIMEOUT_MS)));

export function MicIcon({ size = 16 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5"
      strokeLinecap="round" strokeLinejoin="round" aria-hidden focusable="false">
      <rect x="5.5" y="1.75" width="5" height="8" rx="2.5" />
      <path d="M3 7.5a5 5 0 0 0 10 0M8 12.5v2" />
    </svg>
  );
}

export function SpeakerIcon() {
  return (
    <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5"
      strokeLinecap="round" strokeLinejoin="round" aria-hidden focusable="false">
      <path d="M2.5 6h2.25L8 3v10L4.75 10H2.5z" />
      <path className="wave wave-1" d="M10.5 6a2.5 2.5 0 0 1 0 4" />
      <path className="wave wave-2" d="M12.25 4.25a5 5 0 0 1 0 7.5" />
    </svg>
  );
}

export function CloudIcon({ size = 14 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5"
      strokeLinecap="round" strokeLinejoin="round" aria-hidden focusable="false">
      <path d="M4.5 12.5h7.25a2.75 2.75 0 0 0 .35-5.48A4 4 0 0 0 4.4 6.6 3 3 0 0 0 4.5 12.5z" />
    </svg>
  );
}

/** Standing by for the wake word: a small ear-like wave. */
export function WakeIcon({ size = 12 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.6"
      strokeLinecap="round" aria-hidden focusable="false">
      <path d="M3 8v0M6 5.5v5M9 3.5v9M12 6v4" />
    </svg>
  );
}

/** Activity bars while the service listens: an activity sign, not a level meter (the page has no audio). */
function ListeningBars({ still = false }: { still?: boolean }) {
  return <span className={`listen-bars${still ? " still" : ""}`} aria-hidden><i /><i /><i /><i /></span>;
}

function StageIcon({ stage }: { stage: Stage }) {
  if (stage === "listening" || stage === "followup") return <ListeningBars />;
  if (stage === "preparing") return <ListeningBars still />;
  if (stage === "recognizing" || stage === "thinking" || stage === "connecting") return <span className="spinner small" aria-hidden />;
  if (stage === "answering") return <span className="stage-speaker"><SpeakerIcon /></span>;
  if (stage === "error" || stage === "lost") {
    return (
      <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" aria-hidden focusable="false">
        <circle cx="8" cy="8" r="6.25" /><path d="M8 4.75v3.75M8 11.1v.15" />
      </svg>
    );
  }
  if (stage === "cancelled" || stage === "empty") {
    return (
      <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" aria-hidden focusable="false">
        <circle cx="8" cy="8" r="6.25" /><path d="M5.25 8h5.5" />
      </svg>
    );
  }
  return (
    <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden focusable="false">
      <circle cx="8" cy="8" r="6.25" /><path d="M5.25 8.25l1.9 1.9 3.6-3.9" />
    </svg>
  );
}

/** Four cells whatever the mode: connecting and the OpenAI submit share the second one, so the track never shifts. */
const STEPS: { key: string; label: string; cloud: string; stages: Stage[] }[] = [
  { key: "listen", label: "听", cloud: "听", stages: ["preparing", "listening", "followup"] },
  { key: "recognize", label: "识别", cloud: "提交", stages: ["recognizing", "connecting"] },
  { key: "think", label: "思考", cloud: "思考", stages: ["thinking"] },
  { key: "answer", label: "回答", cloud: "回答", stages: ["answering"] },
];

/**
 * The current round above the input area. It opens with a round and collapses after the end. Each stage has a
 * name, its own sign (activity bars, spinner, speaker) and a step track, so it does not rely on colour.
 */
export function StageBar({ view, cloud }: { view: StageView; cloud: boolean }) {
  // Keep the last visible content while collapsing, so the bar does not empty out before it closes.
  const shown = useRef(view);
  if (view.visible) shown.current = view;
  const content = shown.current;
  // Announce each stage once; the countdown never enters the live region.
  const [announce, setAnnounce] = useState("");
  const key = view.visible ? `${view.voiceTurnId}:${view.stage}` : "";
  useEffect(() => {
    if (view.visible) setAnnounce(`语音对话：${view.label}${view.stage === "followup" ? `，第 ${view.round} 轮` : ""}`);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);
  const current = STEPS.findIndex((step) => step.stages.includes(content.stage));
  const finished = ["ended", "empty", "cancelled", "error", "lost"].includes(content.stage);
  return (
    <div className={`stage-wrap${view.visible ? " open" : ""}`}>
      <div className="stage-clip">
        <div className={`voice-stage stage-${content.stage}`} role="group" aria-label="语音对话阶段" aria-hidden={!view.visible}>
          <div className="stage-main">
            <span className="stage-icon"><StageIcon stage={content.stage} /></span>
            <span className="stage-label">{content.label}</span>
            {content.detail && <span className="stage-detail">{content.detail}</span>}
            <span className="spacer" />
            {content.stage === "followup" && content.remainingMs !== null && (
              <span className="stage-count num" title="接话窗口剩余时间">剩 {seconds(content.remainingMs)}</span>
            )}
            {content.trigger === "wake" && <span className="stage-round">唤醒</span>}
            {content.round !== null && <span className="stage-round num">第 {content.round} 轮</span>}
          </div>
          {!finished && content.stage !== "idle" && (
            <ol className="stage-steps" aria-hidden>
              {STEPS.map((step, index) => (
                <li key={step.key} className={index < current ? "done" : index === current ? "current" : ""}>
                  {content.stage === "connecting" && index === 1 ? "连接" : cloud ? step.cloud : step.label}
                </li>
              ))}
            </ol>
          )}
        </div>
      </div>
      <span className="sr-only" aria-live="polite">{announce}</span>
    </div>
  );
}

/**
 * The privacy line beside the control. Cloud mode: always visible, where the voice goes and today's estimate against
 * the cap. Local mode: a quiet line that the voice stays on this computer.
 */
function PrivacyLine({ health, mic }: { health: DialogueHealth | null; mic: "board" | "local" }) {
  // Off by configuration (backend none): nothing is sent anywhere, so no privacy line.
  if (!health?.known || health.backend === "none") return null;
  const share = cloudShare(health);
  if (share) {
    const level = spendLevel(health);
    return (
      <div className="cloud-notice" role="note">
        <CloudIcon />
        <span className="cloud-text">{share === "audio" ? "按住说话时，你的声音会发送到 OpenAI" : "你说的话会转成文字发送到 OpenAI"}</span>
        <span className={`cloud-spend spend-${level}`}>
          今日估算 <span className="num">{formatCloudAmount(health.todayUsd)}</span> / 上限 <span className="num">{formatCloudAmount(health.capUsd)}</span>
          {level === "near" && "，接近上限"}{level === "reached" && "，已到上限"}
        </span>
      </div>
    );
  }
  if (health.provider === "local") {
    return <div className="local-notice">{mic === "board" ? "本机处理，声音只在摄像头板和这台电脑之间" : "本机处理，声音不离开这台电脑"}</div>;
  }
  return null;
}

/**
 * Hold-to-talk. Every way a press ends goes through ptt.release(cause): pointer up, pointer cancel, lost capture,
 * focus leaving, Escape, key up, the drawer closing, the control becoming disabled, unmount, and (bindPageReleases)
 * the window losing focus, a hidden page, a route change and the page being left (keepalive stop).
 *
 * What the control shows follows the service's phase for this press: 「准备收音」 until the service reports listening,
 * the hold timer and the 20 s limit from the service's listening start, and 「收音已结束，可以松开」 once it moved on.
 */
export function PttControl({ open, block, interrupt, now, stage, health, mic }: {
  open: boolean; block: PttBlock | null; interrupt: boolean; now: number; stage: StageState; health: DialogueHealth | null;
  mic: "board" | "local";
}) {
  const state = useSyncExternalStore(ptt.subscribe, ptt.get, ptt.get);
  const pointer = useRef<number | null>(null);
  const disabled = block !== null;
  const release = (cause: ReleaseCause) => {
    pointer.current = null;
    ptt.release(cause);
  };

  useEffect(() => {
    const unbind = bindPageReleases(window, document, release);
    return () => {
      unbind();
      release("unmount");
    };
  }, []);
  useEffect(() => {
    if (!open) release("drawer-closed");
  }, [open]);
  useEffect(() => {
    if (disabled) release("disabled");
  }, [disabled]);

  const begin = (via: PttVia) => {
    if (disabled) return false;
    return ptt.press(via, interrupt);
  };

  const phase = state.pressed ? pressPhase(stage, state.turnId) : null;
  const since = phase === "listening" ? listeningSince(stage.turn, stage.offset) : null;
  const held = since !== null ? now - since : null;
  const label = state.pressed ? "松开结束" : interrupt ? "按住打断并说话" : "按住说话";
  const hint = state.hintAt !== null && now - state.hintAt < 2_500;

  let status: ReactNode;
  let tone = "muted";
  if (block) {
    tone = block.tone;
    status = (
      <>
        <span className="ptt-reason">{block.text}</span>
        <span className="ptt-note">{mic === "board" ? "收音用的是摄像头板上的麦克风，不是浏览器的。" : "收音用的是运行服务那台电脑上的麦克风，不是浏览器的。"}</span>
      </>
    );
  } else if (phase === "waiting" || phase === "preparing") {
    tone = "live";
    status = <span>准备收音：{state.interrupting ? "已打断上一段回答，" : ""}等服务开麦</span>;
  } else if (phase === "captured") {
    tone = "accent";
    status = <span>收音已结束，可以松开</span>;
  } else if (phase === "listening" && held !== null) {
    if (held >= PTT_WARN_MS) {
      tone = "warn";
      status = <span>收音 <b className="num">{seconds(held)}</b>，还剩 <span className="num">{Math.max(0, Math.ceil((PTT_LIMIT_MS - held) / 1000))}</span> 秒自动结束</span>;
    } else {
      tone = "live";
      status = <span>正在收音 <b className="num">{seconds(held)}</b>{state.interrupting ? "，已打断上一段回答" : ""}</span>;
    }
  } else if (state.error) {
    tone = "bad";
    status = <span>没有开始收音：{state.error.text}</span>;
  } else if (hint) {
    tone = "accent";
    status = <span>按住说话，松开结束</span>;
  } else if (interrupt) {
    tone = "warn";
    status = <span>按下会打断正在进行的语音对话</span>;
  } else {
    status = <span>{mic === "board" ? "用摄像头板的麦克风" : "用运行服务那台电脑的麦克风"}；焦点在按钮上时也可按住空格</span>;
  }

  return (
    <div className="ptt-row">
      <button type="button" id="ptt-button"
        className={`ptt${state.pressed ? " pressed" : ""}${phase === "listening" ? " live" : ""}${interrupt && !state.pressed ? " interrupt" : ""}`}
        disabled={disabled && !state.pressed} aria-describedby="ptt-status"
        onPointerDown={(e) => {
          if (e.pointerType === "mouse" && e.button !== 0) return;
          if (pointer.current !== null) return;
          if (!begin(e.pointerType === "touch" ? "touch" : e.pointerType === "pen" ? "pen" : "mouse")) return;
          pointer.current = e.pointerId;
          e.currentTarget.setPointerCapture(e.pointerId);
          // Keeps a long touch from selecting text or opening the context menu.
          e.preventDefault();
          e.currentTarget.focus({ preventScroll: true });
        }}
        onPointerUp={(e) => { if (e.pointerId === pointer.current) release("pointerup"); }}
        onPointerCancel={(e) => { if (e.pointerId === pointer.current) release("pointercancel"); }}
        onLostPointerCapture={(e) => { if (e.pointerId === pointer.current) release("lostpointercapture"); }}
        onContextMenu={(e) => e.preventDefault()}
        onKeyDown={(e) => {
          if (e.key === " " || e.code === "Space") {
            e.preventDefault();
            if (!e.repeat && pointer.current === null) begin("keyboard");
          } else if (e.key === "Enter") {
            e.preventDefault();
          } else if (e.key === "Escape" && state.pressed) {
            e.preventDefault();
            release("escape");
          }
        }}
        onKeyUp={(e) => {
          if ((e.key === " " || e.code === "Space") && ptt.get().via === "keyboard") {
            e.preventDefault();
            release("keyup");
          }
        }}
        onBlur={() => release("blur")}>
        <span className="ptt-icon">{phase === "listening" ? <ListeningBars /> : <MicIcon />}</span>
        <span className="ptt-label">{label}</span>
      </button>
      <div className="ptt-side">
        <PrivacyLine health={health} mic={mic} />
        <div id="ptt-status" className={`ptt-status tone-${tone}`}>{status}</div>
      </div>
    </div>
  );
}

/**
 * The wake-word switch beside the talk control. On and off go to POST /voice/wake; what shows is the service's
 * answer (no optimistic change), the switch is disabled while a change is on its way and when wake cannot work.
 */
export function WakeRow({ wake, health, mic, onChanged, inputLoading = false }: {
  wake: WakeHealth; health: DialogueHealth | null; mic: "board" | "local"; onChanged: () => void; inputLoading?: boolean;
}) {
  const state = useSyncExternalStore(wakeSwitch.subscribe, wakeSwitch.get, wakeSwitch.get);
  if (!wake.known) return null;
  const shown = state.confirmed ?? wake;
  // Wake needs the voice conversation: when that is unavailable (off, no input, no key, cap reached …) the switch is too.
  const dialogueDown = health !== null && health.known && !health.available ? health.code : null;
  // The recognizer still loading is a wait, not a fault.
  const loading = !shown.available && shown.reason === "wake_recognizer_unavailable" && inputLoading;
  const blocked = loading ? "识别模型加载中" : !shown.available ? wakeReasonText(shown.reason) ?? "唤醒词暂不可用"
    : dialogueDown !== null && !shown.enabled ? codeText(dialogueDown) : null;
  // Off by configuration or still loading is neutral; anything else that blocks wake is a fault.
  const neutral = loading || (shown.available && dialogueDown !== null && pttBlock(health, false)?.tone === "muted");
  const statusText = state.pending ? (shown.enabled ? "正在关闭…" : "正在打开…")
    : loading ? `准备中：${blocked}`
    : blocked ? `不可用：${blocked}`
      : shown.standby ? "待命中"
        : shown.paused ? `暂停待命：${wakeReasonText(shown.reason) ?? "正在切换"}`
          : "已关闭";
  const share = cloudShare(health);
  return (
    <div className="wake-row">
      <label className={`wake-switch${blocked ? " blocked" : ""}`}>
        <input type="checkbox" role="switch" checked={shown.enabled} disabled={state.pending || (blocked !== null && !shown.enabled)}
          aria-describedby="wake-note" onChange={(e) => { void wakeSwitch.toggle(e.target.checked).then(onChanged); }} />
        <span className="wake-track" aria-hidden><span className="wake-thumb" /></span>
        <span className="wake-name">唤醒词「{shown.phrase}」</span>
      </label>
      <span className={`wake-state${shown.standby && !blocked ? " on" : ""}${blocked ? (neutral ? " waiting" : " blocked") : ""}`} aria-live="polite">{statusText}</span>
      {shown.todayCount !== null && shown.todayCount > 0 && <span className="wake-count">今天唤醒 <span className="num">{shown.todayCount}</span> 次</span>}
      <div id="wake-note" className="wake-note">
        {shown.standby && !blocked && <span>说「{shown.phrase}」可以直接开始对话。</span>}
        <span>{mic === "board" ? "待命时摄像头板的麦克风一直开着，只在本机检测唤醒词，声音不会发往云端" : "待命时只在本机检测唤醒词，声音不会离开这台电脑"}</span>
        {share === "audio" && <span className="wake-cloud">听到唤醒词后的这一轮对话会发送到 OpenAI</span>}
        {share === "text" && <span className="wake-cloud">听到唤醒词后说的话会转成文字发送到 OpenAI</span>}
        {state.error && <span className="wake-error">没有切换：{state.error.text}</span>}
      </div>
    </div>
  );
}

/** The voice-only end of a round without a chat turn (nothing recognized, error or interruption before it). */
export function VoiceOnlyEntry({ record, phase, ts }: { record: RoundRecord; phase: string; ts: number }) {
  const empty = phase === "ended";
  return (
    <div className="turn voice-only">
      <div className={`terminal ${phase === "error" ? "terminal-bad" : empty ? "terminal-quiet" : "terminal-warn"}`} role="status">
        <Badge tone={phase === "error" ? "bad" : empty ? "neutral" : "warn"}>
          {phase === "error" ? "出错" : empty ? "没识别出内容" : "已打断"}
        </Badge>
        <span>
          {phase === "error"
            ? <>语音这一轮没有完成：{codeText(record.reason, TURN_REASONS) ?? "服务没有给出原因"}{record.reason && <> <code className="mono">{record.reason}</code></>}</>
            : empty ? <>{codeText(record.reason, TURN_REASONS) ?? "转写为空"}，这一轮直接结束</>
              : <>还没识别出内容就被打断</>}
        </span>
        <span className="spacer" />
        <span className="msg-meta-inline"><VoiceTag /><Time ms={ts} /></span>
      </div>
      <div className="voice-only-note">没有转写的轮不进对话记录，刷新页面后不再显示</div>
      <VoiceTimings record={record} />
    </div>
  );
}

/** Timings of one round: a one-line summary, expandable to a time bar and a table that can be selected and copied. */
export function VoiceTimings({ record }: { record: RoundRecord }) {
  const [open, setOpen] = useState(false);
  const view = timingView(record.timings, record.originTs, record.trigger, record.estimatedUsd);
  if (view.total === null && view.toAnswer === null) return null;
  const span = Math.max(1, view.total ?? Math.max(0, ...view.rows.map((row) => row.end ?? row.start ?? 0)));
  const ms = (value: number | null) => (value === null ? "—" : String(Math.round(value)));
  return (
    <div className={`voice-timings${open ? " open" : ""}`}>
      <button type="button" className="link-button timing-toggle" aria-expanded={open} onClick={() => setOpen(!open)}>
        <span className="caret" aria-hidden>{open ? "▾" : "▸"}</span>
        <span>耗时</span>
        <span className="num">总 {seconds(view.total)}</span>
        <span className="muted">·</span>
        <span className="num">{view.toAnswerLabel} {seconds(view.toAnswer)}</span>
        {view.estimatedUsd !== null && <><span className="muted">·</span><span className="num">估算 {formatCloudAmount(view.estimatedUsd, 4)}</span></>}
      </button>
      {open && (
        <div className="timing-body">
          <table className="timing-table">
            <caption className="sr-only">各环节耗时，单位毫秒</caption>
            <thead>
              <tr>
                <th scope="col">环节</th><th scope="col" className="timing-bar-cell"><span className="sr-only">时间条</span></th>
                <th scope="col" className="right">起</th><th scope="col" className="right">止</th><th scope="col" className="right">时长</th>
              </tr>
            </thead>
            <tbody>
              {view.rows.map((row) => (
                <tr key={row.key} className={`track-${row.key.replace(/_\d+$/, "")}`}>
                  <th scope="row">{row.label}<span className="timing-span">{row.span}</span></th>
                  <td className="timing-bar-cell" aria-hidden>
                    <span className="timing-track">
                      {row.start !== null && row.end !== null && (
                        <span className="timing-bar" style={{
                          left: `${Math.min(100, (Math.max(0, row.start) / span) * 100)}%`,
                          width: `max(2px, ${(Math.max(0, row.end - row.start) / span) * 100}%)`,
                        }} />
                      )}
                    </span>
                  </td>
                  <td className="right num">{ms(row.start)}</td>
                  <td className="right num">{ms(row.end)}</td>
                  <td className="right num">{ms(row.duration)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {view.estimatedUsd !== null && (
            <div className="timing-cost">这一轮估算费用 <span className="num">{formatCloudAmount(view.estimatedUsd, 6)}</span>（按 OpenAI 返回的用量估算）</div>
          )}
          <div className="timing-foot">单位毫秒，{view.originNote}；缺失的环节显示「—」。</div>
        </div>
      )}
    </div>
  );
}
