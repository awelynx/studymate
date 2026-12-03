"""Fit small residual models against a frozen decision model."""

from dataclasses import dataclass
import json

from .decision_model import ACTIONS

DAY_MS = 86_400_000
HALF_LIFE_DAYS = 14
LINEAR_L2 = 1.0
LINEAR_LIMIT = 2.0
TREE_ETA = 0.15
TREE_DELTA = 2.0
WEAK_LABEL = "non_silent"
FEATURES = (
    ("early", "near", "over"),
    ("co2_normal", "co2_high", "co2_rising"),
    ("energy_low", "energy_normal", "energy_unknown"),
    ("focus", "buddy"),
    ("tired", "not_tired"),
    ("morning", "afternoon", "evening"),
)
FEATURE_NAMES = ("bias", *(name for group in FEATURES for name in group))
FEATURE_TEXT = dict(zip(FEATURE_NAMES, (
    ("Overall", "总体"),
    ("Early in the usual session", "早于惯常时长"), ("Near the usual duration", "接近惯常时长"),
    ("Beyond the usual duration", "超过惯常时长"),
    ("CO₂ normal", "CO₂ 正常"), ("CO₂ high", "CO₂ 偏高"), ("CO₂ rising", "CO₂ 上升"),
    ("Low energy", "精力低"), ("Normal energy", "精力正常"), ("Energy unreported", "未报告精力"),
    ("Focus mode", "专注模式"), ("Buddy mode", "陪伴模式"), ("Tired expression", "疲惫表情"),
    ("Other expression", "其他表情"), ("Morning", "上午"), ("Afternoon", "下午"), ("Evening", "晚上"),
), strict=True))
ACTION_TEXT = dict(zip(ACTIONS, (
    ("stay silent", "保持安静"), ("ventilate", "建议开窗"), ("take a short break", "建议短休"),
    ("wrap up", "建议收尾"), ("check in", "建议自查"),
), strict=True))


def context_features(card, snapshot):
    ratio = card["elapsed_min"] / card["habit_min"]
    energy = {"low": "energy_low", "ok": "energy_normal", "none": "energy_unknown"}[card["energy"]]
    hour = snapshot.get("local_hour")
    mode = snapshot.get("interaction_mode")
    expression = snapshot.get("expression")
    co2 = None
    if snapshot["environment_available"]:
        co2 = "co2_normal"
        if card["co2_ppm"] >= 1000:
            co2 = "co2_high"
        if snapshot.get("co2_change_ppm") is not None and snapshot["co2_change_ppm"] >= 100:
            co2 = "co2_rising"
    return (
        "bias", "early" if ratio < 0.85 else "over" if ratio > 1.15 else "near", energy,
        *((co2,) if co2 else ()),
        *((mode,) if mode in ("focus", "buddy") else ()),
        *(("tired" if expression == "tired" else "not_tired",) if expression else ()),
        *(("morning" if hour < 12 else "afternoon" if hour < 18 else "evening",) if hour is not None else ()),
    )


@dataclass(frozen=True)
class Point:
    card: dict
    features: tuple[str, ...]
    force_silent: bool = False
    block_ventilate: bool = False
    block_selfcheck: bool = False


@dataclass(frozen=True)
class Label:
    id: str
    ts_ms: int
    point: Point
    target: str
    strength: float | None = None


@dataclass(frozen=True)
class Adapter:
    kind: str
    model: object
    saturated: bool = False


def softmax(np, margins):
    exponent = np.exp(margins - margins.max(axis=1, keepdims=True))
    return exponent / exponent.sum(axis=1, keepdims=True)


def feature_matrix(np, points):
    return np.asarray([[name in point.features for name in FEATURE_NAMES] for point in points], dtype=float)


def adjusted_margins(margins, features, adapter):
    if adapter is None:
        return margins
    if adapter.kind == "linear":
        return margins + features @ adapter.model
    residual = adapter.model.inplace_predict(
        features, base_margin=margins * 0, predict_type="margin",
    )
    return margins + residual


def margin_contributions(np, features, adapter):
    """Return each term of the residual, with actions along the second axis."""
    if adapter.kind == "linear":
        return FEATURE_NAMES, features[0, :, None] * adapter.model
    from xgboost import DMatrix

    zero = np.zeros((1, len(ACTIONS)))
    data = DMatrix(features, base_margin=zero, nthread=1)
    contributions = adapter.model.predict(data, pred_contribs=True, strict_shape=True)
    return (*FEATURE_NAMES, "tree_bias"), contributions[0].T


def action_indices(np, probabilities, points):
    best = probabilities.argmax(axis=1)
    silent = np.asarray([
        point.force_silent or (action == 1 and point.block_ventilate) or (action == 4 and point.block_selfcheck)
        for point, action in zip(points, best, strict=True)
    ])
    return np.where(silent, 0, best)


