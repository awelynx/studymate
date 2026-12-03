/**
 * 「手动控制」 on the devices page: the per-output parameters, why a button is disabled, the cooldown line and the
 * receipt after a click. Pure functions; the block itself lives in sections/Actions.tsx ManualTrigger.
 *
 * Parameters follow POST /dashboard/actions/test (docs/dashboard-service-contract.md): oled `display` {lines (at
 * most two, each at most 16 printable ASCII characters), hold_s 1–60}; servo `gesture` {name raise_hand, hold_s
 * 0–10}; speaker `sound` {name chime, volume 0–1}; 「整组提醒」 sends no parameters (the preset short-break group).
 */

import type { ClaimKind, TriggerSummary, TriggerTarget } from "./actions";

export const DISPLAY_LINE_MAX = 16;
export const DISPLAY_HOLD = { min: 1, max: 60, step: 1 } as const;
export const GESTURE_HOLD = { min: 0, max: 10, step: 0.5 } as const;
export const VOLUME_PERCENT = { min: 0, max: 100, step: 5 } as const;

/** Screen expressions the board can play (POST body `expression`); each plays for 3 s, fixed on the board. */
export const EXPRESSIONS = [
  { id: "blink", label: "眨眼" },
  { id: "happy", label: "开心" },
  { id: "tired", label: "困倦" },
] as const;
export type Expression = (typeof EXPRESSIONS)[number]["id"];
export const EXPRESSION_SECONDS = 3;

/** What the screen card sends: an expression or two lines of text. The service refuses both at once. */
export type ScreenMode = "expression" | "text";

export interface ManualParams {
  screen: ScreenMode;
  expression: Expression;
  lines: [string, string];
  displaySeconds: number;
  gestureSeconds: number;
  volumePercent: number;
}

export const DEFAULT_PARAMS: ManualParams = {
  screen: "text", expression: "blink", lines: ["Short break?", "2-5 min"], displaySeconds: 20, gestureSeconds: 3, volumePercent: 20,
};

const PRINTABLE_ASCII = /^[ -~]$/;

export interface LineCheck {
  /** Characters as the service counts them (code points). */
  count: number;
  /** Characters past DISPLAY_LINE_MAX. */
  over: number;
  /** Distinct characters the screen cannot show, in order of appearance. */
  foreign: string[];
  ok: boolean;
}

export function checkLine(line: string): LineCheck {
  const chars = [...line];
  const foreign = [...new Set(chars.filter((char) => !PRINTABLE_ASCII.test(char)))];
  const over = Math.max(0, chars.length - DISPLAY_LINE_MAX);
  return { count: chars.length, over, foreign, ok: over === 0 && foreign.length === 0 };
}

/** Whether one character of a line can be shown, for marking it in the preview. */
export const displayable = (char: string): boolean => PRINTABLE_ASCII.test(char);

/** A character the reader can see: 「你」, or U+3000 for invisible ones (full-width space, tab). */
export function charLabel(char: string): string {
  if (/^\s$/u.test(char) || /\p{C}/u.test(char)) return `U+${char.codePointAt(0)!.toString(16).toUpperCase().padStart(4, "0")}`;
  return `「${char}」`;
}

/** The line's problems in words, shown under the field; null when it is fine. */
export function lineProblem(check: LineCheck): string | null {
  const parts: string[] = [];
  if (check.foreign.length) {
    const shown = check.foreign.slice(0, 4).map(charLabel).join("");
    const more = check.foreign.length > 4 ? ` 等 ${check.foreign.length} 个字符` : "";
    parts.push(`${shown}${more}屏幕显示不了，只能用英文字母、数字、空格和半角符号`);
  }
  if (check.over) parts.push(`超出 ${check.over} 个字符`);
  return parts.length ? parts.join("；") : null;
}

/** Why the screen button is disabled by its own text, or null. */
export function displayReason(lines: readonly string[]): string | null {
  const parts = lines.flatMap((line, index) => {
    const check = checkLine(line);
    if (check.ok) return [];
    const what = [check.foreign.length ? "有屏幕显示不了的字符" : null, check.over ? `超过 ${DISPLAY_LINE_MAX} 个字符` : null].filter(Boolean).join("且");
    return [`第 ${index + 1} 行${what}`];
  });
  return parts.length ? parts.join("；") : null;
}

/** Why the screen button is disabled by its own parameters: only text can be wrong; an expression is always valid. */
export function screenReason(params: ManualParams): string | null {
  return params.screen === "text" ? displayReason(params.lines) : null;
}

/** The request parameters of one single-output button; 「整组提醒」 sends none. */
export function paramsBody(target: TriggerTarget, params: ManualParams): Record<string, unknown> {
  switch (target) {
    case "oled":
      return params.screen === "expression"
        ? { expression: params.expression }
        : { display: { lines: [...params.lines], hold_s: params.displaySeconds } };
    case "servo": return { gesture: { name: "raise_hand", hold_s: params.gestureSeconds } };
    case "speaker": return { sound: { name: "chime", volume: Math.round(params.volumePercent) / 100 } };
    default: return {};
  }
}

