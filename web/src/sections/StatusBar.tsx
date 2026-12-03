import { useEffect, useRef, useState } from "react";
import { useStore, useNow } from "../store";
import { Badge, ReplayBadge, SimBadge, Time } from "../components/ui";
import { isReplay } from "../lib/videoSources";
import { usePopover } from "../components/usePopover";
import { sourceCounts, type SourceRow } from "../lib/sources";
import { useSourceRows } from "./useSourceRows";
import { deviceStatusInfo } from "../lib/devices";
import { voiceHealthView } from "../lib/voice";
import { PHASE_LABELS, SLOT_LABELS, label } from "../lib/labels";
import { ago, duration } from "../lib/time";
import { SESSION_ACTIONS, useSessionActions } from "./sessionActions";
import { revealProbe } from "./Probe";
import { devicesOf, environmentSource, focusForSource, offlineCount, signalsOf } from "../lib/devices";
import { hrefFor, type Page } from "../lib/route";
import { dialogueHealth, latestWake, pttBlock, stageView, wakeHealth } from "../lib/voiceDialogue";
import { CloudIcon, MicIcon, SpeakerIcon, WakeIcon } from "./VoiceTalk";

/** 「监控」 and 「设备」; the devices tab carries a small red count while any device is offline. */
function PageTabs({ page }: { page: Page }) {
  const { devices } = useStore();
  const list = devicesOf(devices.state);
  const offline = offlineCount(list);
  const names = list.filter((device) => device.status === "offline").map((device) => device.name).join("、");
  return (
    <nav className="page-tabs" aria-label="页面">
      <a href={hrefFor("home")} className="page-tab" aria-current={page === "home" ? "page" : undefined}>监控</a>
      <a href={hrefFor("devices")} className="page-tab" aria-current={page === "devices" ? "page" : undefined}
        title={offline ? `离线：${names}` : undefined}>
        设备
        {offline > 0 && <span className="tab-count" aria-label={`${offline} 块设备离线`}>{offline}</span>}
      </a>
    </nav>
  );
}

