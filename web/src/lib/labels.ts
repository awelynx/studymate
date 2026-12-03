import { own } from "./lookup";
// Display names for codes from the service. Unknown codes are shown as-is.

export const STATE_LABELS: Record<string, string> = {
  engaged: "投入", pause: "停顿", away: "离座", unknown: "未知",
};

export const PHASE_LABELS: Record<string, string> = {
  active: "学习中", paused: "已暂停", break: "休息中",
};

export const CANDIDATE_LABELS: Record<string, string> = {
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
  silent: CLASS_LABELS.silent, selfcheck: CLASS_LABELS.selfcheck, deferred: "延后",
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
