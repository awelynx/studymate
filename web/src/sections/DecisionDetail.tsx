import { own } from "../lib/lookup";
import { useState } from "react";
import type { DecisionRecord } from "../api/types";
import { Bars, Badge, DemoBadge, Id, KeyValues, REPLAY_DATA_TITLE, SimBadge, Time } from "../components/ui";
import { isDemoProfile } from "../lib/demo";
import { CANDIDATE_LABELS, CLASS_LABELS, actionLabel, decisionReason, label, ruleText } from "../lib/labels";
import { feedbackSourceLabel, speechText } from "../lib/voice";
import { actionsForDecision, countsText, summarizeActions, summaryTone } from "../lib/actions";
import { DecisionActions } from "./Actions";
import { FOCUS_NOTE, focusOmits, modeLabel, runModeText } from "../lib/interactionMode";
import {
  OUTPUT_HINTS, groupSuppressed, groupTitle, outputAuditOf, outputLabel, reasonCode, suppressedByFocus, waitingOutputs, type OutputAudit,
} from "../lib/outputs";
import { FocusIcon } from "./InteractionMode";
import { probabilityRows } from "../lib/decisionModel";
import { CompareBlock, PersonalProbabilities, RuleDecided } from "./DecisionModel";

/** A decision as received; any field may be missing (older rows, model decisions, future fields). */
export type DecisionLike = Partial<DecisionRecord> & Record<string, unknown>;

const isNum = (value: unknown): value is number => typeof value === "number" && Number.isFinite(value);
const isObject = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);

/** Class probabilities from a model backend, if the decision carries them. */
export function probabilitiesOf(decision: DecisionLike): Record<string, number> | null {
  const candidate = decision.probabilities ?? (isObject(decision.snapshot) ? decision.snapshot.probabilities : undefined);
  if (!isObject(candidate)) return null;
  const entries = Object.entries(candidate).filter(([, v]) => isNum(v)) as [string, number][];
  return entries.length ? Object.fromEntries(entries) : null;
}

/** What the perception behind a decision was, by snapshot.calibration (ready is not mentioned). */
const CALIBRATION_TEXT: Record<string, string> = {
  fallback: "粗粒度判定：未做个人校准，只按是否在座和键鼠活动判断",
  missing: "未校准：活动判断为未知",
  source_mismatch: "校准用的视频源和当时的源不一致",
};

/** Short names for the decision backends in the feed; unknown ones show their code. */
export const BACKEND_LABELS: Record<string, string> = { rules: "规则", rule: "规则", xgboost: "模型", model: "模型" };

export function backendOf(decision: DecisionLike): string | null {
  return typeof decision.backend === "string" ? decision.backend : null;
}

/**
 * The 「动作」 block reads the decision's own `actions` array and is left out when the decision sent no actions.
 * `compare` adds 「同一情境对照」, which asks the service to recompute the decision (needs the store).
 */