export function StatusBar({ page, chatOpen, onToggleChat, chatBusy, chatButtonRef }: {
  page: Page; chatOpen: boolean; onToggleChat: () => void; chatBusy: boolean; chatButtonRef?: React.Ref<HTMLButtonElement>;
}) {
  const { health, connection, log, snapshot, voiceStage } = useStore();
  const now = useNow(500);
  const h = health.value;
  const pendingProbes = snapshot.value?.pending_probes.length ?? 0;
  // A voice round in progress shows on the button, so it is visible with the drawer closed. It follows the service's
  // phase: 「准备收音」 before the service listens, 「在听」 while it does, 「在回答」 while the board plays the reply.
  const dialogue = h ? dialogueHealth(h.voice) : null;
  const voice = stageView(voiceStage, now, { cloud: dialogue?.cloudAudio });
  const voiceFlag = !voice.active ? null
    : voice.stage === "listening" || voice.stage === "followup" ? { key: "listening", text: "在听" }
      : voice.stage === "preparing" ? { key: "preparing", text: "准备收音" }
        : voice.stage === "answering" ? { key: "answering", text: "在回答" } : { key: "working", text: voice.label };
  // A real fault of the voice conversation (not 「off」 or 「starting」) marks the button too.
  const fault = dialogue && dialogue.backend !== "none" ? pttBlock(dialogue, false) : null;
  const wake = wakeHealth(h?.voice);
  const lastWake = latestWake(log.events);
  const wakeHit = lastWake?.kind === "detected" && Date.now() - lastWake.ts < 2_000;
  // Sticky panels (chat drawer, device trends) sit below the bar's real height, banner included.
  const barRef = useRef<HTMLElement>(null);
  useEffect(() => {
    const bar = barRef.current;
    if (!bar) return;
    const root = document.documentElement;
    const apply = () => root.style.setProperty("--bar-h", `${Math.ceil(bar.getBoundingClientRect().height)}px`);
    apply();
    const observer = new ResizeObserver(apply);
    observer.observe(bar);
    return () => observer.disconnect();
  }, []);
  return (
    <header className="statusbar" ref={barRef}>
      <div className="statusbar-row">
        <div className="brand">StudyMate <span className="muted">开发面板</span></div>
        <PageTabs page={page} />
        <div className="status-items">
          <div className="status-item" title="运行模式（启动参数 --mode）">
            <span className="status-key">模式</span>
            {h ? <Badge tone={h.mode === "live" ? "accent" : "neutral"}>{h.mode}</Badge>
              : <span className="muted">{health.loading ? "…" : "未知"}</span>}
          </div>
          <div className="status-item shrink" title={h ? `模型后端 ${h.model_backend}${h.model ? ` · ${h.model}` : ""}${h.model_fallback_reason ? `；回退原因：${h.model_fallback_reason}` : ""}` : "模型后端"}>
            <span className="status-key">模型</span>
            {h ? (
              <>
                <span className="mono-soft clip">{h.model_backend}{h.model && h.model !== h.model_backend ? ` · ${h.model}` : ""}</span>
                {h.model_fallback_reason && <Badge tone="warn">回退</Badge>}
              </>
            ) : <span className="muted">—</span>}
          </div>
          <SourceSummary now={now} />
          {isReplay(snapshot.value?.state.perception as Record<string, unknown> | null | undefined) && (
            <ReplayBadge title="当前视频源是文件回放，感知数据来自回放" />
          )}
          {h?.tick_error && <Badge tone="bad" title={`后台循环最近一次出错：${h.tick_error}`}>tick 错误</Badge>}
          {health.error && <Badge tone="bad" title={health.error}>健康检查失败</Badge>}
          <div className="status-item"
            title={`续接游标 #${log.cursor}${typeof h?.latest_event_seq === "number" ? `，服务最新序号 #${h.latest_event_seq}` : ""}${log.anchored ? "" : "（首次连接从最新处开始）"}`}>
            <span className="status-key">SSE</span>
            {connection.status === "open" && <><span className="dot dot-ok" aria-hidden />已连接</>}
            {connection.status === "connecting" && <><span className="dot dot-warn" aria-hidden />连接中</>}
            {connection.status === "retrying" && <><span className="dot dot-bad" aria-hidden />已断开</>}
            <span className="muted num">#{log.cursor}</span>
          </div>
          {pendingProbes > 0 && (
            <button type="button" className="button probe-count" onClick={revealProbe} title="滚动到探针卡片">
              探针 <span className="num">{pendingProbes}</span> 待回答
            </button>
          )}
          <SessionControls now={now} />
        </div>
        <button type="button" ref={chatButtonRef} className={`button ${chatOpen ? "active" : ""}`} onClick={onToggleChat} aria-expanded={chatOpen}
          aria-controls="chat-drawer">
          对话
          {voiceFlag ? (
            <span className={`voice-flag flag-${voiceFlag.key}`} aria-label={`语音对话：${voice.label}${dialogue?.cloudAudio ? "（云端：声音发送到 OpenAI）" : dialogue?.provider === "openai" ? "（文字发送到 OpenAI）" : ""}`}>
              {voiceFlag.key === "listening" || voiceFlag.key === "preparing" ? <MicIcon size={12} />
                : voiceFlag.key === "answering" ? <SpeakerIcon /> : <span className="spinner small" aria-hidden />}
              {voiceFlag.text}
              {dialogue?.cloudAudio && <span className="flag-cloud" title="云端：声音发送到 OpenAI"><CloudIcon size={12} /></span>}
            </span>
          ) : chatBusy ? <span className="spinner small" aria-label="进行中" /> : wake.standby ? (
            <span className={`wake-flag${wakeHit ? " hit" : ""}`}
              title={`唤醒词待命中：说「${wake.phrase}」开始对话${lastWake ? `。最近一次：${lastWake.text}，${new Date(lastWake.ts).toLocaleTimeString()}` : ""}${(lastWake?.todayCount ?? wake.todayCount) !== null ? `；今天唤醒 ${lastWake?.todayCount ?? wake.todayCount} 次` : ""}`}
              aria-label={`唤醒词待命中${lastWake ? `，最近一次：${lastWake.text}` : ""}`}>
              <WakeIcon />{wakeHit ? "听到了" : "待命"}
            </span>
          ) : null}
          {fault && fault.tone === "bad" && !voiceFlag && (
            <span className="voice-fault" title={`语音对话不可用：${fault.text}`} aria-label={`语音对话不可用：${fault.text}`} />
          )}
        </button>
      </div>
      {connection.status === "retrying" && (
        <div className="banner banner-bad" role="alert">
          实时连接已断开（{connection.error}），从 <Time ms={connection.since} /> 起。第 {connection.attempt} 次重连将在
          {" "}{Math.max(0, Math.ceil((connection.nextAt - now) / 1000))} 秒后进行，恢复后从序号 #{log.cursor} 续接。断开期间页面数据不会更新。
        </div>
      )}
    </header>
  );
}

/** Dot for a source row: a square when its device is not online, as on the device cards. */
export function SourceMark({ row }: { row: SourceRow }) {
  if (row.deviceDown) return <span className="status-mark mark-offline" aria-hidden />;
  return <span className={`dot ${row.thresholdMs === null ? "dot-unknown" : row.stale ? "dot-bad" : "dot-ok"}`} aria-hidden />;
}

/** Source indicators folded into counts; the full list opens on demand so the bar never wraps. */
function SourceSummary({ now }: { now: number }) {
  const { health, devices } = useStore();
  const pop = usePopover();
  const h = health.value;
  const rows = useSourceRows(now);
  const voice = voiceHealthView(health.value?.voice);
  if (!h || !rows) return <div className="status-item"><span className="status-key">来源</span><span className="muted">—</span></div>;
  const { ok, stale, down, unknown } = sourceCounts(rows);
  const simulatedSlots = Object.entries(h.slots).filter(([, s]) => s.source === "simulated" || s.data_origin === "simulated");
  const signals = signalsOf(devices.state);
  const envDevice = environmentSource(devices.state).deviceId;
  // The counts open the devices page at the first source whose device is down or that is stale; the caret lists each.
  const firstStale = rows.find((row) => row.deviceDown) ?? rows.find((row) => row.stale);
  const summaryFocus = firstStale ? focusForSource(firstStale.name, firstStale.slot, signals, envDevice) : null;
  return (
    <div className="status-item popover-anchor" ref={pop.root}>
      <span className="status-key">来源</span>
      <span className="source-split">
        <a className="status-toggle source-link" href={hrefFor("devices", summaryFocus)}
          title={`到设备页查看${firstStale ? `（定位到${firstStale.deviceDown ? "设备不在线" : "超时"}的 ${firstStale.name}）` : ""}${unknown ? `；另有 ${unknown} 个不属于插槽的来源` : ""}`}>
          {rows.length === 0 ? <span className="muted">尚无来源</span> : (
            <>
              {ok > 0 && <span className="source-count"><span className="dot dot-ok" aria-hidden /><span className="num">{ok}</span> 正常</span>}
              {down > 0 && <span className="source-count text-bad"><span className="status-mark mark-offline" aria-hidden /><span className="num">{down}</span> 离线</span>}
              {stale > 0 && <span className="source-count text-bad"><span className="dot dot-bad" aria-hidden /><span className="num">{stale}</span> 超时</span>}
              {ok + stale + down === 0 && unknown > 0 && <span className="source-count muted"><span className="dot dot-unknown" aria-hidden /><span className="num">{unknown}</span> 无插槽</span>}
            </>
          )}
        </a>
        <button type="button" ref={pop.trigger} className="status-toggle source-caret" aria-expanded={pop.open} onClick={pop.toggle}
          aria-label="展开各来源" title="展开各来源">
          <span className="caret" aria-hidden>▾</span>
        </button>
      </span>
      {simulatedSlots.length > 0 && (
        <SimBadge title={`模拟插槽：${simulatedSlots.map(([k]) => label(SLOT_LABELS, k)).join("、")}`} />
      )}
      {pop.open && (
        <div className="popover source-popover" role="dialog" aria-label="来源">
          <ul className="source-popover-list">
            {rows.map((row) => (
              <li key={row.name}>
                <a className="source-item" href={hrefFor("devices", focusForSource(row.name, row.slot, signals, envDevice))}
                  onClick={() => pop.close(false)} title="到设备页定位这个来源">
                  <SourceMark row={row} />
                  <span className="mono-soft">{row.name}</span>
                  {row.simulated && <SimBadge />}
                  <span className="spacer" />
                  <span className="muted small">{row.slot ? label(SLOT_LABELS, row.slot) : "无插槽"}</span>
                  {row.deviceDown && row.device ? (
                    <span className="small text-bad" title={`最后收到 ${ago(row.lastReceived, now)}`}>
                      {row.device.name}{deviceStatusInfo(row.device.status).label}
                    </span>
                  ) : (
                    <span className={`small num ${row.stale ? "text-bad" : "muted"}`}
                      title={row.thresholdMs === null ? "不属于插槽，不判断超时" : `阈值 ${duration(row.thresholdMs)}`}>
                      {ago(row.lastReceived, now)}
                    </span>
                  )}
                </a>
              </li>
            ))}
            {voice?.degraded && (
              <li>
                <a className="source-item" href={hrefFor("devices", "device:local")} onClick={() => pop.close(false)} title="到设备页的本机卡片">
                  <span className="dot dot-bad" aria-hidden />
                  <span>语音</span>
                  <span className="spacer" />
                  <span className="small text-bad">
                    {voice.status?.tone === "bad" ? voice.status.text : `${voice.rows.filter((row) => row.ready === false).map((row) => row.label).join("、")}不可用`}
                  </span>
                </a>
              </li>
            )}
          </ul>
          <div className="small muted popover-foot">点一项到「设备」页定位对应的信号。</div>
        </div>
      )}
    </div>
  );
}

/** Study time for the status bar: continuous_ms from the last state, advanced locally while the phase is active. */
function useStudyMs(now: number): number | null {
  const { snapshot } = useStore();
  const value = snapshot.value?.state.continuous_ms;
  const base = typeof value === "number" ? value : null;
  const at = useRef<{ base: number | null; at: number }>({ base: null, at: 0 });
  if (at.current.base !== base) at.current = { base, at: Date.now() };
  if (base === null) return null;
  return snapshot.value?.phase === "active" ? base + Math.max(0, now - at.current.at) : base;
}

function SessionControls({ now }: { now: number }) {
  const { snapshot } = useStore();
  const { busy, result, setResult, run } = useSessionActions();
  const pop = usePopover();
  const [goal, setGoal] = useState("");
  const [note, setNote] = useState("");
  const goalInput = useRef<HTMLInputElement>(null);
  const studyMs = useStudyMs(now);
  const snap = snapshot.value;

  useEffect(() => {
    if (pop.open) goalInput.current?.focus();
  }, [pop.open]);
  // Successful results are transient; failures stay until the next action (they are also in the notices).
  useEffect(() => {
    if (!result?.ok) return;
    const timer = window.setTimeout(() => setResult(null), 2500);
    return () => window.clearTimeout(timer);
  }, [result, setResult]);

  if (!snap) return null;
  const phase = snap.phase;
  const start = async () => {
    if (await run("start", "开始", { goal, note })) {
      setGoal("");
      setNote("");
      pop.close(false);
    }
  };

  return (
    <div className="status-item session-status">
      <span className="status-key">会话</span>
      {!snap.session_id ? (
        <div className="popover-anchor" ref={pop.root}>
          <span className="muted">无</span>
          <button type="button" ref={pop.trigger} className="button primary compact" aria-expanded={pop.open}
            onClick={pop.toggle}>开始</button>
          {pop.open && (
            <form className="popover start-popover" aria-label="开始会话"
              onSubmit={(event) => { event.preventDefault(); void start(); }}>
              <label>目标分钟
                <input ref={goalInput} type="number" min="0" step="any" inputMode="decimal" value={goal} placeholder="可省略"
                  onChange={(e) => setGoal(e.target.value)} />
              </label>
              <label>小目标
                <input type="text" value={note} placeholder="可省略，一行" maxLength={200} onChange={(e) => setNote(e.target.value)} />
              </label>
              {result && !result.ok && <div className="small text-bad" role="alert">{result.text}</div>}
              <div className="button-row">
                <span className="spacer" />
                <button type="button" className="button" onClick={() => pop.close(true)}>取消</button>
                <button type="submit" className="button primary" disabled={busy !== null}>
                  开始{busy === "start" && <span className="spinner small" aria-hidden />}
                </button>
              </div>
            </form>
          )}
        </div>
      ) : (
        <>
          <Badge tone={phase === "active" ? "ok" : "warn"}>{label(PHASE_LABELS, phase)}</Badge>
          <span className="num" title="连续学习：continuous_ms，学习中按本地时钟推进">连续学习 {duration(studyMs)}</span>
          {SESSION_ACTIONS.filter((a) => a.enabled(phase)).map(({ action, text }) => (
            <button key={action} type="button" className="button compact" disabled={busy !== null}
              onClick={() => void run(action, text)}>
              {text}{busy === action && <span className="spinner small" aria-hidden />}
            </button>
          ))}
        </>
      )}
      {result && (snap.session_id || result.ok) && (
        <span className={`small ${result.ok ? "text-ok" : "text-bad"}`} role="status" title={result.text}>
          {result.ok ? "已提交" : "失败"}
        </span>
      )}
    </div>
  );
}

/** Notices shown at once; the rest fold into 「还有 N 条」. */
const NOTICES_VISIBLE = 2;

/**
 * Failure notices as a narrow band at the top of the content column. It is part of the layout (it pushes the content
 * down instead of covering it), so it never sits over a control. Each notice is one line; a notice goes away when its
 * request succeeds again (see lib/notices.ts), with a short fade.
 */
export function Notices() {
  const { notices, dismiss } = useStore();
  const [expanded, setExpanded] = useState(false);
  if (!notices.length) return null;
  // Newest first; the leaving ones keep their place while they fade.
  const ordered = [...notices].reverse();
  const visible = expanded ? ordered : ordered.slice(0, NOTICES_VISIBLE);
  const hidden = ordered.length - visible.length;
  return (
    <section className="notices" aria-label="请求失败提示" aria-live="polite">
      {visible.map((notice) => (
        <div key={notice.id} className={`notice${notice.leavingAt !== null ? " leaving" : ""}`} role="alert">
          <strong className="notice-title">请求失败</strong>
          {notice.count > 1 && <span className="notice-count num">×{notice.count}</span>}
          <span className="notice-message" title={notice.message}>{notice.message}</span>
          <span className="notice-time small"><Time ms={notice.at} /></span>
          <button type="button" className="icon-button notice-close" aria-label="关闭这条提示" onClick={() => dismiss(notice.id)}>×</button>
        </div>
      ))}
      {(hidden > 0 || expanded) && ordered.length > NOTICES_VISIBLE && (
        <button type="button" className="link-button notices-more" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
          {expanded ? "收起" : `还有 ${hidden} 条`}
        </button>
      )}
    </section>
  );
}
