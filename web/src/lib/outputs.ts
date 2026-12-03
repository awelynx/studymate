import { own } from "./lookup";
import { FOCUS_NOTE } from "./interactionMode";

/**
 * Which channels a reminder meant to use, which the service sent to the board and which it left out:
 * `planned_outputs`, `delivered_outputs` and `suppressed_outputs` on decision records and on each action
 * (docs/dashboard-service-contract.md, 「决策和反馈」 and 「动作与回执」). Records from before the fields, and decisions that
 * never reached the action flow, return empty arrays: that is 「no breakdown」, not 「nothing planned」.
 */
export interface Suppressed { kind: string; reason: string }
export interface OutputAudit { planned: string[]; delivered: string[]; suppressed: Suppressed[] }

export const OUTPUT_LABELS: Record<string, string> = { display: "屏幕", gesture: "举手", sound: "提示音", voice: "语音" };
/** What a channel carries, for the longer explanation. */
export const OUTPUT_HINTS: Record<string, string> = { display: "文字和表情" };
export const SUPPRESS_REASONS: Record<string, string> = {
  interaction_mode_focus: FOCUS_NOTE,
  voice_disabled: "语音播报关闭",
  voice_cache_missing: "这句语音没有缓存",
  not_initialized: "主板上这个输出没有初始化",
  board_unconfigured: "服务没有配置主板",
  board_offline: "主板离线",
  timeout: "下发前已超时",
  interrupted: "服务停止，没有下发",
  no_planned_outputs: "动作组没有配置任何通道",
};
const ORDER = ["display", "gesture", "sound", "voice"];

const rank = (kind: string) => {
  const index = ORDER.indexOf(kind);
  return index === -1 ? ORDER.length : index;
};
const byChannel = (a: string, b: string) => rank(a) - rank(b) || a.localeCompare(b);

function channels(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return [...new Set(value.filter((item): item is string => typeof item === "string" && item !== ""))].sort(byChannel);
}

function suppressedList(value: unknown): Suppressed[] {
  if (!Array.isArray(value)) return [];
  const seen = new Set<string>();
  const out: Suppressed[] = [];
  for (const item of value) {
    if (!item || typeof item !== "object") continue;
    const { kind, reason } = item as Record<string, unknown>;
    if (typeof kind !== "string" || !kind) continue;
    const entry = { kind, reason: typeof reason === "string" ? reason : "" };
    const key = `${entry.kind}\u0000${entry.reason}`;
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(entry);
  }
  return out.sort((a, b) => byChannel(a.kind, b.kind) || a.reason.localeCompare(b.reason));
}

/** The three fields of a decision or action; null when all are empty or missing (older records). */
export function outputAuditOf(record: Record<string, unknown> | null | undefined): OutputAudit | null {
  if (!record) return null;
  const audit = {
    planned: channels(record.planned_outputs),
    delivered: channels(record.delivered_outputs),
    suppressed: suppressedList(record.suppressed_outputs),
  };
  return audit.planned.length || audit.delivered.length || audit.suppressed.length ? audit : null;
}

/**
 * One audit for the actions of a group. Every action carries its group's fields, but a stream copy is a snapshot
 * from when it was published (later channels may only show in newer copies), so the union is the group's state.
 */
export function mergeAudits(audits: (OutputAudit | null)[]): OutputAudit | null {
  const present = audits.filter((audit): audit is OutputAudit => audit !== null);
  if (!present.length) return null;
  return {
    planned: channels(present.flatMap((audit) => audit.planned)),
    delivered: channels(present.flatMap((audit) => audit.delivered)),
    suppressed: suppressedList(present.flatMap((audit) => audit.suppressed)),
  };
}

export const outputLabel = (kind: string) => own(OUTPUT_LABELS, kind) ?? kind;
/** Readable reason; codes the panel does not know read 「其他原因」 (the code goes in hover / screen-reader text). */
export const reasonLabel = (reason: string) => (reason ? own(SUPPRESS_REASONS, reason) : undefined) ?? "其他原因";
export const knownReason = (reason: string) => reason !== "" && own(SUPPRESS_REASONS, reason) !== undefined;

/** Omitted channels that share a reason, in channel order of their first channel. */
export interface SuppressedGroup { reason: string; kinds: string[]; label: string; known: boolean }

export function groupSuppressed(items: Suppressed[]): SuppressedGroup[] {
  const groups = new Map<string, SuppressedGroup>();
  for (const item of items) {
    const group = groups.get(item.reason);
    if (group) {
      if (!group.kinds.includes(item.kind)) group.kinds.push(item.kind);
    } else {
      groups.set(item.reason, { reason: item.reason, kinds: [item.kind], label: reasonLabel(item.reason), known: knownReason(item.reason) });
    }
  }
  return [...groups.values()];
}

export const channelsText = (kinds: string[]) => kinds.map(outputLabel).join("、");

/** 「原因代码 interaction_mode_focus」, or that the service gave none; for hover and screen readers only. */
export const reasonCode = (reason: string) => (reason ? `原因代码 ${reason}` : "服务没有给出原因代码");

/** Hover text for a group: 「举手、提示音、语音 · 专注模式：只发屏幕（原因代码 interaction_mode_focus）」. */
export const groupTitle = (group: SuppressedGroup) => `${channelsText(group.kinds)} · ${group.label}（${reasonCode(group.reason)}）`;

export const suppressedByFocus = (audit: OutputAudit | null) =>
  audit !== null && audit.suppressed.some((item) => item.reason === "interaction_mode_focus");

/** Planned channels that neither went out nor were left out: still waiting to be sent (contract: plan only). */
export function waitingOutputs(audit: OutputAudit): string[] {
  const settled = new Set([...audit.delivered, ...audit.suppressed.map((item) => item.kind)]);
  return audit.planned.filter((kind) => !settled.has(kind));
}

/**
 * One phrase for a list mark or a log row, one part per reason: 「省掉：举手、提示音、语音 · 专注模式：只发屏幕」, several
 * reasons joined by 「；」. Unknown reasons read 「其他原因」; with `codes` (hover-only text) their code follows in brackets.
 */
export function omittedSummary(items: Suppressed[], { codes = false }: { codes?: boolean } = {}): string {
  if (!items.length) return "";
  return `省掉：${groupSuppressed(items).map((group) => {
    const label = codes && !group.known ? `${group.label}（${reasonCode(group.reason)}）` : group.label;
    return `${channelsText(group.kinds)} · ${label}`;
  }).join("；")}`;
}

/** Hover text listing every group with its code. */
export const omittedTitle = (items: Suppressed[]) => groupSuppressed(items).map(groupTitle).join("；");