export function DecisionDetail({ decision, now, compare = false }: { decision: DecisionLike; now?: number; compare?: boolean }) {
  const scores = [
    { label: "score 得分", value: decision.score, hint: "benefit − (1 − acceptance)" },
    { label: "benefit 收益", value: decision.benefit },
    { label: "acceptance 接受概率", value: decision.acceptance_probability },
  ].filter((item): item is { label: string; value: number; hint?: string } => isNum(item.value));
  const probabilities = probabilitiesOf(decision);
  const personalRows = probabilityRows(decision);
  const snapshot = isObject(decision.snapshot) ? decision.snapshot : null;
  const profileVersion = snapshot && typeof snapshot.profile_version === "string" ? snapshot.profile_version : null;
  const entryIds = snapshot && Array.isArray(snapshot.profile_entry_ids) ? snapshot.profile_entry_ids as string[] : null;
  // snapshot.calibration: the calibration of the perception snapshot this decision used (null without perception).
  const calibration = snapshot && typeof snapshot.calibration === "string" ? snapshot.calibration : null;
  const hasVersions = typeof decision.config_version === "string" || profileVersion !== null;
  const backend = backendOf(decision);
  // `rule` is the rules policy's gate; `hard_rule` is what blocked model inference. Either may be set.
  const actions = actionsForDecision(decision);
  const hardRules = [...new Set([decision.rule, decision.hard_rule].filter((r): r is string => typeof r === "string" && r !== ""))];
  // A model-backend decision whose hard rule stopped inference: both probability objects are null (contract).
  const preInference = typeof decision.hard_rule === "string" && decision.hard_rule !== "" && backend !== "rules" && backend !== "rule"
    && ("base_probabilities" in decision || "personalized_probabilities" in decision) && !personalRows ? decision.hard_rule : null;
  const reason = typeof decision.reason === "string" ? decisionReason(decision.reason) : null;

  return (
    <div className="decision-detail">
      <div className="detail-block">
        <h4>概况</h4>
        <dl className="kv compact">
          {decision.decision_id && <div className="kv-row"><dt>decision_id</dt><dd><Id value={decision.decision_id} keep={24} /></dd></div>}
          {decision.session_id && <div className="kv-row"><dt>session_id</dt><dd><Id value={decision.session_id} keep={24} /></dd></div>}
          {isNum(decision.ts_ms) && <div className="kv-row"><dt>时间</dt><dd><Time ms={decision.ts_ms} /></dd></div>}
          {decision.mode && (
            <div className="kv-row"><dt>运行模式</dt><dd>
              {runModeText(decision.mode)} <span className="mono-soft muted">{decision.mode}</span>
            </dd></div>
          )}
          {"interaction_mode" in decision && (
            <div className="kv-row"><dt>交互模式</dt><dd>
              {modeLabel(decision.interaction_mode)
                ? <>{modeLabel(decision.interaction_mode)} <span className="mono-soft muted">{String(decision.interaction_mode)}</span></>
                : <span className="muted">未记录（较早的决策）</span>}
            </dd></div>
          )}
          {decision.candidate && <div className="kv-row"><dt>触发</dt><dd title={decision.candidate}>{label(CANDIDATE_LABELS, decision.candidate)}</dd></div>}
          {decision.action && (
            <div className="kv-row"><dt>动作</dt><dd>
              <span className="mono-soft">{decision.action}{decision.variant ? ` / ${decision.variant}` : ""}</span>
              <span className="muted"> {actionLabel(decision.action, decision.variant)}</span>
            </dd></div>
          )}
          {typeof decision.emitted === "boolean" && <div className="kv-row"><dt>实际输出</dt><dd>{decision.emitted ? "是" : "否（影子）"}</dd></div>}
          {backend && (
            <div className="kv-row"><dt>后端</dt><dd title={backend}>
              {label(BACKEND_LABELS, backend)}
              {typeof decision.model_version === "string" && <span className="mono-soft"> · {decision.model_version}</span>}
            </dd></div>
          )}
          {typeof decision.feedback_answered === "boolean" && (
            <div className="kv-row"><dt>反馈</dt><dd>
              {decision.feedback_answered
                ? <>
                  <span className="mono-soft">{String(decision.feedback)}</span>
                  {feedbackSourceLabel(decision.feedback_source) && <> · {feedbackSourceLabel(decision.feedback_source)}</>}
                  {speechText(decision.feedback_word_count as number | null | undefined, decision.feedback_speech_ms as number | null | undefined)
                    && <span className="small muted">（{speechText(decision.feedback_word_count as number | null, decision.feedback_speech_ms as number | null)}）</span>}
                  {" "}<Time ms={typeof decision.feedback_ts_ms === "number" ? decision.feedback_ts_ms : null} />
                </>
                : <span className="muted">未回应</span>}
            </dd></div>
          )}
          {calibration && calibration !== "ready" && (
            <div className="kv-row"><dt>感知</dt><dd>
              {own(CALIBRATION_TEXT, calibration) ?? "校准状态"} <code className="mono code-soft">calibration: {calibration}</code>
            </dd></div>
          )}
          {isDemoProfile(decision.config_profile) && (
            <div className="kv-row"><dt>配置</dt><dd><DemoBadge /> <span className="muted small">按演示参数作出，提醒间隔、冷却比标准配置短</span></dd></div>
          )}
          {(decision.contains_simulated_data || decision.contains_replay_data) && (
            <div className="kv-row"><dt>数据</dt><dd>
              {decision.contains_simulated_data && <SimBadge title="决策输入含模拟数据" />}
              {decision.contains_replay_data && <> <span title={REPLAY_DATA_TITLE}>本段含回放数据</span></>}
            </dd></div>
          )}
        </dl>
      </div>
      <OutputsBlock audit={outputAuditOf(decision)} legacyFocus={focusOmits(decision)} />
      {actions && actions.length > 0 && <ActionsBlock actions={actions} now={now ?? Date.now()} />}
      {reason?.text && (
        <div className="detail-block"><h4>依据</h4><p className="reason" title={reason.title}>{reason.text}</p></div>
      )}
      {scores.length > 0 && (
        <div className="detail-block">
          <h4>得分</h4>
          <Bars items={scores} min={-1} max={1} />
        </div>
      )}
      {personalRows && (
        <div className="detail-block">
          <h4>动作概率</h4>
          <PersonalProbabilities rows={personalRows} decision={decision} />
        </div>
      )}
      {!personalRows && preInference && (
        <div className="detail-block">
          <h4>动作概率</h4>
          <RuleDecided rule={preInference} />
        </div>
      )}
      {compare && decision.decision_id && <CompareBlock decision={decision} />}
      {probabilities && !personalRows && (
        <div className="detail-block">
          <h4>类别概率</h4>
          <Bars min={0} max={1} items={Object.entries(probabilities).map(([k, v]) => ({
            key: k, value: v, hint: `${own(CLASS_LABELS, k) ?? k}（${k}）`,
            label: <>{own(CLASS_LABELS, k) ?? k} <code className="bar-code">{k}</code></>,
          }))} />
        </div>
      )}
      {hardRules.length > 0 && (
        <div className="detail-block"><h4>命中的硬规则</h4>
          <div className="badge-row">{hardRules.map((rule) => <Badge key={rule} title={`规则 ${rule}`}>{ruleText(rule)}</Badge>)}</div>
        </div>
      )}
      {hasVersions && (
        <div className="detail-block">
          <h4>配置和画像版本</h4>
          <dl className="kv compact">
            {typeof decision.config_version === "string" && <div className="kv-row"><dt>config_version</dt><dd className="mono-soft">{decision.config_version}</dd></div>}
            {profileVersion && <div className="kv-row"><dt>profile_version</dt><dd><Id value={profileVersion} keep={16} /></dd></div>}
            {entryIds && <div className="kv-row"><dt>生效画像条目</dt><dd>{entryIds.length ? entryIds.map((id) => <Id key={id} value={id} keep={8} />) : <span className="muted">无</span>}</dd></div>}
          </dl>
        </div>
      )}
      {snapshot && <SnapshotBlock snapshot={snapshot} />}
    </div>
  );
}

