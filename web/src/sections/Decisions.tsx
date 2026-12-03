import { own } from "../lib/lookup";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent as ReactKeyboardEvent } from "react";
import { api } from "../api/client";
import type { DecisionRecord } from "../api/types";
import { useNow, useStore } from "../store";
import { modeLabel } from "../lib/interactionMode";
import { omittedSummary, outputAuditOf, type OutputAudit } from "../lib/outputs";
import { Badge, DemoBadge, Empty, ErrorLine, Loading, Panel, ReplayDataBadge, SimBadge, Time } from "../components/ui";
import { isDemoProfile } from "../lib/demo";
import { CANDIDATE_LABELS, actionLabel, decisionReason, label } from "../lib/labels";
import { BACKEND_LABELS, DecisionDetail, backendOf } from "./DecisionDetail";
import { ProbeCard } from "./Probe";
import { feedbackSourceLabel, speechText, voiceView, type VoiceWindow } from "../lib/voice";
import { anchorScroll, filterDecisions, freezeAt, holdNewer, isQuiet } from "../lib/decisions";
import { actionsForDecision, countsText, summarizeActions, summaryTone } from "../lib/actions";
import { clearDecisionRequest, useDecisionRequest } from "../lib/route";

export const RESPONSE_LABELS: Record<string, string> = { accept: "现在可以", wait: "再等等" };
/** How long a window without a card on screen keeps its short line. */
const ORPHAN_SHOW_MS = 10_000;
/** Narrowest detail that still floats beside the feed; with less room on the left it becomes a full-screen sheet. */
const SHEET_BELOW = 320;

function actionTone(action: string) {
  if (action === "silent") return "neutral";
  if (action === "deferred") return "warn";
  return "accent";
}



