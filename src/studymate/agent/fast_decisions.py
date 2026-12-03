from dataclasses import asdict

from .config import Config, milliseconds
from .decision_model import ACTIONS, DecisionModel, Encoding, MODEL_VERSION, Prediction, RAW_FEATURE_ORDER, numeric_features
from .exploration import EXPLORATION
from .personal_adapter import (
    FEATURE_NAMES, Point, adjusted_margins, context_features, feature_matrix, margin_contributions, softmax,
)
from .policy import Decision, decide, defer_at_goal, explain

FAST_TICK_MS = 1000
MIN_PAUSE_MS = 10_000
ENERGY_WINDOW_MS = 30 * 60_000
SUGGESTION_ACTIONS = ("suggest_break", "suggest_wrapup", "selfcheck", EXPLORATION)
MODEL_ACTIONS = {
    "silent": ("silent", None),
    "ventilate": ("suggest_break", "ventilate"),
    "short_rest": ("suggest_break", "short_rest"),
    "wrapup": ("suggest_wrapup", None),
    "selfcheck": ("selfcheck", None),
}
HARD_RULE_TEXT = {
    "person_stale": "个人状态信号已过期或尚未收到，保持安静",
    "not_in_pause": "当前未处在停顿，保持安静",
    "rejection_cooldown": "距上次拒绝尚在冷却期，保持安静",
    "repeated_rejection_cooldown": "本段已被拒绝至少两次，仍在延长冷却期",
    "pause_too_short": "当前停顿不足 10 秒，保持安静",
    "suggestion_spacing": "距上次建议未达到最短间隔，保持安静",
    "session_limit": "本段已达到建议上限，保持安静",
}


def acceptance_category(accepted: int, total: int) -> str:
    if total >= 5:
        if accepted * 10 >= total * 6:
            return "high"
        if accepted * 10 <= total * 4:
            return "low"
    return "none"


def pause_duration(snapshot: dict, at_ms: int) -> float | None:
    start = snapshot["state_since_ms"]
    return max(0, at_ms - start) / 1000 if snapshot["state"] == "pause" and start is not None else None


def map_features(snapshot: dict, at_ms: int, env_defaults: dict) -> tuple[dict, bool]:
    """Map a condition snapshot into the frozen training-card schema."""
    elapsed = snapshot["continuous_ms"] / 60_000
    goal = snapshot["goal_ms"] / 60_000
    habit = (snapshot.get("profile_habitual_ms") or snapshot["goal_ms"]) / 60_000
    declines = snapshot["rejections"]
    rejected_at = snapshot["last_rejected_ms"]
    energy_at = snapshot.get("energy_answered_ms")
    energy = "none"
    if energy_at is not None and 0 <= at_ms - energy_at <= ENERGY_WINDOW_MS:
        energy = {"good": "ok", "low": "low"}.get(snapshot.get("recent_energy"), "none")
    env_missing = not snapshot["environment_available"]
    if env_missing:
        ppm, slope = env_defaults.get("co2_ppm"), env_defaults.get("co2_slope_10m")
    else:
        ppm = snapshot["co2_ppm"]
        slope = snapshot["co2_change_ppm"]
        if slope is None:
            slope = env_defaults.get("co2_slope_10m")
    accepted, answered = snapshot.get("historical_acceptance", (0, 0))
    return {
        "state": "uncertain" if snapshot["state"] == "unknown" else snapshot["state"],
        "pause_s": pause_duration(snapshot, at_ms),
        "engaged_ratio_10m": snapshot["engaged_ratio_10m"],
        "energy": energy,
        "co2_ppm": ppm,
        "co2_slope_10m": slope,
        "goal_min": goal,
        "elapsed_min": elapsed,
        "habit_min": habit,
        "declines": declines,
        "min_since_decline": ((at_ms - rejected_at) / 60_000 if rejected_at is not None else None),
        "hist_accept": acceptance_category(accepted, answered),
        "nudged": int(snapshot.get("nudged", False)),
    }, env_missing


def hard_rule(snapshot: dict, at_ms: int, config: Config) -> str | None:
    source = snapshot["person_ts_ms"]
    if source is None or at_ms >= source + milliseconds(config.state.signal_seconds):
        return "person_stale"
    if snapshot["state"] != "pause":
        return "not_in_pause"
    rejected = snapshot["last_rejected_ms"]
    policy = config.policy
    if rejected is not None:
        ago = at_ms - rejected
        if ago < milliseconds(policy.cooldown_seconds):
            return "rejection_cooldown"
        if snapshot["rejections"] >= 2 and ago < milliseconds(policy.repeated_rejection_cooldown_seconds):
            return "repeated_rejection_cooldown"
    if (pause_duration(snapshot, at_ms) or 0) * 1000 < MIN_PAUSE_MS:
        return "pause_too_short"
    suggestion = snapshot["last_suggestion_ms"]
    if suggestion is not None and at_ms - suggestion < milliseconds(policy.spacing_seconds):
        return "suggestion_spacing"
    if snapshot["suggestions_for_mode"] >= policy.max_suggestions:
        return "session_limit"
    return None


def adapter_point(card, snapshot, at_ms, config, candidate=None):
    return Point(
        card, context_features(card, snapshot),
        force_silent=bool(
            hard_rule(snapshot, at_ms, config) or snapshot.get("pause_suggested")
            or snapshot.get("conversation_active") or candidate == "goal_reached_without_pause"
        ),
        block_ventilate=snapshot.get("device_environment", False) and not snapshot["environment_available"],
        block_selfcheck=snapshot.get("nudged", False),
    )


