import { Fragment, useEffect, useRef, useState, type ReactNode } from "react";
import { ApiError, api } from "../api/client";
import { describe, useStore, type Loadable } from "../store";
import { Empty, ErrorLine, Loading, Time } from "../components/ui";
import { latestOnly } from "../lib/latest";
import { own } from "../lib/lookup";
import { actionLabel, ruleText } from "../lib/labels";
import { sharedValue, useShared } from "../lib/route";
import {
  CONTEXT_LABELS, KIND_LABELS, MODEL_ACTIONS, REJECTION_LABELS, RETRAIN_REASON_LABELS, actionName, adaptComparison,
  adaptVersions, applyModelChange, contextName, currentVersion, defaultPair, isOlder, modelActionOf, modelChangeNotice,
  percent, probabilityRows, readContributions, readPersonalization, readProbabilities, retrainOf, rollbackConsequences,
  ruleEffect, shiftsOf, signed, topAction, type Comparison, type CompareSide, type Contributions, type ModelChange,
  type ModelVersion, type ModelVersions, type Personalization, type ProbabilityRow, type Replay, type Rollback,
  type RuleEffect,
} from "../lib/decisionModel";

/* The card and decision detail share the latest version list and refresh state. */
const versionList = sharedValue<Loadable<ModelVersions>>({ value: null, error: null, loading: false });
const versionRequests = latestOnly();

async function loadModelVersions() {
  versionList.set({ ...versionList.get(), loading: true });
  const { stale, value, error } = await versionRequests.run(async () => {
    const versions = adaptVersions(await api.decisionModelVersions());
    if (!versions) throw new Error("服务返回的版本列表格式不对");
    return versions;
  });
  if (stale) return;
  versionList.set(value
    ? { value, error: null, loading: false }
    : { ...versionList.get(), error: describe(error), loading: false });
}

/** Applies the current version at once, including when its metadata is still loading. */
function applyChangeNow(change: ModelChange) {
  const previous = versionList.get();
  const next = applyModelChange(previous.value, change);
  if (next !== previous.value) versionList.set({ ...previous, value: next });
}

let appliedChange: ModelChange | null = null;

export function useModelVersions() {
  const { health, recordVersion, modelChange } = useStore();
  const [{ value: versions, error, loading }] = useShared(versionList);
  // A new session record can bring a new version; /health names the version in use; decision_model_changed says so
  // at once (update, rollback or the CLI).
  const inUse = health.value?.decision_model_version ?? null;
  useEffect(() => {
    if (modelChange && appliedChange !== modelChange) {
      appliedChange = modelChange;
      applyChangeNow(modelChange);
    }
    void loadModelVersions();
  }, [recordVersion, inUse, modelChange]);
  return { versions, error, loading, load: loadModelVersions, change: modelChange };
}

/* Version card */

const rollbackRequest = sharedValue<Exclude<Rollback, { phase: "confirming" }>>({ phase: "idle" });

export function DecisionModelPanel() {
  const { health, refreshHealth } = useStore();
  const { versions, error, loading, load, change } = useModelVersions();
  const [request, setRequest] = useShared(rollbackRequest);
  const [target, setTarget] = useState<string | null>(null);
  const rollback: Rollback = target === null ? request : { phase: "confirming", target };
  const confirm = async (target: string) => {
    if (rollbackRequest.get().phase === "pending") return;
    setTarget(null);
    setRequest({ phase: "pending", target });
    try {
      const answer = await api.rollbackDecisionModel(target);
      const previous = versionList.get();
      if (answer?.current_version === target && previous.value) {
        const ordinal = typeof answer.ordinal === "number" && Number.isInteger(answer.ordinal) && answer.ordinal >= 0
          ? answer.ordinal : previous.value.versions.find((v) => v.version === target)?.ordinal ?? null;
        versionList.set({ ...previous, value: { ...previous.value, current: target, currentOrdinal: ordinal }, error: null });
      }
      setRequest({ phase: "done", target });
    } catch (err) {
      setRequest({ phase: "failed", target, error: describe(err) });
      return;
    }
    refreshHealth();
    await load();
  };
  if (!versions) {
    if (error) return <ErrorLine>读取决策模型版本失败：{error} <button type="button" className="button compact" onClick={() => void load()}>重试</button></ErrorLine>;
    return <Loading />;
  }
  // A change this panel started is already reported by the rollback status; others (CLI, a new version, another
  // panel) get one line.
  const own = change?.reason === "rollback" && request.phase !== "idle" && request.target === change.version;
  const notice = change && !own && versions.current === change.version ? modelChangeNotice(change) : null;
  return (
    <VersionCard versions={versions} retrain={retrainOf(health.value)} rollback={rollback} loadError={error} notice={notice}
      refreshing={loading} onRefresh={() => void load()}
      onAsk={setTarget}
      onCancel={() => setTarget(null)}
      onConfirm={(target) => void confirm(target)} />
  );
}