export function Decisions() {
  const { decisions, snapshot } = useStore();
  const [onlyActive, setOnlyActive] = useState(false);
  const [openId, setOpenId] = useState<string | null>(null);
  const [currentOnly, setCurrentOnly] = useState(false);
  const [atTop, setAtTop] = useState(true);
  const [hover, setHover] = useState(false);
  const [focusWithin, setFocusWithin] = useState(false);
  const [cutoff, setCutoff] = useState<ReturnType<typeof freezeAt> | null>(null);
  const feedRef = useRef<HTMLDivElement>(null);
  const detailRef = useRef<HTMLDivElement>(null);
  const now = useNow(5000);
  const sessionId = snapshot.value?.session_id ?? null;
  const list = useMemo(() => filterDecisions(decisions.value ?? [], { onlyActive, currentOnly, sessionId }),
    [decisions.value, onlyActive, currentOnly, sessionId]);
  const { shown: visible, held } = holdNewer(list, cutoff);
  const shown = visible.slice(0, 300);
  const open = openId ? (decisions.value ?? []).find((d) => d.decision_id === openId) ?? null : null;

  // The feed holds new decisions back while the reader is away from the top, pointing at it or using the keyboard
  // in it, so the rows being read never move. They are counted in 「有 N 条新决策」 instead.
  const reading = !atTop || hover || focusWithin;
  const shownRef = useRef(shown);
  shownRef.current = shown;
  useEffect(() => {
    if (reading) setCutoff((current) => current ?? freezeAt(shownRef.current));
    else setCutoff(null);
  }, [reading]);

  // Scroll anchoring: when the probe card or a suggestion above the feed appears, collapses or grows, the feed's
  // box moves. While the reader is in the feed, shift its scroll by the same amount so the rows they are looking at
  // keep their place on screen. offsetTop is relative to the panel, so page scrolling does not count.
  const topRef = useRef<HTMLDivElement>(null);
  const feedTop = useRef<number | null>(null);
  const readingRef = useRef(reading);
  readingRef.current = reading;
  // The browser may already have clamped scrollTop when the feed grew, so compensation starts from the last
  // position the reader scrolled to. Scroll events caused by clamping or anchoring are not the reader's and must not
  // count as "back at the top", which would release the held decisions and move the rows after all.
  const lastScroll = useRef(0);
  const ignoreScrollUntil = useRef(0);
  const anchor = useCallback(() => {
    const feed = feedRef.current;
    if (!feed) return;
    const top = feed.offsetTop;
    const previous = feedTop.current;
    feedTop.current = top;
    if (previous === null || top === previous || !readingRef.current) return;
    ignoreScrollUntil.current = performance.now() + 150;
    const rows = [...feed.querySelectorAll<HTMLElement>(".decision")].map((row) => row.offsetTop);
    feed.scrollTop = anchorScroll(lastScroll.current, top - previous, rows);
    lastScroll.current = feed.scrollTop;
  }, []);
  useLayoutEffect(anchor);
  useEffect(() => {
    const top = topRef.current;
    if (!top) return;
    const observer = new ResizeObserver(anchor);
    observer.observe(top);
    return () => observer.disconnect();
  }, [anchor]);

  const showNew = () => {
    setCutoff(reading ? freezeAt(list) : null);
    lastScroll.current = 0;
    feedRef.current?.scrollTo({ top: 0 });
  };

  const rowButton = (id: string) =>
    feedRef.current?.querySelector<HTMLButtonElement>(`[data-decision="${CSS.escape(id)}"]`) ?? null;

  const close = useCallback((restoreFocus: boolean) => {
    const id = openId;
    setOpenId(null);
    if (restoreFocus && id) rowButton(id)?.focus();
  }, [openId]);

  useEffect(() => {
    if (!openId) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.isComposing) return;
      const target = event.target as Node;
      const inside = feedRef.current?.contains(target) || detailRef.current?.contains(target) || target === document.body;
      if (!inside) return;
      event.preventDefault();
      close(true);
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [openId, close]);

  // The detail floats over the columns left of this one; its width is whatever room they leave, up to 600px.
  const [room, setRoom] = useState(600);
  useLayoutEffect(() => {
    const section = detailRef.current?.parentElement;
    const grid = section?.parentElement;
    if (!open || !section || !grid) return;
    const measure = () => setRoom(section.getBoundingClientRect().left - grid.getBoundingClientRect().left - 8);
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(grid);
    return () => observer.disconnect();
  }, [open !== null]);

  // Without room for a 320px detail on the left (stacked columns, phones) it covers the screen instead.
  const sheet = room < SHEET_BELOW;
  // The sheet covers the page: the page underneath does not scroll, and focus moves into the sheet.
  const sheetOpen = sheet && open !== null;
  useEffect(() => {
    if (!sheetOpen) return;
    const previous = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    detailRef.current?.querySelector<HTMLButtonElement>(".detail-overlay-head .icon-button")?.focus({ preventScroll: true });
    return () => { document.body.style.overflow = previous; };
  }, [sheetOpen]);

  // 「打开决策」 from the devices page's action log. Filters and the held-back cutoff are dropped so the row can be
  // shown; a decision the page does not have says so instead of doing nothing.
  const requested = useDecisionRequest();
  const [missing, setMissing] = useState<string | null>(null);
  useEffect(() => {
    if (!requested || (!decisions.value && decisions.loading)) return;
    clearDecisionRequest();
    const found = (decisions.value ?? []).some((d) => d.decision_id === requested);
    if (!found) {
      setMissing(requested);
      return;
    }
    setMissing(null);
    setOnlyActive(false);
    setCurrentOnly(false);
    setCutoff(null);
    setOpenId(requested);
    requestAnimationFrame(() => {
      const row = rowButton(requested);
      row?.scrollIntoView({ block: "nearest" });
      row?.focus({ preventScroll: true });
    });
  }, [requested, decisions.value, decisions.loading]);

  const onFeedKey = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
    const current = (event.target as HTMLElement).closest<HTMLElement>("[data-decision]")?.dataset.decision;
    const index = shown.findIndex((d) => d.decision_id === current);
    const next = shown[index < 0 ? 0 : index + (event.key === "ArrowDown" ? 1 : -1)];
    if (!next) return;
    event.preventDefault();
    rowButton(next.decision_id)?.focus();
    if (openId) setOpenId(next.decision_id);
  };

  return (
    <Panel title="决策和反馈" id="decisions" className="decisions-panel"
      actions={<>
        <label className="check"><input type="checkbox" checked={onlyActive} onChange={(e) => setOnlyActive(e.target.checked)} />只看非安静</label>
        <label className="check"><input type="checkbox" checked={currentOnly} disabled={!sessionId} onChange={(e) => setCurrentOnly(e.target.checked)} />仅当前会话</label>
      </>}
      overlay={open && (
        <div className={`detail-overlay${sheet ? " sheet" : ""}`} ref={detailRef} role="region" aria-label="决策详情" id="decision-detail"
          style={sheet ? undefined : { width: Math.min(600, room) }}>
          <header className="detail-overlay-head">
            <h3>决策详情</h3>
            <span className="muted small">上下键换条，Esc 关闭</span>
            <span className="spacer" />
            <button type="button" className="icon-button" aria-label="关闭决策详情" onClick={() => close(true)}>×</button>
          </header>
          <div className="detail-overlay-body">
            <DecisionDetail key={open.decision_id} decision={open as DecisionRecord & Record<string, unknown>}
              now={now} compare />
          </div>
        </div>
      )}>
      <div className="decisions-top" ref={topRef}>
        <ProbeCard arriveCollapsed={reading || openId !== null} />
        <PendingSuggestions />
      </div>
      {missing && (
        <div className="decision-missing" role="alert">
          <span>这条决策不在当前列表中：<code className="mono">{missing}</code>。列表只有服务返回的最近决策，更早的可在「历史会话」里按会话查看。</span>
          <button type="button" className="icon-button" aria-label="关闭提示" onClick={() => setMissing(null)}>×</button>
        </div>
      )}
      <div className="feed-head">
        <h3 className="subhead">决策流 <span className="muted num">{list.length} 条</span></h3>
        {held > 0 && (
          <button type="button" className="new-entries" onClick={showNew}>有 {held} 条新决策</button>
        )}
      </div>
      <div className="feed" ref={feedRef} onKeyDown={onFeedKey}
        onScroll={(e) => {
          if (performance.now() < ignoreScrollUntil.current) return;
          lastScroll.current = e.currentTarget.scrollTop;
          setAtTop(e.currentTarget.scrollTop < 4);
        }}
        onPointerEnter={() => setHover(true)} onPointerLeave={() => setHover(false)}
        onFocus={() => setFocusWithin(true)}
        onBlur={(e) => { if (!e.currentTarget.contains(e.relatedTarget as Node)) setFocusWithin(false); }}>
        {decisions.loading && !decisions.value && <Loading />}
        {decisions.error && <ErrorLine>读取决策失败：{decisions.error}</ErrorLine>}
        {decisions.value && list.length === 0 && (
          <Empty>{decisions.value.length ? "筛选后没有决策。" : "还没有决策。会话进行中、状态变化或达到目标时才会产生决策。"}</Empty>
        )}
        <ol className="decision-list">
          {shown.map((d) => (
            <DecisionRow key={d.decision_id} decision={d} now={now} open={openId === d.decision_id}
              onToggle={() => setOpenId(openId === d.decision_id ? null : d.decision_id)} />
          ))}
        </ol>
        {visible.length > shown.length && <div className="muted small">只显示最近 {shown.length} 条。</div>}
      </div>
    </Panel>
  );
}