/**
 * 「提醒通道」: per channel, what the reminder meant to send, what went to the board and what was left out and why
 * (planned / delivered / suppressed outputs). A focus-mode decision from before those fields keeps the general note.
 */
export function OutputsBlock({ audit, legacyFocus }: { audit: OutputAudit | null; legacyFocus: boolean }) {
  if (!audit) {
    if (!legacyFocus) return null;
    return (
      <div className="detail-block focus-note" role="note">
        <h4><FocusIcon />{FOCUS_NOTE}</h4>
        <p className="small">这条记录早于通道明细，无法逐条说明。作出决策时是专注模式，按规则提醒只发到屏幕（文字和表情）。</p>
      </div>
    );
  }
  const waiting = waitingOutputs(audit);
  const focus = suppressedByFocus(audit);
  const channel = (kind: string) => (
    <span className="output-chip" key={kind} title={OUTPUT_HINTS[kind] ? `${outputLabel(kind)}：${OUTPUT_HINTS[kind]}` : undefined}>
      {outputLabel(kind)}
    </span>
  );
  return (
    <div className="detail-block outputs-block">
      <h4>提醒通道{focus && <span className="outputs-focus"><FocusIcon />{FOCUS_NOTE}</span>}</h4>
      <dl className="kv compact outputs">
        <div className="kv-row"><dt>本来要发</dt><dd>{audit.planned.length ? audit.planned.map(channel) : <span className="muted">没有记录</span>}</dd></div>
        <div className="kv-row"><dt>实际发出</dt><dd>{audit.delivered.length ? audit.delivered.map(channel) : <span className="muted">没有发到主板</span>}</dd></div>
        <div className="kv-row"><dt>省掉</dt><dd>
          {audit.suppressed.length ? (
            <ul className="outputs-omitted">
              {groupSuppressed(audit.suppressed).map((group) => (
                <li key={group.reason} title={groupTitle(group)}>
                  {group.kinds.map(channel)}
                  {/* The heading already says 「专注模式：只发屏幕」; the focus group then needs only its channels. */}
                  {!(focus && group.reason === "interaction_mode_focus") && <span className="outputs-reason">· {group.label}</span>}
                  <span className="sr-only">{focus && group.reason === "interaction_mode_focus" ? `${group.label}，` : ""}{reasonCode(group.reason)}</span>
                </li>
              ))}
            </ul>
          ) : <span className="muted">没有</span>}
        </dd></div>
        {waiting.length > 0 && (
          <div className="kv-row"><dt>等待下发</dt><dd>{waiting.map(channel)}</dd></div>
        )}
      </dl>
      <p className="small muted outputs-foot">「实际发出」指服务已向主板发出请求，执行结果看下面的动作。</p>
    </div>
  );
}

function ActionsBlock({ actions, now }: { actions: NonNullable<ReturnType<typeof actionsForDecision>>; now: number }) {
  const summary = summarizeActions(actions, now);
  return (
    <div className="detail-block">
      <h4>
        动作 <span className="muted num">{summary.total} 个</span>
        <span className={`tone-${summaryTone(summary)}`}>，{summary.ok === summary.total ? "全部成功" : countsText(summary)}</span>
      </h4>
      <DecisionActions actions={actions} now={now} />
    </div>
  );
}

/** Condition snapshot sorted by key, with a key filter; two key/value columns when the panel is wide enough. */
function SnapshotBlock({ snapshot }: { snapshot: Record<string, unknown> }) {
  const [filter, setFilter] = useState("");
  const keys = Object.keys(snapshot).sort();
  const needle = filter.trim().toLowerCase();
  const shown = needle ? keys.filter((key) => key.toLowerCase().includes(needle)) : keys;
  return (
    <div className="detail-block">
      <div className="detail-block-head">
        <h4>条件快照 <span className="muted num">{needle ? `${shown.length} / ${keys.length}` : keys.length} 项</span></h4>
        <input type="search" className="key-filter" value={filter} placeholder="按键名过滤" aria-label="按键名过滤条件快照"
          onChange={(e) => setFilter(e.target.value)} />
      </div>
      {shown.length ? <KeyValues data={Object.fromEntries(shown.map((key) => [key, snapshot[key]]))} className="kv-two" />
        : <div className="muted small">没有匹配「{filter.trim()}」的键。</div>}
    </div>
  );
}
