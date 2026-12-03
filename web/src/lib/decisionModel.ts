import { own } from "./lookup";
import { CLASS_LABELS } from "./labels";

/**
 * The personal decision model: GET /decision-model/versions, POST /decision-model/rollback,
 * GET /decisions/{id}/compare and the base / personalized probabilities on a decision.
 * Everything from the wire is read through the adapters below; anything malformed reads as missing.
 */

/** The five model actions, in the service's order (decision_model.ACTIONS). */
export const MODEL_ACTIONS = ["silent", "ventilate", "short_rest", "wrapup", "selfcheck"] as const;
export type ModelAction = (typeof MODEL_ACTIONS)[number];

export const KIND_LABELS: Record<string, string> = { base: "底座", linear: "线性修正", tree: "树修正" };

/** Context names from personal_adapter.FEATURE_TEXT, Chinese side. */
export const CONTEXT_LABELS: Record<string, string> = {
  bias: "总体", early: "早于惯常时长", near: "接近惯常时长", over: "超过惯常时长",
  co2_normal: "CO₂ 正常", co2_high: "CO₂ 偏高", co2_rising: "CO₂ 上升",
  energy_low: "精力低", energy_normal: "精力正常", energy_unknown: "未报告精力",
  focus: "专注模式", buddy: "陪伴模式", tired: "疲惫表情", not_tired: "其他表情",
  morning: "上午", afternoon: "下午", evening: "晚上", residual_tree: "树修正合计",
  tree_bias: "树修正基线",
};

export const RETRAIN_REASON_LABELS: Record<string, string> = {
  replay_loss_not_improved: "最近五次整理的回放损失都没有下降",
  adapter_at_constraint: "最近五次整理的修正都顶到了幅度上限",
};

export const REJECTION_LABELS: Record<string, string> = {
  loss_increased: "回放损失上升",
  false_interruptions_increased: "误打扰变多",
  fit_failed: "拟合失败",
};

export interface Replay { logLoss: number; falseInterruptions: number; agreements: number; labels: number; silentLabels: number }
export interface Change { context: string; action: string; deltaPp: number; zh: string }
export interface ModelVersion {
  version: string;
  /** Integer order from the service (base 0, then increasing); null from services that predate it. */
  ordinal: number | null;
  kind: string;
  parent: string | null;
  createdMs: number | null;
  newLabels: number;
  changes: Change[];
  before: Replay | null;
  after: Replay | null;
}
export interface Candidate { kind: string; reasons: string[] }
export interface LastUpdate { createdMs: number; previous: string; current: string; newLabels: number; candidates: Candidate[] }
export interface ModelVersions {
  current: string | null;
  versions: ModelVersion[];
  lastUpdate: LastUpdate | null;
  /** `current_ordinal`; null from the rules backend and older services. */
  currentOrdinal: number | null;
}

const isObject = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);
const num = (value: unknown): number | null => (typeof value === "number" && Number.isFinite(value) ? value : null);
const ordinalOf = (value: unknown): number | null => {
  const n = num(value);
  return n !== null && Number.isInteger(n) && n >= 0 ? n : null;
};
const str = (value: unknown): string | null => (typeof value === "string" && value !== "" ? value : null);

export function readReplay(value: unknown): Replay | null {
  if (!isObject(value)) return null;
  const logLoss = num(value.log_loss);
  const falseInterruptions = num(value.false_interruptions);
  const agreements = num(value.agreements);
  const labels = num(value.labels);
  if (logLoss === null || falseInterruptions === null || agreements === null || labels === null) return null;
  return { logLoss, falseInterruptions, agreements, labels, silentLabels: num(value.silent_labels) ?? 0 };
}

function readChange(value: unknown): Change | null {
  if (!isObject(value)) return null;
  const context = str(value.context);
  const action = str(value.action);
  const deltaPp = num(value.delta_pp);
  if (!context || !action || deltaPp === null) return null;
  // The panel writes the sentence itself from the numbers; the service's `zh` / `en` are not shown.
  return { context, action, deltaPp, zh: changeSentence(context, action, deltaPp) };
}

/** The sentence for a change, from its numbers: 「CO₂ 上升时，建议通风的概率变化 −12.0 个百分点。」 */
export function changeSentence(context: string, action: string, deltaPp: number): string {
  const where = context === "bias" ? "总体上" : `${own(CONTEXT_LABELS, context) ?? context}时`;
  return `${where}，${actionName(action)}的概率变化 ${signed(deltaPp)} 个百分点。`;
}