export interface ButtonState {
  target: TriggerTarget;
  unlocked: boolean;
  blocked: boolean;
  running: TriggerTarget | null;
  coolingMs: number;
  /** The output itself is not ready (targetReason), or null. */
  outputWhy: string | null;
  /** This button's own parameters are not valid, or null. */
  paramWhy: string | null;
}

/**
 * Why a button is disabled, written next to it (never only in a title), or null when it can be pressed. Lasting
 * reasons come first: an output that is not ready or a bad parameter stays true after unlocking.
 */
export function buttonReason(state: ButtonState, label: (target: TriggerTarget) => string): string | null {
  const { target, unlocked, blocked, running, coolingMs, outputWhy, paramWhy } = state;
  if (outputWhy) return outputWhy.replace(/。$/, "");
  if (paramWhy) return paramWhy;
  if (blocked) return "主板暂不可用，原因见上方";
  if (!unlocked) return "先打开「解锁」";
  if (running) return running === target ? "正在执行…" : `等${label(running)}执行完`;
  if (coolingMs > 0) return "冷却中";
  return null;
}

/** The cooldown line: the service's 429 wait or the panel's own interval, with tenths of seconds left. */
export function cooldownText(source: "service" | "interval", leftMs: number, intervalMs: number): string {
  const left = (Math.floor(Math.max(0, leftMs) / 100) / 10).toFixed(1);
  if (source === "service") return `服务要求稍等，${left} 秒后可再触发`;
  const gap = Number.isInteger(intervalMs / 1000) ? String(intervalMs / 1000) : (intervalMs / 1000).toFixed(1);
  return `冷却中，两次触发至少间隔 ${gap} 秒，${left} 秒后可再触发`;
}

export type ReceiptKind =
  | "done" | "partial" | "failed" | "pending"
  | "invalid" | "rate_limited" | "unconfigured" | "refused"
  | "network" | "unknown" | "empty";

export interface Receipt {
  kind: ReceiptKind;
  /** Short word in a badge, same palette as the rest of the page. */
  badge: string;
  tone: "ok" | "warn" | "bad" | "muted";
  title: string;
  /** What to do next, or null. */
  hint: string | null;
}

export const UNCONFIGURED_HINT = "用 USB 连接主板后运行 uv run sm devices find，再重启服务。";

export interface ReceiptInput {
  kind: ClaimKind;
  code: string | null;
  /** HTTP status of a failed request; null when the request got no HTTP answer at all. */
  status: number | null;
  errorText: string | null;
  /** The panel's own deadline passed before any answer. */
  deadline: boolean;
  /** From claimSummary: what the recorded actions say. */
  summary: TriggerSummary;
}

/**
 * One click's receipt. Recorded actions decide whenever there are any (claimSummary); without them the HTTP answer
 * is told apart: 422 bad parameters, 429 too frequent, unconfigured action key, other refusals, no answer (network)
 * and an answer that came too late or broken (unknown).
 */
export function receiptOf({ kind, code, status, errorText, deadline, summary }: ReceiptInput): Receipt {
  if (summary.executed) {
    const tone = summary.tone === "ok" ? "ok" : summary.tone === "bad" ? "bad" : summary.tone === "warn" ? "warn" : "muted";
    if (summary.title.includes("部分执行")) return { kind: "partial", badge: "部分执行", tone, title: summary.title, hint: null };
    if (tone === "ok") return { kind: "done", badge: "成功", tone, title: summary.title, hint: null };
    if (tone === "bad") return { kind: "failed", badge: "失败", tone, title: summary.title, hint: null };
    return { kind: "pending", badge: "已下发", tone, title: summary.title, hint: null };
  }
  if (kind === "refused") {
    if (code === "invalid_parameters") {
      return { kind: "invalid", badge: "参数错误", tone: "bad", title: errorText ?? "参数不合格，服务没有下发", hint: "改好参数后再试，主板没有动。" };
    }
    if (code === "rate_limited") {
      return { kind: "rate_limited", badge: "太频繁", tone: "warn", title: "没有执行，触发太频繁", hint: "主板没有动。等上方倒计时结束后再按。" };
    }
    if (code === "board_unconfigured") {
      return { kind: "unconfigured", badge: "未配置", tone: "bad", title: "没有执行，服务没有主板地址或动作口令", hint: UNCONFIGURED_HINT };
    }
    return { kind: "refused", badge: "被拒绝", tone: "bad", title: summary.title, hint: null };
  }
  if (kind === "unknown") {
    if (!deadline && status === null && errorText) {
      // The request may have reached the service and only the answer was lost: never claim it was not sent. Records
      // found later by request_id (summary.executed above) replace this receipt with what they say.
      return { kind: "network", badge: "网络失败", tone: "warn", title: "没收到服务的回应", hint: "主板可能已经动作，正在补查动作记录。" };
    }
    return {
      kind: "unknown", badge: "结果不明", tone: "warn",
      title: deadline ? "等待超时，结果不明" : status ? `服务返回 ${status}，结果不明` : "结果不明",
      hint: "主板有没有动以下方动作记录为准。",
    };
  }
  return { kind: "empty", badge: "已受理", tone: "muted", title: summary.title, hint: null };
}
