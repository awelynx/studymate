import { useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import { describe, useNow, useStore } from "../store";
import { fullTime, localDay, shortTime } from "../lib/time";
import { clearMessage, enrollMessage, type Enrollment, type EnrollmentView, type PerceptionStatus } from "../lib/perception";
import { attemptView, outcomeText, type AttemptView } from "../lib/enrollment";

type Action = "enroll" | "reenroll" | "clear";

/** What clearing does, said before it is done (the confirmation) and nowhere else. */
export const CLEAR_CONSEQUENCE =
  "会删除本机保存的登记。感知马上认不出你，回到「需要登记本人」；重新登记之前，感知不会把你的学习状态交给决策。";

export const REENROLL_TITLE = "用当前摄像头画面重新登记，成功后覆盖原登记；画面里没有一张合格的人脸时保留原登记";

/** Date and minute of the saved enrolment; the exact time is on hover. */
export function enrolledAt(ms: number): string {
  const date = new Date(ms);
  return `${localDay(ms)} ${String(date.getHours()).padStart(2, "0")}:${String(date.getMinutes()).padStart(2, "0")}`;
}

/**
 * 「本人登记」 inside the perception row: the state in words, the saved time and sample count when the service sends
 * them, and the actions the state allows. Enrolled: 「重新登记」 (POST, overwrites on success) and 「清除登记」 (DELETE,
 * after an inline confirmation). A model mismatch or an unreadable file says why and offers 「重新登记」; not enrolled
 * offers 「登记本人」.
 */
export function EnrollmentBlock({ view, status, initialConfirm = false, attemptAt }: {
  view: EnrollmentView; status: PerceptionStatus; initialConfirm?: boolean;
  /** Tests only: the performance.now() the latest request is judged at (pending seconds, overdue). */
  attemptAt?: number;
}) {
  const { refreshPerception, notify, resolve, enrollment, enrollPerception } = useStore();
  const [busy, setBusy] = useState<Action | null>(null);
  const [confirming, setConfirming] = useState(initialConfirm);
  // A result belongs to the state it was produced in; a change of state (or of enrolment) ends it.
  const [result, setResult] = useState<{ ok: boolean; text: string; stateKey: string } | null>(null);
  const cancelRef = useRef<HTMLButtonElement>(null);
  const clearRef = useRef<HTMLButtonElement>(null);
  const stateKey = JSON.stringify([status.status, status.reason, view.kind, view.enrolledMs, view.sampleCount]);
  useEffect(() => {
    setResult((current) => (current && current.stateKey !== stateKey ? null : current));
    setConfirming((open) => (open && view.kind !== "enrolled" ? false : open));
  }, [stateKey, view.kind]);
  useEffect(() => {
    if (confirming && !initialConfirm) cancelRef.current?.focus();
  }, [confirming, initialConfirm]);

  const enroll = async (action: "enroll" | "reenroll") => {
    if (busy) return;
    setBusy(action);
    setResult(null);
    let value: Enrollment | null = null;
    let requestError: string | null = null;
    try {
      value = await enrollPerception(action === "reenroll");
      resolve("perception-enroll");
    } catch (err) {
      requestError = describe(err);
      notify("perception-enroll", err);
    }
    // An accepted request with an id, or source_busy naming the running one, is followed below to its result; the
    // rest say how the request went here.
    if (!(value?.enrollment_id && (value.ok || value.error === "source_busy"))) {
      const message = enrollMessage(value, requestError);
      setResult({
        ...message,
        // The old enrollment stays active until the service reports a new one.
        text: message.ok && action === "reenroll" ? "已提交重新登记：画面里认出合格的人脸就覆盖原登记，否则保留原登记" : message.text,
        stateKey,
      });
    }
    setBusy(null);
    void refreshPerception();
  };

  const clear = async () => {
    if (busy) return;
    setBusy("clear");
    setResult(null);
    let value: Enrollment | null = null;
    let requestError: string | null = null;
    try {
      value = await api.clearEnrollment();
      resolve("perception-clear");
    } catch (err) {
      requestError = describe(err);
      notify("perception-clear", err);
    }
    const message = clearMessage(value, requestError);
    setResult({ ...message, stateKey });
    setBusy(null);
    if (message.ok) setConfirming(false);
    void refreshPerception();
  };

  const closeConfirm = () => {
    setConfirming(false);
    requestAnimationFrame(() => clearRef.current?.focus());
  };
  const spinner = (action: Action) => busy === action && <span className="spinner small" aria-hidden />;
  const enrolled = view.kind === "enrolled";
  const needsRedo = view.kind === "model_mismatch" || view.kind === "load_failed";
  const tone = enrolled ? (view.saveFailed ? "warn" : "ok") : "warn";
  // Re-renders every second; the pending request's seconds are counted on the monotonic clock.
  useNow(1000);
  const attempt = attemptView(enrollment, status.last_enrollment, view.enrolledMs, attemptAt ?? performance.now(), status.enrolled === true);
  const pending = attempt?.phase === "pending";
  // An ended request that can be retried carries the retry; the header's enrol button would repeat it.
  const retryHere = attempt !== null && attempt.phase !== "pending" && attempt.phase !== "saved";
  const startAgain = () => void enroll(enrolled ? "reenroll" : "enroll");
  // The attempt's own words replace the state's general explanation, except for why an old file cannot be used.
  const explain = attempt && attempt.phase !== "saved" && !needsRedo ? null : view.explain;

  return (
    <div className={`enroll enroll-${view.kind}`} role="group" aria-labelledby="enroll-title">
      <div className="enroll-line">
        <span id="enroll-title" className="muted">本人登记</span>
        <span className={`dot dot-${tone}`} aria-hidden />
        <strong className={`tone-${tone}`} title={status.reason ?? undefined}>{view.label}</strong>
        <span className="enroll-actions">
          {enrolled && (
            <>
              {!retryHere && (
                <button type="button" className="button compact" disabled={busy !== null || pending} title={REENROLL_TITLE}
                  onClick={() => void enroll("reenroll")}>
                  {busy === "reenroll" || pending ? "登记中…" : "重新登记"}{spinner("reenroll")}
                </button>
              )}
              <button type="button" ref={clearRef} className="button compact quiet-danger" disabled={busy !== null}
                aria-expanded={confirming} aria-controls={confirming ? "enroll-confirm" : undefined}
                onClick={() => (confirming ? closeConfirm() : setConfirming(true))}>
                清除登记
              </button>
            </>
          )}
          {needsRedo && !retryHere && (
            <button type="button" className="button primary compact" disabled={busy !== null || pending}
              onClick={() => void enroll("enroll")}>
              {busy === "enroll" || pending ? "登记中…" : "重新登记"}{spinner("enroll")}
            </button>
          )}
          {view.kind === "not_enrolled" && !retryHere && (
            <button type="button" className="button primary compact" disabled={busy !== null || pending}
              onClick={() => void enroll("enroll")}>
              {busy === "enroll" || pending ? "登记中…" : "登记本人"}{spinner("enroll")}
            </button>
          )}
        </span>
      </div>
      {enrolled && (view.enrolledMs !== null || view.sampleCount !== null) && (
        <div className="enroll-meta muted">
          {view.enrolledMs !== null && (
            <span>登记于 <time className="num" dateTime={new Date(view.enrolledMs).toISOString()} title={fullTime(view.enrolledMs)}>{enrolledAt(view.enrolledMs)}</time></span>
          )}
          {view.enrolledMs !== null && view.sampleCount !== null && <span aria-hidden> · </span>}
          {view.sampleCount !== null && <span className="num">{view.sampleCount} 个样本</span>}
        </div>
      )}
      {explain && <p className={`enroll-explain${view.saveFailed ? " text-warn" : ""}`}>{explain}</p>}
      {attempt && (
        <AttemptLine attempt={attempt} enrolled={status.enrolled === true} busy={busy !== null} onRetry={startAgain} />
      )}
      {confirming && enrolled && (
        <div className="enroll-confirm" id="enroll-confirm" role="group" aria-labelledby="enroll-confirm-title"
          onKeyDown={(event) => { if (event.key === "Escape" && !event.nativeEvent.isComposing) { event.stopPropagation(); closeConfirm(); } }}>
          <p><strong id="enroll-confirm-title">清除本人登记？</strong>{CLEAR_CONSEQUENCE}</p>
          <div className="button-row">
            <button type="button" ref={cancelRef} className="button compact" disabled={busy === "clear"} onClick={closeConfirm}>保留登记</button>
            <button type="button" className="button compact danger" disabled={busy !== null} onClick={() => void clear()}>
              {busy === "clear" ? "清除中…" : "清除登记"}{spinner("clear")}
            </button>
          </div>
        </div>
      )}
      {result?.stateKey === stateKey && (
        <div className={`small ${result.ok ? "text-ok" : "text-bad"}`} role="status">{result.text}</div>
      )}
    </div>
  );
}

/**
 * The panel's latest enrolment request, matched by enrollment_id: in progress (with its seconds), saved, no qualified
 * frames, save failed (first time, or with the old enrolment kept) or cancelled. Results after a reload come from the
 * status's last_enrollment and carry their time.
 */
export function AttemptLine({ attempt, enrolled, busy, onRetry }: {
  attempt: AttemptView; enrolled: boolean; busy: boolean; onRetry: () => void;
}) {
  if (attempt.phase === "pending") {
    const { overdue } = attempt;
    const seconds = Math.floor(attempt.elapsedMs / 1000);
    return (
      <div className={`enroll-attempt${overdue ? " enroll-attempt-warn" : ""}`} role="status" data-enrollment-id={attempt.id}>
        {overdue ? (
          <>
            <p className="enroll-attempt-title tone-warn">还没收到这次登记的结果</p>
            <p className="enroll-attempt-body">结果可能没送到。面板已补查一次，结果到了会自动更新；也可以再登记一次。</p>
            <div className="button-row">
              <button type="button" className="button compact" disabled={busy} onClick={onRetry}>再登记一次</button>
            </div>
          </>
        ) : (
          <>
            <p className="enroll-attempt-title">
              <span className="spinner small" aria-hidden />
              {attempt.joined ? "已有一次登记在进行" : "正在登记"}
              <span className="muted num enroll-attempt-seconds" title="从服务开始这次登记算起；拿不到服务时间时从面板收到回应算起">{seconds} 秒</span>
            </p>
            <p className="enroll-attempt-body">
              请正对摄像头。采样最多 10 秒，结果出来会自动显示。{attempt.replacing ? "成功后覆盖原登记；不成功就保留原登记。" : ""}
            </p>
          </>
        )}
      </div>
    );
  }
  const text = outcomeText(attempt, enrolled);
  const time = attempt.phase === "interrupted" ? null : attempt.result.atMs;
  return (
    <div className={`enroll-attempt enroll-attempt-${text.tone}`} role="status" data-enrollment-id={attempt.id}
      data-outcome={attempt.phase}>
      <p className={`enroll-attempt-title tone-${text.tone}`}>
        {text.title}
        {attempt.phase !== "interrupted" && attempt.restored && time !== null && (
          <time className="muted num enroll-attempt-seconds" dateTime={new Date(time).toISOString()} title={fullTime(time)}>
            {shortTime(time)}
          </time>
        )}
      </p>
      {text.body && <p className="enroll-attempt-body">{text.body}</p>}
      {text.retry && (
        <div className="button-row">
          <button type="button" className="button primary compact" disabled={busy} onClick={onRetry}>
            再试一次{busy && <span className="spinner small" aria-hidden />}
          </button>
        </div>
      )}
    </div>
  );
}