export function readVersion(value: unknown): ModelVersion | null {
  if (!isObject(value)) return null;
  const version = str(value.version);
  if (!version) return null;
  const changes = Array.isArray(value.changes) ? value.changes.map(readChange).filter((c): c is Change => c !== null) : [];
  return {
    version, ordinal: ordinalOf(value.ordinal), kind: str(value.kind) ?? "base", parent: str(value.parent_version), createdMs: num(value.created_ms),
    newLabels: num(value.new_labels) ?? 0, changes: changes.slice(0, 3),
    before: readReplay(value.before), after: readReplay(value.after),
  };
}

function readLastUpdate(value: unknown): LastUpdate | null {
  if (!isObject(value)) return null;
  const createdMs = num(value.created_ms);
  const previous = str(value.previous_version);
  const current = str(value.current_version);
  if (createdMs === null || !previous || !current) return null;
  const candidates = isObject(value.candidates)
    ? Object.entries(value.candidates).map(([kind, item]) => ({
      kind,
      reasons: isObject(item) && Array.isArray(item.reasons) ? item.reasons.filter((r): r is string => typeof r === "string") : [],
    }))
    : [];
  return { createdMs, previous, current, newLabels: num(value.new_labels) ?? 0, candidates };
}

export function adaptVersions(value: unknown): ModelVersions | null {
  if (!isObject(value) || !Array.isArray(value.versions)) return null;
  return {
    current: str(value.current_version),
    versions: value.versions.map(readVersion).filter((v): v is ModelVersion => v !== null),
    lastUpdate: readLastUpdate(value.last_update),
    currentOrdinal: ordinalOf(value.current_ordinal),
  };
}

/** The version card shows the current version; null when the service has no version list (rules backend). */
export function currentVersion(versions: ModelVersions): ModelVersion | null {
  return versions.versions.find((v) => v.version === versions.current) ?? null;
}

/**
 * Whether `version` is older than `than` (「回滚」 rather than 「切换」), by the service's integer `ordinal`. Only when
 * either ordinal is missing (a service that predates it) does it fall back to the place in the list.
 */
export function isOlder(versions: ModelVersions, version: string, than: string | null): boolean {
  if (than === null) return false;
  const find = (name: string) => versions.versions.find((v) => v.version === name);
  const a = find(version)?.ordinal ?? null;
  const b = find(than)?.ordinal ?? (than === versions.current ? versions.currentOrdinal : null);
  if (a !== null && b !== null) return a < b;
  const names = versions.versions.map((v) => v.version);
  return names.indexOf(version) < names.indexOf(than);
}

/* decision_model_changed */

export type ModelChangeReason = "update" | "rollback" | "cli";
export interface ModelChange { version: string; ordinal: number; reason: ModelChangeReason; seq: number }

/** SSE `decision_model_changed` data; anything malformed reads as null. */
export function readModelChange(data: unknown, seq: number): ModelChange | null {
  if (!isObject(data)) return null;
  const version = str(data.version);
  const ordinal = ordinalOf(data.ordinal);
  const reason = data.reason;
  if (!version || ordinal === null || (reason !== "update" && reason !== "rollback" && reason !== "cli")) return null;
  return { version, ordinal, reason, seq };
}

/** Apply the active version from SSE while a refresh loads its full metadata. */
export function applyModelChange(versions: ModelVersions | null, change: ModelChange): ModelVersions {
  const previous = versions ?? { versions: [], lastUpdate: null };
  if (versions?.current === change.version && versions.currentOrdinal === change.ordinal) return versions;
  return { ...previous, current: change.version, currentOrdinal: change.ordinal };
}

/** The one-line notice for a change the panel did not start itself. */
export function modelChangeNotice(change: ModelChange): string {
  if (change.reason === "cli") return `命令行把决策模型切换到 ${change.version}，之后的决策用这个版本。`;
  if (change.reason === "update") return `会后整理生成并启用了新版本 ${change.version}。`;
  return `决策模型已切换到 ${change.version}，之后的决策用这个版本。`;
}

/** /health `base_retrain_suggested` and its reasons; anything else reads as not suggested. */
export function retrainOf(health: unknown): { suggested: boolean; reasons: string[] } {
  if (!isObject(health) || health.base_retrain_suggested !== true) return { suggested: false, reasons: [] };
  const reasons = Array.isArray(health.base_retrain_reasons)
    ? health.base_retrain_reasons.filter((r): r is string => typeof r === "string") : [];
  return { suggested: true, reasons };
}

