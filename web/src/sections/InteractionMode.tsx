import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import { useStore, useNow } from "../store";
import { describe } from "../store";
import { Time } from "../components/ui";
import {
  HINT_MS, MODE_HINTS, MODE_LABELS, TAP_LABELS, ageOf, ageText, alreadyText, changeText, freshChange, hintText, tapEffectText,
  type InteractionMode, type ModeChange, type TapEvent,
} from "../lib/interactionMode";

const MODES: InteractionMode[] = ["focus", "buddy"];

/** Ring with a centre dot: attention on one point. Drawn at the text size, same stroke as the other status icons. */
export function FocusIcon({ size = 12 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 12 12" fill="none" stroke="currentColor" strokeWidth="1.3" aria-hidden>
      <circle cx="6" cy="6" r="4.4" />
      <circle cx="6" cy="6" r="1.3" fill="currentColor" stroke="none" />
    </svg>
  );
}

/** A speech bubble: the doll may raise its hand, chime and talk. */
export function BuddyIcon({ size = 12 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 12 12" fill="none" stroke="currentColor" strokeWidth="1.3" strokeLinejoin="round" aria-hidden>
      <path d="M2 2.5h8a.8.8 0 0 1 .8.8v4.4a.8.8 0 0 1-.8.8H5.2L3 10.2V8.5H2a.8.8 0 0 1-.8-.8V3.3a.8.8 0 0 1 .8-.8Z" />
    </svg>
  );
}

const ICONS = { focus: FocusIcon, buddy: BuddyIcon };

/**
 * 「交互模式」 beside 「当前会话」: 专注 / 陪伴, and how the last switch happened (拍了两下 / 语音 / 面板) with its time.
 * A switch from the doll or by voice arrives as an event and shows at once; the panel's own switch shows its request
 * in progress on the chosen segment and, if it fails, says so and keeps the mode the service still has.
 */