export function VersionCard({
  versions, retrain, rollback, loadError = null, refreshing = false, notice = null, onRefresh, onAsk, onCancel, onConfirm,
}: {
  versions: ModelVersions;
  /** One line about a version change that came over the stream (CLI switch, a new version); null for none. */
  notice?: string | null;
  retrain: { suggested: boolean; reasons: string[] };
  rollback: Rollback;
  loadError?: string | null;
  refreshing?: boolean;
  onRefresh?: () => void;
  onAsk: (target: string) => void;
  onCancel: () => void;
  onConfirm: (target: string) => void;
}) {
  const current = currentVersion(versions);
  if (versions.current === null) {
    return <Empty>当前用规则决策，没有个人决策模型版本。</Empty>;
  }
  const others = versions.versions.filter((v) => v.version !== versions.current).reverse();
  const busy = rollback.phase === "pending";
  const last = versions.lastUpdate;
  const held = last && last.previous === last.current && last.current === versions.current;
  const ordinal = versions.currentOrdinal ?? current?.ordinal;
  return (
    <div className="model-card">
      <div className="model-head">
        <div className="model-title">
          <span className="model-version num">{versions.current}</span>
          {ordinal != null && <span className="model-ordinal num" title="版本序号">#{ordinal}</span>}
          <span className="model-kind">{own(KIND_LABELS, current?.kind) ?? current?.kind ?? ""}</span>
          <span className="badge badge-accent">当前</span>
        </div>
        {onRefresh && <button type="button" className="button compact" onClick={onRefresh} disabled={refreshing}>{refreshing ? "刷新中…" : "刷新"}</button>}
      </div>
      {current?.createdMs != null && (
        <p className="small muted model-meta">
          <Time ms={current.createdMs} /> 整理后生成{current.parent ? <>，从 <span className="num">{current.parent}</span> 继续</> : null}
        </p>
      )}
      {notice && <p className="small model-status model-change" role="status">{notice}</p>}
      {loadError && <ErrorLine>刷新失败，下面是上次读到的内容：{loadError}</ErrorLine>}
      {retrain.suggested && (
        <p className="model-retrain" role="note">
          个人修正最近帮助有限，可以考虑重新训练底座模型。
          {retrain.reasons.length > 0 && <span className="muted">（{retrain.reasons.map((r) => own(RETRAIN_REASON_LABELS, r) ?? r).join("；")}）</span>}
        </p>
      )}
      {current && (current.kind !== "base" ? <CurrentDetails version={current} /> : (
        <p className="small model-base-note">现在用的是底座，不带个人修正。</p>
      ))}
      {held && (
        <p className="small muted model-held">
          最近一次整理（<Time ms={last.createdMs} />，新增 {last.newLabels} 条标注）没有候选通过回放检查，仍用 {last.current}
          {last.candidates.length > 0 && <>：{last.candidates.map((c) =>
            `${own(KIND_LABELS, c.kind) ?? c.kind}${c.reasons.length ? `（${c.reasons.map((r) => own(REJECTION_LABELS, r) ?? r).join("、")}）` : ""}`).join("，")}</>}。
        </p>
      )}
      {others.length > 0 && (
        <div className="model-others">
          <h4>其他版本</h4>
          <ul className="model-list">
            {others.map((v) => {
              const older = isOlder(versions, v.version, versions.current);
              const verb = older ? "回滚到" : "切换到";
              const target = rollback.phase !== "idle" && rollback.target === v.version ? rollback : null;
              return (
                <li key={v.version} className="model-row">
                  <div className="model-row-main">
                    <span className="num model-row-name">{v.version}</span>
                    <span className="muted small">
                      {own(KIND_LABELS, v.kind) ?? v.kind}
                      {v.createdMs != null && <> · <Time ms={v.createdMs} /></>}
                      {v.kind !== "base" && <> · 新增标注 {v.newLabels} 条</>}
                    </span>
                    <span className="spacer" />
                    <button type="button" className="button compact" disabled={busy || target?.phase === "confirming"}
                      onClick={() => onAsk(v.version)}>
                      {target?.phase === "pending" ? `正在${verb}…` : `${verb} ${v.version}`}
                    </button>
                  </div>
                  {target?.phase === "confirming" && (
                    <RollbackConfirm target={v.version} current={versions.current} older={older} verb={verb}
                      onCancel={onCancel} onConfirm={() => onConfirm(v.version)} />
                  )}
                  {target?.phase === "pending" && (
                    <p className="small model-status" role="status">正在{verb} {v.version}，完成前仍按 {versions.current} 决策。</p>
                  )}
                  {target?.phase === "failed" && (
                    <div className="error-line" role="alert">
                      {verb} {v.version} 没有成功，仍在用 {versions.current}：{target.error}
                      <button type="button" className="button compact" onClick={() => onAsk(v.version)}>再试一次</button>
                    </div>
                  )}
                </li>
              );
            })}
          </ul>
        </div>
      )}
      {rollback.phase === "done" && versions.current === rollback.target && (
        <p className="small model-status ok" role="status">已切换到 {rollback.target}，之后的决策用这个版本。</p>
      )}
    </div>
  );
}

function RollbackConfirm({ target, current, older, verb, onCancel, onConfirm }: {
  target: string; current: string | null; older: boolean; verb: string; onCancel: () => void; onConfirm: () => void;
}) {
  const id = `rollback-${target.replace(/[^a-z0-9]/gi, "-")}`;
  return (
    <div className="model-confirm" role="alertdialog" aria-labelledby={`${id}-title`} aria-describedby={`${id}-body`}
      onKeyDown={(e) => { if (e.key === "Escape") { e.stopPropagation(); onCancel(); } }}>
      <p className="model-confirm-title" id={`${id}-title`}>{verb} {target}？</p>
      <ul className="model-confirm-body" id={`${id}-body`}>
        {rollbackConsequences(target, current, older).map((line) => <li key={line}>{line}</li>)}
      </ul>
      <div className="button-row">
        <button type="button" className="button primary" onClick={onConfirm}>确认{verb} {target}</button>
        <button type="button" className="button" onClick={onCancel} autoFocus>取消</button>
      </div>
    </div>
  );
}

function CurrentDetails({ version }: { version: ModelVersion }) {
  return (
    <>
      <dl className="kv compact model-kv">
        <div className="kv-row"><dt>新增标注</dt><dd className="num">{version.newLabels} 条</dd></div>
      </dl>
      <h4>这一版的主要变化</h4>
      {version.changes.length ? (
        <ol className="model-changes">
          {version.changes.map((change) => <li key={`${change.context}-${change.action}`}>{change.zh}</li>)}
        </ol>
      ) : <p className="small muted model-empty">没有超过 0.05 个百分点的变化。</p>}
      {version.before && version.after && <ReplayTable before={version.before} after={version.after} />}
    </>
  );
}

function ReplayTable({ before, after }: { before: Replay; after: Replay }) {
  const rows: { label: string; hint: string; before: string; after: string; better: boolean | null }[] = [
    {
      label: "对数损失", hint: "越低越好", before: before.logLoss.toFixed(3), after: after.logLoss.toFixed(3),
      better: after.logLoss === before.logLoss ? null : after.logLoss < before.logLoss,
    },
    {
      label: "误打扰", hint: "该安静时提醒的次数", before: String(before.falseInterruptions), after: String(after.falseInterruptions),
      better: after.falseInterruptions === before.falseInterruptions ? null : after.falseInterruptions < before.falseInterruptions,
    },
    {
      label: "与标注一致", hint: "选中的动作和标注相同", before: `${before.agreements} / ${before.labels}`, after: `${after.agreements} / ${after.labels}`,
      better: after.agreements === before.agreements ? null : after.agreements > before.agreements,
    },
  ];
  return (
    <div className="model-replay">
      <h4>回放对比 <span className="muted">· 同一批 {after.labels} 条标注（其中安静 {after.silentLabels} 条）</span></h4>
      <table className="model-replay-table num">
        <thead><tr><th scope="col">指标</th><th scope="col">更新前</th><th scope="col">更新后</th></tr></thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.label}>
              <th scope="row">{row.label} <span className="muted small">{row.hint}</span></th>
              <td>{row.before}</td>
              <td className={row.better === true ? "replay-better" : row.better === false ? "replay-worse" : undefined}>
                {row.after}{row.better === true ? <span className="sr-only">（变好）</span> : row.better === false ? <span className="sr-only">（变差）</span> : null}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/* Probability chart: base and personalized side by side on one 0–100% scale. */

const TICKS = [0, 0.25, 0.5, 0.75, 1];

export function ProbabilityChart({
  rows, personalization, modelVersion, contributions = null, contributionsLoading = false, rule = null, finalLabel = null,
}: {
  rows: ProbabilityRow[]; personalization: Personalization | null; modelVersion: string | null;
  /** Per-action corrections from the decision detail; the rise / fall column comes from `rows[].deltaPp`. */
  contributions?: Contributions | null;
  contributionsLoading?: boolean;
  /** How a run-time limit changed the model's pick, shown under the chart with the final decision's name. */
  rule?: RuleEffect | null;
  finalLabel?: string | null;
}) {
  const personal = Object.fromEntries(rows.map((r) => [r.action, r.personal ?? undefined]));
  const base = Object.fromEntries(rows.map((r) => [r.action, r.base ?? undefined]));
  const hasPersonal = rows.some((r) => r.personal !== null);
  const same = rows.every((r) => r.base === r.personal);
  const twoSeries = hasPersonal && !same;
  const chosen = topAction(hasPersonal ? personal : base);
  const shifts = shiftsOf(rows);
  const hasCorrections = rows.some(({ action }) => contributions?.[action]?.corrections.length);
  return (
    <div className="prob-chart">
      {twoSeries ? (
        <div className="prob-legend" aria-hidden>
          <span><i className="prob-key base" />底座</span>
          <span><i className="prob-key personal" />个人化后{modelVersion ? `（${modelVersion}）` : ""}</span>
        </div>
      ) : (
        <p className="small muted prob-note">{personalization ? "个人修正没有改变概率。" : "这条决策只用了底座，没有个人修正。"}</p>
      )}
      <div className="prob-grid" role="table" aria-label="五个动作的概率">
        <div className="prob-row prob-head" role="row">
          <span role="columnheader">动作</span>
          <span role="columnheader" className="prob-axis" aria-hidden>
            {TICKS.map((t) => <span key={t} style={{ left: `${t * 100}%` }}>{t * 100}%</span>)}
          </span>
          <span role="columnheader" className="prob-values-head">{twoSeries ? "底座 → 个人化" : "概率"}</span>
        </div>
        {rows.map((row) => {
          const shift = shifts.find((s) => s.action === row.action);
          return (
            <div key={row.action} className={`prob-row${row.action === chosen ? " chosen" : ""}`} role="row"
              title={`${actionName(row.action)}：底座 ${percent(row.base)}${twoSeries ? `，个人化后 ${percent(row.personal)}` : ""}`}>
              <span role="rowheader" className="prob-label">
                {actionName(row.action)}{row.action === chosen && <span className="prob-chosen">选中</span>}
              </span>
              <span role="cell" className="prob-bars">
                {TICKS.slice(1, -1).map((t) => <i key={t} className="prob-grid-line" style={{ left: `${t * 100}%` }} />)}
                <span className="prob-bar base" style={{ width: `${(row.base ?? 0) * 100}%` }} />
                {twoSeries && <span className="prob-bar personal" style={{ width: `${(row.personal ?? 0) * 100}%` }} />}
              </span>
              <span role="cell" className="prob-values num">
                {twoSeries ? <>
                  {percent(row.base)} → <strong>{percent(row.personal)}</strong>
                  <span className={`prob-shift${shift ? ` ${shift.direction}` : ""}`}>
                    {shift ? <><ShiftArrow up={shift.direction === "up"} />{signed(shift.deltaPp)}</>
                      : row.deltaPp !== null ? signed(row.deltaPp) : "—"}
                  </span>
                </> : <strong>{percent(row.base ?? row.personal)}</strong>}
              </span>
            </div>
          );
        })}
      </div>
      {rule?.kind === "rewrote" && finalLabel && (
        <p className="small prob-rule" role="note">
          模型选的是「{actionName(rule.modelAction)}」，决定被运行限制改为「{finalLabel}」
          {rule.rule && <span className="muted" title={`规则 ${rule.rule}`}>（{ruleText(rule.rule)}）</span>}。上面的概率仍是模型的输出。
        </p>
      )}
      {(twoSeries || hasCorrections) && <Corrections rows={rows} personalization={personalization} contributions={contributions}
        loading={contributionsLoading} />}
    </div>
  );
}

function ShiftArrow({ up }: { up: boolean }) {
  return (
    <svg className="prob-arrow" width="9" height="9" viewBox="0 0 10 10" aria-hidden>
      <path d={up ? "M5 1.5 L9 7.5 H1 Z" : "M5 8.5 L9 2.5 H1 Z"} fill="currentColor" />
    </svg>
  );
}

/**
 * 「起作用的修正」: per action, how far the personal model moved it (percentage points, from the service's
 * `delta_pp`), and, opened, every context's correction behind it. Those are logit (score) corrections: they explain
 * the direction and relative weight, not percentage points, so they stay the secondary number.
 */
function Corrections({ rows, personalization, contributions, loading }: {
  rows: ProbabilityRow[]; personalization: Personalization | null; contributions: Contributions | null; loading: boolean;
}) {
  const contexts = personalization?.features.filter((f) => own(CONTEXT_LABELS, f)) ?? [];
  const affected = rows.filter(({ action, deltaPp }) => (deltaPp !== null && deltaPp !== 0) || contributions?.[action]?.corrections.length)
    .sort((a, b) => Math.abs(b.deltaPp ?? 0) - Math.abs(a.deltaPp ?? 0));
  return (
    <div className="prob-corrections">
      <h4>起作用的修正</h4>
      {contributions ? <>
        <p className="small muted prob-units">每个动作的主数字是概率变化（百分点）；展开后是各情境对这个动作的分数修正（logit），只说明方向和相对大小，不能换算成百分点相加。</p>
        {affected.length ? (
          <ul className="contrib-list">
            {affected.map((row, index) => {
              const item = contributions[row.action];
              const delta = row.deltaPp ?? 0;
              return (
                <li key={row.action}>
                  <details className="contrib" open={index === 0}>
                    <summary>
                      <ChevronIcon />
                      <span><strong>{actionName(row.action)}</strong>{delta === 0 ? "变化" : delta > 0 ? "被抬高" : "被压低"}
                        <span className="num contrib-pp"> {Math.abs(delta).toFixed(1)} </span>个百分点</span>
                      <span className="muted num contrib-from">{percent(row.base)} → {percent(row.personal)}</span>
                      <span className="muted small contrib-count">{item?.corrections.length ? `${item.corrections.length} 条情境` : "无逐项修正"}</span>
                    </summary>
                    {item && item.corrections.length > 0 && <ContextList action={row.action} contribution={item} />}
                  </details>
                </li>
              );
            })}
          </ul>
        ) : <p className="small muted">各动作的概率没有变化。</p>}
      </> : loading ? <p className="small muted">正在读取每个动作的修正…</p> : <>
        <p className="small muted">这条记录没有逐项修正（较早的记录无法补算），下面只列当时的情境。</p>
        {personalization && personalization.marginChanges.length > 0 && (
          <p className="small muted prob-context">
            对模型所选动作的分数修正（logit）：
            {personalization.marginChanges.map((m, i) => (
              <Fragment key={m.context}>{i > 0 && "，"}{contextName(m.context)} <span className="num">{signed(m.value, 2)}</span></Fragment>
            ))}
          </p>
        )}
      </>}
      {contexts.length > 0 && (
        <p className="small prob-context">当时的情境：{contexts.map((f) => own(CONTEXT_LABELS, f)).join("、")}</p>
      )}
    </div>
  );
}

function ContextList({ action, contribution }: { action: string; contribution: { corrections: { context: string; deltaLogit: number }[] } }) {
  const total = contribution.corrections.reduce((sum, c) => sum + c.deltaLogit, 0);
  return (
    <table className="contrib-table">
      <caption className="sr-only">{actionName(action)}的各情境分数修正（logit）</caption>
      <tbody>
        {contribution.corrections.map((c) => (
          <tr key={c.context}>
            <th scope="row" title={c.context}>{contextName(c.context)}</th>
            <td className="contrib-dir">{c.deltaLogit > 0 ? "推高" : c.deltaLogit < 0 ? "压低" : "不变"}</td>
            <td className="num contrib-logit">{signed(c.deltaLogit, 2)} <span className="muted">logit</span></td>
          </tr>
        ))}
      </tbody>
      {contribution.corrections.length > 1 && (
        <tfoot>
          <tr><th scope="row">合计</th><td /><td className="num contrib-logit">{signed(total, 2)} <span className="muted">logit</span></td></tr>
        </tfoot>
      )}
    </table>
  );
}

function ChevronIcon() {
  return (
    <svg className="contrib-chevron" width="10" height="10" viewBox="0 0 10 10" aria-hidden>
      <path d="M3.5 2 L7 5 L3.5 8" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

/** Historical lists and SSE may carry null; a detail request can still recover the explanation. */
const details = new Map<string, unknown>();

function useContributions(decision: Record<string, unknown>): { value: unknown; loading: boolean } {
  const id = typeof decision.decision_id === "string" ? decision.decision_id : null;
  const inline = decision.contributions;
  const needsDetail = inline == null;
  const [, setVersion] = useState(0);
  useEffect(() => {
    if (!needsDetail || !id || details.has(id)) return;
    const controller = new AbortController();
    api.decisionDetail(id, controller.signal).then((raw) => {
      details.set(id, raw && typeof raw === "object" ? (raw as Record<string, unknown>).contributions ?? null : null);
      setVersion((n) => n + 1);
    }).catch(() => {
      if (controller.signal.aborted) return;
      details.set(id, null);
      setVersion((n) => n + 1);
    });
    return () => controller.abort();
  }, [id, needsDetail]);
  if (!needsDetail) return { value: inline, loading: false };
  if (!id) return { value: null, loading: false };
  return details.has(id) ? { value: details.get(id), loading: false } : { value: null, loading: true };
}

/** The detail's probability block for a decision that carries base / personalized probabilities. */
export function PersonalProbabilities({ rows, decision }: { rows: ProbabilityRow[]; decision: Record<string, unknown> }) {
  const { value, loading } = useContributions(decision);
  const contributions = readContributions(value);
  const shown = contributions && decision.contributions == null ? probabilityRows({ ...decision, contributions: value }) ?? rows : rows;
  const action = typeof decision.action === "string" ? decision.action : null;
  const variant = typeof decision.variant === "string" ? decision.variant : null;
  const personal = readProbabilities(decision.personalized_probabilities) ?? readProbabilities(decision.base_probabilities);
  const rule = [decision.rule, decision.hard_rule].find((r): r is string => typeof r === "string" && r !== "") ?? null;
  const modelAction = typeof decision.model_action === "string" && (MODEL_ACTIONS as readonly string[]).includes(decision.model_action)
    ? decision.model_action : null;
  // The model's own pick is `model_action` when the service sent it, else the top probability.
  const effect = action
    ? modelAction
      ? (modelAction !== modelActionOf(action, variant) ? { kind: "rewrote" as const, rule, modelAction: modelAction as ProbabilityRow["action"] } : null)
      : ruleEffect(personal, action, variant, rule)
    : null;
  return (
    <ProbabilityChart rows={shown} personalization={readPersonalization(decision.personalization)}
      modelVersion={typeof decision.model_version === "string" ? decision.model_version : null}
      contributions={contributions} contributionsLoading={loading && !contributions}
      rule={effect} finalLabel={action ? actionLabel(action, variant) : null} />
  );
}

/** 「被规则直接决定：…」; a rule code the panel does not know reads just 「被规则直接决定」. */
export function ruleDecidedText(rule: string | null): string {
  const words = rule ? ruleText(rule) : null;
  return words && words !== ruleText("") ? `被规则直接决定：${words}` : "被规则直接决定";
}

/** A model decision that a hard rule settled before inference: no probabilities to draw. */
export function RuleDecided({ rule }: { rule: string }) {
  return (
    <p className="prob-rule-decided">
      <span title={`规则 ${rule}`}>{ruleDecidedText(rule)}</span>。模型没有推理，所以没有概率。
    </p>
  );
}

/* Same-situation comparison */

const comparisons = new Map<string, Comparison>();

export function compareError(err: unknown): string {
  if (err instanceof ApiError && err.status === 409) return `这条决策没法按别的版本重算：${err.detail}`;
  if (err instanceof ApiError && err.status === 404) return `服务找不到这条决策或这个版本：${err.detail}`;
  return describe(err);
}

export function CompareBlock({ decision }: { decision: Record<string, unknown> }) {
  const { versions, error: versionsError } = useModelVersions();
  const id = typeof decision.decision_id === "string" ? decision.decision_id : null;
  const names = versions?.versions.map((v) => v.version) ?? [];
  const [pair, setPair] = useState<[string, string] | null>(null);
  const fallback = defaultPair(names, decision.model_version);
  const chosen = pair && names.includes(pair[0]) && names.includes(pair[1]) ? pair : fallback;
  const key = id && chosen ? `${id}|${chosen[0]}|${chosen[1]}` : null;
  const [result, setResult] = useState<Comparison | null>(key ? comparisons.get(key) ?? null : null);
  const [failure, setFailure] = useState<{ key: string; error: string } | null>(null);
  const [attempt, setAttempt] = useState(0);
  const latest = useRef(key);
  latest.current = key;
  useEffect(() => {
    if (!key || !id || !chosen) return;
    const hit = comparisons.get(key);
    if (hit) {
      setResult(hit);
      return;
    }
    const controller = new AbortController();
    api.compareDecision(id, chosen[0], chosen[1], controller.signal).then((raw) => {
      if (controller.signal.aborted || latest.current !== key) return;
      const value = adaptComparison(raw, { decisionId: id, pair: chosen });
      if (!value) throw new Error("服务返回的对照格式不对");
      comparisons.set(key, value);
      setResult(value);
    }).catch((err) => {
      if (controller.signal.aborted || latest.current !== key) return;
      setFailure({ key, error: compareError(err) });
    });
    return () => controller.abort();
  }, [key, attempt]);

  if (!id) return null;
  if (!versions) {
    return versionsError ? <div className="detail-block"><h4>同一情境对照</h4><ErrorLine>读取版本列表失败：{versionsError}</ErrorLine></div> : null;
  }
  if (!chosen) return null;
  const pick = (side: 0 | 1, value: string) => {
    setFailure(null);
    setPair(side === 0 ? [value, chosen[1]] : [chosen[0], value]);
  };
  const shown = result && result.left.version === chosen[0] && result.right.version === chosen[1] ? result : null;
  const error = failure?.key === key ? failure.error : null;
  const loading = !shown && !error;
  return (
    <div className="detail-block compare-block">
      <h4>同一情境对照</h4>
      <CompareView names={names} current={versions.current} pair={chosen} comparison={shown} stale={!shown ? result : null}
        loading={loading} error={error} onPick={pick} onRetry={() => { setFailure(null); setAttempt((n) => n + 1); }} />
    </div>
  );
}

/**
 * Two versions side by side for the same decision. Fixed row heights and column widths: switching versions only
 * changes numbers and bar lengths in place. While a new pair loads the previous one stays, marked as being replaced.
 */
export function CompareView({ names, current, pair, comparison, stale = null, loading = false, error = null, onPick, onRetry }: {
  names: string[];
  current: string | null;
  pair: [string, string];
  comparison: Comparison | null;
  stale?: Comparison | null;
  loading?: boolean;
  error?: string | null;
  onPick: (side: 0 | 1, version: string) => void;
  onRetry?: () => void;
}) {
  const previous = loading && !comparison ? stale : null;
  const shown = comparison ?? previous;
  const differs = shown ? !shown.same : null;
  const status: ReactNode = error
    ? <span className="compare-error" role="alert">{error}{onRetry && <> <button type="button" className="button compact" onClick={onRetry}>重试</button></>}</span>
    : loading ? <span className="muted">正在按 {pair[0]} 和 {pair[1]} 重算…</span>
      : comparison ? (comparison.same
        ? <span className="compare-verdict same">两个版本的决定相同</span>
        : <span className="compare-verdict differs"><DiffIcon />两个版本的决定不同</span>)
        : null;
  const option = (name: string) => (
    <option key={name} value={name}>{name}{name === names[0] ? "（底座）" : ""}{name === current ? " · 当前" : ""}</option>
  );
  return (
    <div className={`compare${differs ? " differs" : ""}${previous ? " stale" : ""}`} aria-busy={loading || undefined}>
      <div className="compare-grid">
        <span className="compare-corner" />
        {([0, 1] as const).map((side) => (
          <label key={side} className="compare-pick">
            <span className="sr-only">{side === 0 ? "左侧版本" : "右侧版本"}</span>
            <select value={pair[side]} onChange={(e) => onPick(side, e.target.value)}>{names.map(option)}</select>
          </label>
        ))}
        <span className="compare-rowhead">决定</span>
        {shown ? [shown.left, shown.right].map((side, i) => (
          <DecisionCell key={i} side={side} differs={!shown.same} previous={previous !== null} />
        )) : <><span className="compare-decision placeholder">—</span><span className="compare-decision placeholder">—</span></>}
        {MODEL_ACTIONS.map((action) => (
          <Fragment key={action}>
            <span className="compare-rowhead">{actionName(action)}</span>
            {[shown?.left, shown?.right].map((side, i) => {
              const p = side?.probabilities?.[action] ?? null;
              const top = side ? topAction(side.probabilities) === action : false;
              return (
                <span key={i} className={`compare-cell${top ? " top" : ""}`}>
                  <span className="compare-track"><span className="compare-fill" style={{ width: `${(p ?? 0) * 100}%` }} /></span>
                  <span className="compare-value num">{percent(p)}</span>
                </span>
              );
            })}
          </Fragment>
        ))}
      </div>
      <div className="compare-status" aria-live="polite">{status}</div>
    </div>
  );
}

/**
 * The line under a side's decision: before inference a hard rule decided it (no probabilities); after inference a
 * run-time limit may have changed the model's pick (probabilities kept); otherwise the rule's words, if any.
 */
export function sideNote(side: CompareSide): string | null {
  const effect = ruleEffect(side.probabilities, side.action, side.variant, side.rule);
  if (effect.kind === "before") return ruleDecidedText(effect.rule);
  if (effect.kind === "rewrote") {
    return `模型选「${actionName(effect.modelAction)}」，决定被运行限制改为「${actionLabel(side.action, side.variant)}」`
      + (effect.rule ? `：${ruleText(effect.rule)}` : "");
  }
  if (effect.kind === "noted") return ruleText(effect.rule);
  return null;
}

function DecisionCell({ side, differs, previous }: { side: CompareSide; differs: boolean; previous: boolean }) {
  // While waiting, the old value names its version; otherwise how a rule shaped it, in words (code on hover).
  const note = previous ? null : sideNote(side);
  const subtitle = previous ? side.version : note;
  const title = !previous && side.rule ? `${note ?? ""}（规则 ${side.rule}）` : note ?? undefined;
  return (
    <span className={`compare-decision${differs ? " differs" : ""}`}>
      <span className="compare-action">{actionLabel(side.action, side.variant)}</span>
      {subtitle && <span className="compare-rule small muted" title={title}>{subtitle}</span>}
    </span>
  );
}

function DiffIcon() {
  return (
    <svg width="14" height="14" viewBox="0 0 16 16" aria-hidden className="compare-diff-icon">
      <circle cx="8" cy="8" r="7" fill="none" stroke="currentColor" strokeWidth="1.6" />
      <path d="M5 6.5h6M5 9.5h6M10 4l-4 8" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" fill="none" />
    </svg>
  );
}
