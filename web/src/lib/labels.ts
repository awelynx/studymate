import { own } from "./lookup";
// Display names for codes from the service. Unknown codes are shown as-is.

export const STATE_LABELS: Record<string, string> = {
  engaged: "投入", pause: "停顿", away: "离座", unknown: "未知",
};

export const PHASE_LABELS: Record<string, string> = {
  active: "学习中", paused: "已暂停", break: "休息中",
};

export const CANDIDATE_LABELS: Record<string, string> = {
  pause: "进入停顿",
  model: "模型评估",
  entered_pause: "进入停顿",
  goal_reached_at_pause: "停顿时达到目标",
  goal_reached_without_pause: "达到目标但未停顿",
  pending_goal_at_pause: "目标后首次停顿",
  pause_check: "停顿时评估",
};

/** The decision model's five classes; the same names are used for the actions they map to. */
export const CLASS_LABELS: Record<string, string> = {
  silent: "保持安静", selfcheck: "自查提示", short_rest: "建议短休", ventilate: "建议通风", wrapup: "建议收尾",
};

export const ACTION_LABELS: Record<string, string> = {
  silent: CLASS_LABELS.silent, selfcheck: CLASS_LABELS.selfcheck, deferred: "延后", exploration: "探索提问",
  suggest_break: "建议休息", suggest_wrapup: CLASS_LABELS.wrapup,
};

/** Display name of an action and its variant: suggest_break with short_rest is 「建议短休」, and so on. */
export function actionLabel(action: string | null | undefined, variant?: string | null): string {
  const variantName = action === "suggest_break" ? own(CLASS_LABELS, variant) : undefined;
  if (variantName) return variantName;
  const name = label(ACTION_LABELS, action);
  return variant ? `${name}·${variant}` : name;
}

export const CATEGORY_LABELS: Record<string, string> = { habit: "习惯", preference: "偏好", fact: "事实" };
export const PROFILE_STATUS_LABELS: Record<string, string> = { active: "生效", watching: "观察中", retired: "已淘汰" };
export const PROFILE_SOURCE_LABELS: Record<string, string> = { consolidation: "会后整理", chat: "对话", user: "用户" };

export const SLOT_LABELS: Record<string, string> = { personal: "个人", environment: "环境" };

export const label = (map: Record<string, string>, code: string | null | undefined) =>
  code === null || code === undefined ? "—" : own(map, code) ?? code;

/** Error codes about reaching perception, shared by video-source switching and enrolment (one wording each). */
export const PERCEPTION_ERRORS: Record<string, string> = {
  perception_unavailable: "感知程序不可达",
  perception_unconfigured: "未配置感知控制端口",
};

/**
 * Rule codes a decision can carry (`rule`, `hard_rule`, and the `rule` of each side of 同一情境对照): the hard rules
 * before inference, the rules policy's gates and the run-time limits applied after it. The code itself only goes
 * into a tooltip.
 */
export const RULE_LABELS: Record<string, string> = {
  person_stale: "个人状态信号过期或还没收到",
  not_in_pause: "不在停顿中",
  rejection_cooldown: "刚被拒绝，还在冷却期",
  repeated_rejection_cooldown: "多次被拒绝，冷却期延长",
  pause_too_short: "停顿不到 10 秒",
  suggestion_spacing: "离上次建议太近",
  session_limit: "本段建议次数到了上限",
  same_pause: "这次停顿已经建议过",
  selfcheck_limit: "本段已经提示过自查",
  no_goal: "本段没有设学习时长",
  score_below_threshold: "得分低于行动阈值",
  environment_missing: "缺环境读数，暂停通风建议",
  conversation_active: "正在连续对话，提醒延后",
  active_exploration: "模型拿不准，改为问一句",
  goal_engaged: "已达目标，仍在投入，等下一次停顿",
  goal_away: "已达目标，人已离座，等下一次停顿",
  goal_unknown: "已达目标，状态未知，等下一次停顿",
  state_engaged: "正在投入",
  state_away: "人已离座",
  state_unknown: "状态未知",
};

/** A rule code in words; one the panel does not know reads 「被规则直接决定」. */
export const ruleText = (code: string): string => own(RULE_LABELS, code) ?? "被规则直接决定";

const REASON_LABELS: Record<string, string> = {
  pause: "停顿时评估",
  model: "模型判断",
  "The model is unsure during a pause.": RULE_LABELS.active_exploration,
};

/** Some service versions put a code in the decision reason. */
export function decisionReason(reason: string): { text: string; title?: string } {
  const text = own(RULE_LABELS, reason) ?? own(REASON_LABELS, reason);
  return text === undefined ? { text: reason } : { text, title: reason };
}