/* Rollback: idle, then a confirmation naming the target, then the request, then done or failed. */
export type Rollback =
  | { phase: "idle" }
  | { phase: "confirming"; target: string }
  | { phase: "pending"; target: string }
  | { phase: "done"; target: string }
  | { phase: "failed"; target: string; error: string };

export function rollbackConsequences(target: string, current: string | null, older: boolean): string[] {
  return [
    `之后的每条决策立即改用 ${target}${target === "mvp" ? "（不带个人修正的底座）" : ""}，已经作出的决策不变。`,
    current ? `${current} 不会删除，仍在版本列表里，之后可以再切回来。` : "版本列表不变。",
    older
      ? `下一次有效会话整理时，新的修正从 ${target} 出发，和候选重新比较；${current ?? "当前版本"} 之后学到的改动不会自动带上。`
      : `下一次有效会话整理时，新的修正从 ${target} 出发，和候选重新比较。`,
  ];
}

/* Probabilities */

export type Probabilities = Partial<Record<ModelAction, number>>;

export function readProbabilities(value: unknown): Probabilities | null {
  if (!isObject(value)) return null;
  const out: Probabilities = {};
  for (const action of MODEL_ACTIONS) {
    const p = num(value[action]);
    if (p !== null) out[action] = p;
  }
  return Object.keys(out).length ? out : null;
}

export interface ProbabilityRow { action: ModelAction; base: number | null; personal: number | null; deltaPp: number | null }

/** A shift smaller than this (in percentage points) is not called out as a correction. */
export const SHIFT_FLOOR_PP = 0.5;

/**
 * One row per action for the side-by-side chart; null when the decision has neither probability object. The rise or
 * fall (`deltaPp`) is the service's `contributions[action].delta_pp`; the panel does not subtract the two
 * probabilities itself, so without contributions (lists, SSE, old records) it is null.
 */
export function probabilityRows(decision: Record<string, unknown>): ProbabilityRow[] | null {
  const base = readProbabilities(decision.base_probabilities);
  const personal = readProbabilities(decision.personalized_probabilities);
  if (!base && !personal) return null;
  const contributions = readContributions(decision.contributions);
  return MODEL_ACTIONS.map((action) => ({
    action, base: base?.[action] ?? null, personal: personal?.[action] ?? null,
    deltaPp: contributions?.[action]?.deltaPp ?? null,
  }));
}

/* Contributions: per action, the shift in percentage points and every context's logit correction behind it. */

export interface Correction { context: string; deltaLogit: number }
export interface ActionContribution { deltaPp: number; corrections: Correction[] }
export type Contributions = Partial<Record<ModelAction, ActionContribution>>;

/** `contributions` on a decision detail; null when missing or malformed. Corrections are sorted largest first. */
export function readContributions(value: unknown): Contributions | null {
  if (!isObject(value)) return null;
  const out: Contributions = {};
  for (const action of MODEL_ACTIONS) {
    const item = value[action];
    if (!isObject(item)) continue;
    const deltaPp = num(item.delta_pp);
    if (deltaPp === null) continue;
    const corrections = Array.isArray(item.corrections)
      ? item.corrections.flatMap((c): Correction[] => {
        if (!isObject(c)) return [];
        const context = str(c.context);
        const deltaLogit = num(c.delta_logit);
        return context && deltaLogit !== null ? [{ context, deltaLogit }] : [];
      }).sort((a, b) => Math.abs(b.deltaLogit) - Math.abs(a.deltaLogit))
      : [];
    out[action] = { deltaPp, corrections };
  }
  return Object.keys(out).length ? out : null;
}

/** A context name in words; `bias` is the action's own offset. Unknown codes are returned as they are. */
export function contextName(context: string): string {
  if (context === "bias") return "动作偏置";
  return own(CONTEXT_LABELS, context) ?? context;
}

/* Rules around the model */

/** The model action a final decision corresponds to: suggest_break carries it in the variant. */
export function modelActionOf(action: string, variant: string | null | undefined): string {
  if (action === "suggest_break" && variant) return variant;
  if (action === "suggest_wrapup") return "wrapup";
  return action;
}

/**
 * How a rule shaped a decision. `before`: a hard rule hit before inference, no model probabilities on either side.
 * `rewrote`: a run-time limit after inference changed the model's pick; the probabilities stay the model's.
 */
export type RuleEffect =
  | { kind: "none" }
  | { kind: "before"; rule: string | null }
  | { kind: "rewrote"; rule: string | null; modelAction: ModelAction }
  | { kind: "noted"; rule: string };

