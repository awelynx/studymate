from dataclasses import dataclass
import math

from .config import PolicySettings, milliseconds


@dataclass(frozen=True)
class Decision:
    action: str
    variant: str | None
    score: float | None
    reason: str
    rule: str | None = None
    benefit: float | None = None
    acceptance_probability: float | None = None


def explain(snapshot: dict) -> str:
    duration = snapshot["continuous_ms"] / 60_000
    goal = snapshot["goal_ms"] / 60_000
    parts = [f"已连续学习 {duration:.2f} 分钟（目标 {goal:g} 分钟）"]
    if snapshot["environment_available"]:
        ppm = snapshot["co2_ppm"]
        co2 = f"CO₂ {ppm:g} ppm"
        if snapshot["co2_high"]:
            co2 += "，达到高值"
        if snapshot["co2_rising"]:
            co2 += "且在上升" if snapshot["co2_high"] else "，且在上升"
        if not snapshot["co2_high"] and not snapshot["co2_rising"]:
            co2 += "，未触发环境加分"
        parts.append(co2)
    else:
        parts.append("环境读数不可用")
    rejected = snapshot["rejections"]
    history = f"本段已拒绝 {rejected} 次建议" if rejected else "本段还没有拒绝过建议"
    if snapshot["load"] == "high":
        history += "，负荷高"
    parts.append(history)
    return "；".join(parts)


def defer_at_goal(snapshot: dict) -> Decision:
    state = snapshot["state"]
    label = {"engaged": "仍在投入", "away": "当前离座", "unknown": "当前状态未知"}[state]
    return Decision("deferred", None, None, f"已达到学习目标，{label}，等到下一次停顿", f"goal_{state}")


def decide(snapshot: dict, at_ms: int, settings: PolicySettings) -> Decision:
    state = snapshot["state"]
    if state != "pause":
        label = {"engaged": "投入中", "away": "离座", "unknown": "状态未知"}[state]
        return Decision("silent", None, None, f"当前{label}，保持安静", f"state_{state}")
    rejected_at = snapshot["last_rejected_ms"]
    if rejected_at is not None and at_ms - rejected_at < milliseconds(settings.cooldown_seconds):
        return Decision("silent", None, None, "距上次拒绝尚在冷却期，保持安静", "rejection_cooldown")
    suggestion_at = snapshot["last_suggestion_ms"]
    if suggestion_at is not None and at_ms - suggestion_at < milliseconds(settings.spacing_seconds):
        return Decision("silent", None, None, "距上次建议未达到最短间隔，保持安静", "suggestion_spacing")
    if snapshot["suggestions_for_mode"] >= settings.max_suggestions:
        return Decision("silent", None, None, "本段已达到建议上限，保持安静", "session_limit")
    if snapshot["habitual_ms"] is None:
        return Decision("silent", None, None, "本段没有设定学习时长，保持安静", "no_goal")

    ratio = min(snapshot["continuous_ms"] / snapshot["habitual_ms"], settings.ratio_cap)
    air = snapshot["environment_available"] and (snapshot["co2_high"] or snapshot["co2_rising"])
    high_load = snapshot["load"] == "high"
    benefit = (
        settings.duration_weight * ratio / settings.ratio_cap
        + settings.environment_weight * air
        + settings.load_weight * high_load
    )
    logit = (
        settings.accept_intercept + settings.accept_ratio_weight * ratio
        + settings.accept_rejection_weight * snapshot["rejections"]
    )
    exp = math.exp(-abs(logit))
    acceptance = 1 / (1 + exp) if logit >= 0 else exp / (1 + exp)
    score = benefit - (1 - acceptance)
    reason = explain(snapshot)
    if score < settings.score_threshold:
        return Decision(
            "silent", None, score, f"{reason}；得分低于行动阈值，保持安静",
            "score_below_threshold", benefit, acceptance,
        )
    if high_load and snapshot["continuous_ms"] >= snapshot["goal_ms"]:
        return Decision("suggest_wrapup", None, score, reason, None, benefit, acceptance)
    variant = "ventilate" if air else "short_rest"
    return Decision("suggest_break", variant, score, reason, None, benefit, acceptance)