export function ModeSwitch() {
  const { interaction, setInteractionMode, health } = useStore();
  useNow(1000);
  const [pending, setPending] = useState<InteractionMode | null>(null);
  const [failure, setFailure] = useState<{ target: InteractionMode; text: string } | null>(null);
  // 「已经是专注」: the service answered that it already had the chosen mode (changed false); no switch, no hint.
  const [already, setAlready] = useState<InteractionMode | null>(null);
  const group = useRef<HTMLDivElement>(null);
  const mode = interaction.mode;
  const loading = health.loading && mode === null && !interaction.unsupported;
  const unavailable = interaction.unsupported || (!loading && mode === null);
  const locked = unavailable || loading || pending !== null;

  // A switch that arrives from elsewhere (the doll, voice) answers an earlier failure's question.
  const lastSeq = interaction.last?.seq ?? null;
  useEffect(() => { if (lastSeq !== null) { setFailure(null); setAlready(null); } }, [lastSeq]);

  const choose = async (target: InteractionMode) => {
    if (locked || target === mode) return;
    setPending(target);
    setFailure(null);
    setAlready(null);
    try {
      const answer = await setInteractionMode(target);
      if (answer.changed === false) setAlready(answer.mode);
    } catch (error) {
      setFailure({ target, text: describe(error) });
    } finally {
      setPending(null);
    }
  };
  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (!["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    const target = event.key === "Home" ? "focus" : event.key === "End" ? "buddy" : mode === "focus" ? "buddy" : "focus";
    void choose(target);
    requestAnimationFrame(() => group.current?.querySelector<HTMLButtonElement>(`[data-value="${target}"]`)?.focus());
  };

  return (
    <div className={`imode${mode ? ` imode-${mode}` : ""}`}>
      <span className="imode-label" id="imode-label">交互模式</span>
      <div className="segmented imode-seg" role="radiogroup" aria-labelledby="imode-label" aria-busy={pending !== null}
        ref={group} onKeyDown={onKeyDown}>
        {MODES.map((value) => {
          const Icon = ICONS[value];
          const checked = mode === value;
          return (
            <button key={value} type="button" role="radio" aria-checked={checked} data-value={value}
              tabIndex={checked || (mode === null && value === "focus") ? 0 : -1}
              className={checked ? "active" : pending === value ? "pending" : ""}
              aria-disabled={locked || undefined} title={MODE_HINTS[value]} onClick={() => void choose(value)}>
              {pending === value ? <span className="spinner small" aria-hidden /> : <Icon />}
              {MODE_LABELS[value]}
            </button>
          );
        })}
      </div>
      <span className="imode-status small" role="status">
        <ModeStatus pending={pending} failure={failure} change={interaction.last} loading={loading} unavailable={unavailable}
          current={mode} already={already} />
      </span>
    </div>
  );
}

export function ModeStatus({ pending, failure, change, loading, unavailable, current, already = null }: {
  pending: InteractionMode | null; failure: { target: InteractionMode; text: string } | null; change: ModeChange | null;
  loading: boolean; unavailable: boolean; current: InteractionMode | null; already?: InteractionMode | null;
}) {
  if (loading) return <span className="muted">读取中…</span>;
  if (unavailable) return <span className="muted" title="GET /health 没有 interaction_mode 字段">服务没有提供交互模式</span>;
  if (pending) return <span className="muted">正在切到{MODE_LABELS[pending]}…</span>;
  if (failure) {
    return (
      <span className="text-bad" title={failure.text}>
        没切到{MODE_LABELS[failure.target]}{current ? `，仍是${MODE_LABELS[current]}` : ""}：{failure.text}
      </span>
    );
  }
  if (already) {
    return (
      <span className="imode-already" title="服务本来就是这个模式，没有切换，也没有发出提示">
        {alreadyText(already)}<span className="muted">，没有切换</span>
      </span>
    );
  }
  if (!change) return <span className="muted">服务还没有记录过切换</span>;
  return (
    <span className={`imode-last${change.announce ? "" : " imode-last-quiet"}`} key={change.shownAt}>
      <span className="imode-last-text">{changeText(change)}</span>
      <AgedTime item={change} />
    </span>
  );
}

/** 「12:03:04 · 5 秒前」: the service time of the event and its age on the page's own clock. */
export function AgedTime({ item }: { item: { tsMs: number | null; ageAtReceipt: number | null; receivedAt: number } }) {
  const age = ageOf(item, performance.now());
  return (
    <span className="aged muted">
      {item.tsMs !== null && <> · <Time ms={item.tsMs} /></>}
      {age !== null && <span className="num"> · {ageText(age)}</span>}
    </span>
  );
}

/**
 * The line reserved under 「三轴加速度」 for taps on the doll, from the service's `tap` events: 单击 starts or ends a
 * voice conversation, 双击 switches the interaction mode; a tap that did nothing says why. The line keeps its height
 * when empty so a first tap does not push the readings around.
 */
export function TapLine({ taps }: { taps: TapEvent[] }) {
  const [latest, ...older] = taps;
  return (
    <div className="taps small" aria-labelledby="taps-title">
      <span className="taps-title" id="taps-title">拍打</span>
      {latest ? (
        <ol className="taps-list" aria-live="polite">
          <TapItem tap={latest} newest key={latest.key} />
          {older.map((tap) => <TapItem key={tap.key} tap={tap} />)}
        </ol>
      ) : (
        <span className="muted">打开页面后没有收到。单击玩偶开始或结束对话，双击切换专注和陪伴</span>
      )}
    </div>
  );
}

function TapItem({ tap, newest = false }: { tap: TapEvent; newest?: boolean }) {
  const effect = tapEffectText(tap);
  const title = [tap.conversationId ? `对话 ${tap.conversationId}` : null, tap.reason ? `原因：${tap.reason}` : null, `tap_id ${tap.key}`]
    .filter(Boolean).join(" · ");
  return (
    <li className={`tap${newest ? " tap-newest" : ""}${tap.effect === "ignored" ? " tap-ignored" : ""}`} title={title}>
      <span className="tap-kind">{TAP_LABELS[tap.kind]}</span>
      {effect && <span className="tap-effect">{effect}</span>}
      {tap.conversationId && <span className="tap-conv mono-soft" aria-label={`对话 ${tap.conversationId}`}>{shortId(tap.conversationId)}</span>}
      <AgedTime item={tap} />
    </li>
  );
}

/** First six characters of a conversation id: enough to pair a start with its stop; the full id is in the hover. */
const shortId = (id: string) => (id.length > 8 ? id.slice(0, 6) : id);

const reducedMotion = () => typeof window.matchMedia === "function"
  && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

/** Moves to the switch beside 「当前会话」 and focuses its checked segment. */
export function revealModeSwitch() {
  const group = document.querySelector<HTMLElement>("#sessions .imode-seg");
  if (!group) return;
  group.scrollIntoView({ block: "center", behavior: reducedMotion() ? "auto" : "smooth" });
  const target = group.querySelector<HTMLButtonElement>('[aria-checked="true"]') ?? group.querySelector<HTMLButtonElement>("button");
  target?.focus({ preventScroll: true });
}

/**
 * The current interaction mode in the status bar, so a switch is visible on the first screen. A fresh switch drops a
 * small hint under it (source and service time) that withdraws after HINT_MS; with reduced motion only the word
 * changes. A click goes to the switch control. Nothing shows before /health answers or for an older service.
 */
export function ModeMarker() {
  const { interaction } = useStore();
  const mode = interaction.mode;
  const last = interaction.last;
  const shownAt = last?.shownAt ?? null;
  const [activeHint, setActiveHint] = useState<number | null>(null);
  useEffect(() => {
    if (shownAt === null || reducedMotion()) return;
    setActiveHint(shownAt);
    const timer = window.setTimeout(() => setActiveHint(null), HINT_MS);
    return () => window.clearTimeout(timer);
  }, [shownAt]);
  if (!mode) return null;
  const hint = activeHint === shownAt && freshChange(last, performance.now()) ? last : null;
  return <ModeMarkerView mode={mode} hint={hint} last={last} onClick={revealModeSwitch} />;
}

export function ModeMarkerView({ mode, hint, last, onClick }: {
  mode: InteractionMode; hint: ModeChange | null; last: ModeChange | null; onClick?: () => void;
}) {
  const Icon = ICONS[mode];
  const lastText = last ? `；最近一次：${changeText(last)}` : "";
  return (
    <div className="imode-anchor">
      <button type="button" className={`imode-flag imode-flag-${mode}`} onClick={onClick}
        title={`交互模式：${MODE_LABELS[mode]}。${MODE_HINTS[mode]}${lastText}。点击到切换控件`}
        aria-label={`交互模式：${MODE_LABELS[mode]}${lastText}，点击到切换控件`}>
        <Icon />{MODE_LABELS[mode]}
      </button>
      {hint && (
        <span className="imode-hint small" key={hint.shownAt} aria-hidden>
          {hintText(hint)}{hint.tsMs !== null && <> · <Time ms={hint.tsMs} /></>}
        </span>
      )}
    </div>
  );
}