class Replay:
    def __init__(self, model, labels, now_ms, half_life_days=HALF_LIFE_DAYS):
        self.np = np = model.np
        self.points = [label.point for label in labels]
        self.margins = model.margins([point.card for point in self.points]).astype(float)
        self.features = feature_matrix(np, self.points)
        self.targets = np.asarray([ACTIONS.index(label.target) if label.target != WEAK_LABEL else -1 for label in labels])
        self.weights = np.asarray([
            2 ** (-max(0, now_ms - label.ts_ms) / (half_life_days * DAY_MS))
            * (label.strength if label.strength is not None else 0.5 if label.target == WEAK_LABEL else 1.0)
            for label in labels
        ])
        self.soft_targets = np.eye(len(ACTIONS))[self.targets]
        weak = self.targets == -1
        self.soft_targets[weak, 0] = 0
        self.soft_targets[weak, 1:] = softmax(np, self.margins[weak, 1:])

    def probabilities(self, adapter):
        return softmax(self.np, adjusted_margins(self.margins, self.features, adapter))

    def metrics(self, probabilities):
        np = self.np
        actions = action_indices(np, probabilities, self.points)
        row = np.arange(len(self.targets))
        truth = np.where(self.targets == -1, probabilities[:, 1:].sum(axis=1), probabilities[row, self.targets])
        matches = np.where(self.targets == -1, actions != 0, actions == self.targets)
        return {
            "log_loss": float(np.average(-np.log(np.clip(truth, 1e-15, 1)), weights=self.weights)),
            "false_interruptions": int(((self.targets == 0) & (actions != 0)).sum()),
            "agreements": int(matches.sum()),
            "labels": len(self.targets),
            "silent_labels": int((self.targets == 0).sum()),
        }

    def fit_linear(self, l2=LINEAR_L2):
        from scipy.optimize import minimize
        from scipy.special import logsumexp

        np = self.np
        shape = (len(FEATURE_NAMES), len(ACTIONS))
        weights = self.weights[:, None]

        def objective(flat):
            parameters = flat.reshape(shape)
            logits = self.margins + self.features @ parameters
            log_probs = logits - logsumexp(logits, axis=1, keepdims=True)
            loss = -(weights * self.soft_targets * log_probs).sum() + l2 * (flat @ flat) / 2
            gradient = self.features.T @ (weights * (np.exp(log_probs) - self.soft_targets)) + l2 * parameters
            return loss, gradient.ravel()

        result = minimize(objective, np.zeros(shape).ravel(), method="L-BFGS-B", jac=True,
                          bounds=[(-LINEAR_LIMIT, LINEAR_LIMIT)] * (shape[0] * shape[1]))
        if not result.success:
            raise RuntimeError("linear optimization did not converge")
        fitted = result.x.reshape(shape)
        return Adapter("linear", fitted, bool(np.isclose(np.abs(fitted), LINEAR_LIMIT).any()))

    def fit_tree(self):
        import xgboost as xgb

        np = self.np
        data = xgb.DMatrix(self.features, label=self.soft_targets.argmax(axis=1), base_margin=self.margins, nthread=1)
        weights = self.weights[:, None]

        def objective(raw, _data):
            probabilities = softmax(np, raw)
            return weights * (probabilities - self.soft_targets), weights * np.maximum(
                2 * probabilities * (1 - probabilities), 1e-6,
            )

        tree = xgb.train({
            "objective": "multi:softprob", "num_class": len(ACTIONS), "max_depth": 2,
            "eta": TREE_ETA, "lambda": 10, "max_delta_step": TREE_DELTA, "nthread": 1,
            "tree_method": "hist", "verbosity": 0,
        }, data, num_boost_round=8, obj=objective)
        def constrained(node):
            if "leaf" in node:
                return bool(np.isclose(abs(node["leaf"]), TREE_ETA * TREE_DELTA))
            return any(constrained(child) for child in node["children"])

        saturated = any(constrained(json.loads(document)) for document in tree.get_dump(dump_format="json"))
        return Adapter("tree", tree, saturated)

    def changes(self, before, after):
        np = self.np
        difference = after - before
        changes = []
        for column, feature in enumerate(FEATURE_NAMES):
            included = self.features[:, column].astype(bool)
            if not included.any():
                continue
            delta = np.average(difference[included], axis=0, weights=self.weights[included]) * 100
            for action, value in zip(ACTIONS, delta, strict=True):
                if abs(value) < 0.05:
                    continue
                en, zh = FEATURE_TEXT[feature]
                action_en, action_zh = ACTION_TEXT[action]
                amount = f"{value:+.1f}".replace("-", "−")
                changes.append({
                    "context": feature, "action": action, "delta_pp": float(value),
                    "en": f"{en}: {action_en} {amount} percentage points.",
                    "zh": f"{'总体上' if feature == 'bias' else zh + '时'}，{action_zh}的概率变化 {amount} 个百分点。",
                })
        return sorted(changes, key=lambda item: -abs(item["delta_pp"]))[:3]


def rejection_reasons(current, candidate):
    reasons = []
    if candidate["log_loss"] > current["log_loss"]:
        reasons.append("loss_increased")
    if candidate["false_interruptions"] > current["false_interruptions"]:
        reasons.append("false_interruptions_increased")
    return reasons


def fit_candidates(replay, current, l2=LINEAR_L2, kinds=("linear", "tree")):
    current_probs = replay.probabilities(current)
    baseline = replay.metrics(current_probs)
    candidates, reports = {}, {}
    for kind in kinds:
        try:
            model = replay.fit_linear(l2) if kind == "linear" else replay.fit_tree()
            probabilities = replay.probabilities(model)
            metrics = replay.metrics(probabilities)
            reasons = rejection_reasons(baseline, metrics)
            reports[kind] = {"metrics": metrics, "reasons": reasons, "saturated": model.saturated}
            candidates[kind] = (model, probabilities)
        except (RuntimeError, ValueError, FloatingPointError):
            reports[kind] = {"metrics": None, "reasons": ["fit_failed"], "saturated": False}
    passing = [kind for kind in kinds if not reports[kind]["reasons"]]
    winner = min(passing, key=lambda kind: reports[kind]["metrics"]["log_loss"]) if passing else None
    return baseline, reports, winner, candidates, current_probs