function DecisionRow({ decision: d, open, onToggle, now }: {
  decision: DecisionRecord; open: boolean; onToggle: () => void; now: number;
}) {
  const backend = backendOf(d as DecisionRecord & Record<string, unknown>);
  const quiet = isQuiet(d);
  const reason = decisionReason(d.reason);
  return (
    <li className={`decision${open ? " open" : ""}${quiet ? " quiet" : d.emitted ? " loud" : ""}`}>
      <button type="button" className="decision-summary" onClick={onToggle} data-decision={d.decision_id}
        aria-expanded={open} aria-controls={open ? "decision-detail" : undefined}>
        <span className="decision-time"><Time ms={d.ts_ms} now={now} /></span>
        <span className="decision-action">
          <Badge tone={quiet ? "neutral" : actionTone(d.action)}>{actionLabel(d.action, d.variant)}</Badge>
        </span>
        <span className="decision-candidate" title={`${label(CANDIDATE_LABELS, d.candidate)}（${d.candidate}）`}>{label(CANDIDATE_LABELS, d.candidate)}</span>
        <span className="decision-backend" title={backend ? `决策后端 ${backend}` : "决策后端：接口未提供该字段"}>
          {backend ? own(BACKEND_LABELS, backend) ?? backend : "—"}
        </span>
        <span className="decision-emitted">
          {d.emitted ? <Badge tone="ok" title="已实际输出">已输出</Badge> : <span title="未实际输出（影子或安静）">未输出</span>}
        </span>
        <span className="decision-sim">
          <ModeMark mode={d.interaction_mode} audit={outputAuditOf(d as unknown as Record<string, unknown>)} />
          {d.emitted && <ActionMark decision={d} now={now} />}
          {d.feedback_answered && <FeedbackMark decision={d} />}
          {d.contains_replay_data && <ReplayDataBadge />}
          {d.contains_simulated_data && <SimBadge title="决策输入含模拟数据" />}
          {isDemoProfile(d.config_profile) && <DemoBadge />}
        </span>
        <span className="decision-reason" title={reason.title ?? reason.text}>{reason.text}</span>
      </button>
    </li>
  );
}