class DecisionEngine:
    def __init__(
        self, config: Config, model: DecisionModel | None, *,
        fallback_encoding: Encoding | None = None, fallback_defaults: dict | None = None,
    ):
        self.config = config
        self.model = model
        self.encoding = model.encoding if model else fallback_encoding
        self.env_defaults = model.env_defaults if model else fallback_defaults
        self.active_adapter = (MODEL_VERSION, None)
        if self.env_defaults is None:
            self.env_defaults = {"co2_ppm": 600, "co2_slope_10m": 0}

    @property
    def backend(self) -> str:
        return "xgboost" if self.model is not None else "rules"

    @property
    def version(self) -> str | None:
        return self.active_adapter[0] if self.model is not None else None

    def predict_snapshot(self, snapshot: dict, at_ms: int):
        card, _ = map_features(snapshot, at_ms, self.model.env_defaults)
        return self.model.predict(card)

    def explain_contributions(self, card, snapshot, adapter, base, personalized, matrix=None):
        result = {
            action: {"delta_pp": (personalized[action] - base[action]) * 100, "corrections": []}
            for action in ACTIONS
        }
        if adapter is None:
            return result
        if matrix is None:
            matrix = feature_matrix(self.model.np, [Point(card, context_features(card, snapshot))])
        names, values = margin_contributions(self.model.np, matrix, adapter)
        for action, terms in zip(ACTIONS, values.T, strict=True):
            result[action]["corrections"] = [
                {"context": context, "action": action, "delta_logit": float(value)}
                for context, value in zip(names, terms, strict=True) if value != 0
            ]
        return result

    def evaluate(self, snapshot: dict, at_ms: int, candidate: str | None = None, *,
                 adapter_version=None, include_contributions=True) -> tuple[Decision, dict]:
        matched = hard_rule(snapshot, at_ms, self.config)
        legacy = (defer_at_goal(snapshot) if candidate == "goal_reached_without_pause"
                  else decide(snapshot, at_ms, self.config.policy))
        model = self.model if snapshot["goal_ms"] else None
        version, adapter = self.active_adapter if adapter_version is None else adapter_version
        diag = {
            "backend": "xgboost" if model else "rules", "model_version": version if model else None,
            "probabilities": None, "hard_rule": matched, "input_features": None, "feature_values": None,
            "base_probabilities": None, "personalized_probabilities": None, "personalization": None,
            "contributions": None,
            "rules_comparison": asdict(legacy) if model else None, "model_action": None, "message": None,
            "env_missing": not snapshot["environment_available"], "input_feature_order": None,
        }
        if snapshot["goal_ms"]:
            card, diag["env_missing"] = map_features(snapshot, at_ms, self.env_defaults)
            diag["feature_values"] = card
            if self.encoding:
                diag["input_feature_order"] = list(self.encoding.names)
                diag["input_features"] = self.encoding.vector(card)
            else:
                raw = card | numeric_features(card)
                diag["input_feature_order"] = list(RAW_FEATURE_ORDER)
                diag["input_features"] = [raw[name] for name in RAW_FEATURE_ORDER]
        if matched is not None:
            return Decision("silent", None, None, HARD_RULE_TEXT[matched], matched), diag
        selected = legacy
        if model:
            predicted = self.predict_snapshot(snapshot, at_ms)
            diag["base_probabilities"] = predicted.probabilities
            matrix = None
            if adapter:
                features = context_features(card, snapshot)
                matrix = feature_matrix(model.np, [Point(card, features)])
                margins = model.margins([card])
                scores = adjusted_margins(margins, matrix, adapter)
                values = softmax(model.np, scores)[0]
                predicted = Prediction(ACTIONS[int(values.argmax())], dict(zip(ACTIONS, map(float, values), strict=True)),
                                       predicted.vector)
                action_index = int(values.argmax())
                if adapter.kind == "linear":
                    delta = {feature: float(adapter.model[index, action_index])
                             for index, feature in enumerate(FEATURE_NAMES) if matrix[0, index]}
                else:
                    delta = {"residual_tree": float(scores[0, action_index] - margins[0, action_index])}
                diag["personalization"] = {"kind": adapter.kind, "features": list(features), "margin_changes": delta}
            diag.update(probabilities=predicted.probabilities, personalized_probabilities=predicted.probabilities,
                        model_action=predicted.action)
            if include_contributions:
                diag["contributions"] = self.explain_contributions(
                    card, snapshot, adapter, diag["base_probabilities"], predicted.probabilities, matrix,
                )
            action, variant = MODEL_ACTIONS[predicted.action]
            selected = Decision(action, variant, None, explain(snapshot))
        if selected.action not in SUGGESTION_ACTIONS:
            return selected, diag
        if snapshot.get("pause_suggested"):
            return Decision("silent", None, None, "本次停顿已经给过建议", "same_pause"), diag
        if selected.action == "selfcheck":
            if snapshot.get("nudged"):
                return Decision("silent", None, None, "本段已给过一次自查提示", "selfcheck_limit"), diag
            note = snapshot.get("session_note")
            diag["message"] = f"要回到刚才的小目标「{note}」吗？" if note else "要回到刚才的小目标吗？"
        return selected, diag
