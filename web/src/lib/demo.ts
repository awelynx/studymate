import { own } from "./lookup";

/**
 * The service's configuration profile (GET /health `config_profile`, and `config_profile` on decisions, sessions and
 * summaries). `standard` is normal and shows nothing; `demo` shortens timings so a recording fits in a few minutes and is
 * marked 「演示参数」. Anything other than the string "demo" (absent on older records, older SSE events) reads as
 * standard, as the contract says.
 */
export function isDemoProfile(profile: unknown): boolean {
  return profile === "demo";
}

export interface ConfigDifference {
  key: string;
  standard: number;
  demo: number;
}

/** `config_differences` from /health; malformed rows are dropped rather than shown as raw values. */
export function adaptDifferences(value: unknown): ConfigDifference[] {
  if (!Array.isArray(value)) return [];
  return value.filter((row): row is ConfigDifference => {
    if (!row || typeof row !== "object") return false;
    const { key, standard, demo } = row as Record<string, unknown>;
    return typeof key === "string" && key !== "" && isNumber(standard) && isNumber(demo);
  }).map(({ key, standard, demo }) => ({ key, standard, demo }));
}

function isNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

/** Readable names for the keys of the sample demo configuration; other keys show only their dotted name. */
const DIFFERENCE_LABELS: Record<string, string> = {
  "agent.policy.cooldown_seconds": "拒绝后的冷却",
  "agent.policy.repeated_rejection_cooldown_seconds": "本段两次及以上拒绝后的冷却",
  "agent.policy.spacing_seconds": "两次建议的最短间隔",
  "agent.policy.max_suggestions": "每段会话的建议上限",
  "agent.probes.count": "每段会话的探针数",
  "agent.state.auto_away_rest_seconds": "离座多久算休息",
  "consolidation_min_minutes": "生成小结所需的最短学习时长",
};

export function differenceLabel(key: string): string | null {
  return own(DIFFERENCE_LABELS, key) ?? null;
}

/** Seconds and minutes by the key's suffix (whole minutes read as minutes); counts as plain numbers. */
export function differenceValue(key: string, value: number): string {
  if (key.endsWith("_seconds")) return value >= 60 && value % 60 === 0 ? `${value / 60} 分钟` : `${value} 秒`;
  if (key.endsWith("_minutes")) return `${value} 分钟`;
  return String(value);
}

export interface DemoFlag {
  differences: ConfigDifference[];
}

/** The status bar's 「演示参数」, or null for the standard profile (and for a service that does not report one). */
export function demoFlag(health: { config_profile?: unknown; config_differences?: unknown } | null | undefined): DemoFlag | null {
  if (!health || !isDemoProfile(health.config_profile)) return null;
  return { differences: adaptDifferences(health.config_differences) };
}

export const DEMO_TEXT = "演示参数";
export const DEMO_RECORD_TITLE = "按演示参数运行：提醒间隔、冷却等比标准配置短，不代表日常使用";

export function demoLead(differences: ConfigDifference[]): string {
  const rows = new Map(differences.map((row) => [row.key, row]));
  const shorter = (key: string) => {
    const row = rows.get(key);
    return row !== undefined && row.demo < row.standard;
  };
  const timings = [];
  if (shorter("agent.policy.spacing_seconds")) timings.push("提醒间隔");
  if (shorter("agent.policy.cooldown_seconds") || shorter("agent.policy.repeated_rejection_cooldown_seconds")) timings.push("冷却");
  if (shorter("agent.state.auto_away_rest_seconds")) timings.push("离座判定");

  const changes = [];
  if (timings.length > 0) {
    const timingNames = timings.length === 1 ? timings[0] : timings.slice(0, -1).join("、") + "和" + timings.at(-1);
    changes.push(`${timingNames}缩短`);
  }
  const limit = rows.get("agent.policy.max_suggestions");
  if (limit && limit.demo !== limit.standard) {
    const direction = limit.demo > limit.standard ? "放宽" : "收紧";
    changes.push(`每段建议上限从 ${limit.standard} ${direction}到 ${limit.demo}`);
  }
  const probes = rows.get("agent.probes.count");
  if (probes && probes.demo !== probes.standard) {
    changes.push(probes.demo === 0 ? "探针关闭" : `每段探针数从 ${probes.standard} 调整到 ${probes.demo}`);
  }
  const summary = changes.length > 0 ? `：${changes.join("，")}` : "";
  return `服务按演示配置运行${summary}，便于几分钟内走完一轮。期间的会话和决策带「${DEMO_TEXT}」标记，不计入习惯时长和接受率。`;
}