/**
 * 「专注」 / 「陪伴」 on each decision: the interaction mode it was made in. Older records without the field show
 * nothing rather than a guess. The hover and screen-reader text add the channels left out only when the record says
 * some were (`suppressed_outputs` not empty), with 「专注模式：只发屏幕」 when focus mode was the reason.
 */
export function ModeMark({ mode, audit = null }: { mode: string | null | undefined; audit?: OutputAudit | null }) {
  const name = modeLabel(mode);
  if (!name) return null;
  const suppressed = audit?.suppressed ?? [];
  const omitted = suppressed.length ? `。${omittedSummary(suppressed, { codes: true })}` : "";
  const title = `作出决策时是${name}模式${omitted}`;
  return (
    <span className={`mode-mark mode-mark-${mode}${suppressed.length ? " mode-mark-omits" : ""}`} title={title}>
      <span aria-hidden>{name}</span><span className="sr-only">{title}</span>
    </span>
  );
}

/** Tiny 「回应·语音」 / 「回应·面板」 on an answered suggestion; nothing for older records without a source. */
function FeedbackMark({ decision }: { decision: DecisionRecord }) {
  const source = feedbackSourceLabel(decision.feedback_source);
  if (!source) return null;
  const answer = decision.feedback ? own(RESPONSE_LABELS, decision.feedback) ?? decision.feedback : "—";
  const title = `已回应「${answer}」· ${source}`;
  return <span className="feedback-mark" title={title}><span aria-hidden>回应·{source}</span><span className="sr-only">{title}</span></span>;
}

/**
 * Tiny marker on an emitted decision that sent actions: successes over total (only ok counts), a red square when
 * anything failed or timed out, a neutral mark when some were only skipped, green when all succeeded.
 */
export function ActionMark({ decision, now }: { decision: DecisionRecord; now: number }) {
  const list = actionsForDecision(decision as DecisionRecord & Record<string, unknown>);
  if (!list || !list.length) return null;
  const s = summarizeActions(list, now);
  const tone = summaryTone(s);
  const state = tone === "bad" ? "bad" : s.running > 0 ? "running" : tone;
  const title = `发出 ${s.total} 个动作：${countsText(s)}`;
  return (
    <span className={`action-mark am-${state}`} title={title}>
      <span className={`outcome-mark om-${state === "bad" ? "failed" : state === "ok" ? "ok" : "skipped"}`} aria-hidden />
      <span aria-hidden>动作 <span className="num">{s.ok === s.total ? s.total : `${s.ok}/${s.total}`}</span></span>
      <span className="sr-only">{title}</span>
    </span>
  );
}

/** The listening window on a suggestion card: 「正在听…」 with the time left, then the result. */
export function VoiceLine({ window, now, panelAnswered }: { window: VoiceWindow; now: number; panelAnswered: boolean }) {
  const view = voiceView(window, now, panelAnswered);
  // Only state changes are announced (listening, recognizing, the result): the seconds left stay out of the live
  // region, otherwise a screen reader would read them every second.
  return (
    <div className={`voice-line tone-${view.tone}`}>
      {view.state === "listening" || view.state === "recognizing"
        ? <span className="spinner small quiet voice-busy" aria-hidden /> : <span className={`outcome-mark om-${view.tone === "ok" ? "ok" : view.tone === "warn" ? "no_result" : "skipped"}`} aria-hidden />}
      <span role="status" aria-live="polite" className="voice-status">
        {view.text}
        {view.speech && <span className="small muted voice-speech">（{view.speech}）</span>}
        {view.transcript && (
          <span className="voice-transcript small">
            转写：「{view.transcript}」<span className="muted">（转写不保存，刷新后不再显示）</span>
          </span>
        )}
      </span>
      {view.remainingMs !== null && <span className="small muted" aria-hidden>还剩 <span className="num">{Math.ceil(view.remainingMs / 1000)}</span> 秒</span>}
    </div>
  );
}