export function ruleEffect(
  probabilities: Probabilities | null, action: string, variant: string | null | undefined, rule: string | null,
): RuleEffect {
  if (!probabilities) return rule ? { kind: "before", rule } : { kind: "none" };
  const top = topAction(probabilities);
  if (top && top !== modelActionOf(action, variant)) return { kind: "rewrote", rule, modelAction: top };
  return rule ? { kind: "noted", rule } : { kind: "none" };
}

export interface Shift { action: ModelAction; deltaPp: number; direction: "up" | "down" }

/** Actions the personal correction moved by at least SHIFT_FLOOR_PP, largest first. */
export function shiftsOf(rows: ProbabilityRow[]): Shift[] {
  return rows
    .filter((row): row is ProbabilityRow & { deltaPp: number } => row.deltaPp !== null && Math.abs(row.deltaPp) >= SHIFT_FLOOR_PP)
    .sort((a, b) => Math.abs(b.deltaPp) - Math.abs(a.deltaPp))
    .map((row) => ({ action: row.action, deltaPp: row.deltaPp, direction: row.deltaPp > 0 ? "up" : "down" }));
}

export interface Personalization { kind: string; features: string[]; marginChanges: { context: string; value: number }[] }

export function readPersonalization(value: unknown): Personalization | null {
  if (!isObject(value)) return null;
  const kind = str(value.kind);
  if (!kind) return null;
  const features = Array.isArray(value.features) ? value.features.filter((f): f is string => typeof f === "string") : [];
  const marginChanges = isObject(value.margin_changes)
    ? Object.entries(value.margin_changes)
      .map(([context, v]) => ({ context, value: num(v) }))
      .filter((m): m is { context: string; value: number } => m.value !== null)
      .sort((a, b) => Math.abs(b.value) - Math.abs(a.value))
    : [];
  return { kind, features, marginChanges };
}

/** The action a probability object picks (highest probability); null when empty. */
export function topAction(probabilities: Probabilities | null): ModelAction | null {
  if (!probabilities) return null;
  let best: ModelAction | null = null;
  for (const action of MODEL_ACTIONS) {
    const p = probabilities[action];
    if (p !== undefined && (best === null || p > (probabilities[best] ?? -1))) best = action;
  }
  return best;
}

/* Compare */

export interface CompareSide {
  version: string;
  action: string;
  variant: string | null;
  rule: string | null;
  probabilities: Probabilities | null;
}
export interface Comparison { decisionId: string; left: CompareSide; right: CompareSide; same: boolean }

function readSide(value: unknown): CompareSide | null {
  if (!isObject(value)) return null;
  const version = str(value.version);
  const action = str(value.action);
  if (!version || !action) return null;
  return {
    version, action, variant: str(value.variant), rule: str(value.rule),
    probabilities: readProbabilities(value.personalized_probabilities) ?? readProbabilities(value.base_probabilities),
  };
}

export function adaptComparison(
  value: unknown, expected?: { decisionId: string; pair: readonly [string, string] },
): Comparison | null {
  if (!isObject(value)) return null;
  const left = readSide(value.left);
  const right = readSide(value.right);
  const decisionId = str(value.decision_id);
  if (!left || !right || !decisionId) return null;
  if (expected && (decisionId !== expected.decisionId || left.version !== expected.pair[0] || right.version !== expected.pair[1])) {
    return null;
  }
  return { decisionId, left, right, same: left.action === right.action && left.variant === right.variant };
}

/** Default pair for 「同一情境对照」: the base on the left, the version the decision used (or the newest) on the right. */
export function defaultPair(versionNames: string[], decisionVersion: unknown): [string, string] | null {
  if (versionNames.length < 2) return null;
  const left = versionNames[0];
  const used = typeof decisionVersion === "string" && versionNames.includes(decisionVersion) && decisionVersion !== left
    ? decisionVersion : versionNames[versionNames.length - 1];
  return [left, used];
}

/* Text */

export function actionName(action: string): string {
  return own(CLASS_LABELS, action) ?? action;
}

export function signed(value: number, digits = 1): string {
  const fixed = Math.abs(value).toFixed(digits);
  if (Number(fixed) === 0) return (0).toFixed(digits);
  return `${value > 0 ? "+" : "−"}${fixed}`;
}

export function percent(value: number | null): string {
  return value === null ? "—" : `${(value * 100).toFixed(1)}%`;
}