function PendingSuggestions() {
  const { decisions, snapshot, notify, voiceWindows, resolve } = useStore();
  const now = useNow(250);
  // Record ids of answers sent from this page; whether a suggestion was answered comes from the service.
  const [sent, setSent] = useState<Record<string, { response: string; record_id: string; at: number }>>({});
  const [busy, setBusy] = useState<string | null>(null);
  const [errors, setErrors] = useState<Record<string, string>>({});
  const sessionId = snapshot.value?.session_id ?? null;
  const mode = snapshot.value?.mode;
  const suggestions = (decisions.value ?? [])
    .filter((d) => d.emitted && d.action.startsWith("suggest") && d.session_id === sessionId)
    .sort((a, b) => b.ts_ms - a.ts_ms);

  const submit = async (decision: DecisionRecord, response: "accept" | "wait") => {
    setBusy(decision.decision_id);
    setErrors((current) => ({ ...current, [decision.decision_id]: "" }));
    try {
      const result = await api.feedback(decision.decision_id, response);
      setSent((current) => ({ ...current, [decision.decision_id]: { response, record_id: result.record_id, at: Date.now() } }));
      resolve("feedback");
    } catch (error) {
      notify("feedback", error);
      setErrors((current) => ({ ...current, [decision.decision_id]: String((error as Error).message) }));
    } finally {
      setBusy(null);
    }
  };

  // A window whose suggestion is not on screen (no longer in the list) gets a short line instead of being dropped.
  const shownIds = new Set(suggestions.map((d) => d.decision_id));
  const orphans = Object.values(voiceWindows).filter((w) => !shownIds.has(w.decisionId) && now - w.receivedAt < ORPHAN_SHOW_MS);
  return (
    <div className="suggestions">
      {orphans.map((w) => (
        <div key={w.decisionId} className="voice-orphan small" role="status">
          收到一次语音收音（{voiceView(w, now, false).text}），对应的建议不在当前列表中 <code className="mono code-soft">{w.decisionId.slice(0, 10)}</code>
        </div>
      ))}
      <h3 className="subhead">待回应的建议</h3>
      {suggestions.length === 0 && (
        <Empty>
          {!sessionId ? "没有进行中的会话。"
            : mode === "baseline" ? "基线模式下建议只记为影子决策，不实际输出。用 --mode live 启动服务才会出现待回应的建议。"
            : "当前会话没有已输出的建议。"}
        </Empty>
      )}
      {suggestions.map((d) => {
        const local = sent[d.decision_id];
        const answered = d.feedback_answered === true || local !== undefined;
        const response = d.feedback ?? local?.response ?? null;
        const at = d.feedback_ts_ms ?? local?.at ?? null;
        const source = feedbackSourceLabel(d.feedback_source ?? (local ? "panel" : null));
        const reason = decisionReason(d.reason);
        const window = voiceWindows[d.decision_id];
        const panelAnswered = answered && (d.feedback_source === "panel" || (local !== undefined && d.feedback_source !== "voice"));
        return (
          <div className={`card suggestion${answered ? " answered" : ""}`} key={d.decision_id}>
            <div className="card-head">
              <Badge tone="accent">{actionLabel(d.action, d.variant)}</Badge>
              <Time ms={d.ts_ms} />
              {d.contains_simulated_data && <SimBadge />}
              {d.contains_replay_data && <ReplayDataBadge />}
              {isDemoProfile(d.config_profile) && <DemoBadge />}
            </div>
            <p className="reason" title={reason.title}>{reason.text}</p>
            {answered ? (
              <div className="small">
                已回应「{response ? own(RESPONSE_LABELS, response) ?? response : "—"}」{source && <> · {source}</>}
                {/* Words and speech time come from the feedback record, so they survive a reload (the transcript does not). */}
                {speechText(d.feedback_word_count, d.feedback_speech_ms) && <span className="muted">（{speechText(d.feedback_word_count, d.feedback_speech_ms)}）</span>}
                ，<Time ms={at} />
                {local && <>，记录 <code className="mono">{local.record_id}</code></>}
                {d.feedback_answered !== true && <span className="muted">（等待服务确认）</span>}
              </div>
            ) : (
              <div className="card-actions">
                <button type="button" className="button primary" disabled={busy === d.decision_id} onClick={() => submit(d, "accept")}>现在可以</button>
                <button type="button" className="button" disabled={busy === d.decision_id} onClick={() => submit(d, "wait")}>再等等</button>
                {busy === d.decision_id && <span className="spinner small" aria-label="提交中" />}
              </div>
            )}
            {window && <VoiceLine window={window} now={now} panelAnswered={panelAnswered} />}
            {errors[d.decision_id] && <ErrorLine>{errors[d.decision_id]}</ErrorLine>}
          </div>
        );
      })}
    </div>
  );
}
