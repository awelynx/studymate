from dataclasses import dataclass
from hashlib import file_digest
import json
from pathlib import Path
import re
from statistics import median

ACTIONS = ("silent", "ventilate", "short_rest", "wrapup", "selfcheck")
NUMERIC = (
    "pause_s", "engaged_ratio_10m", "co2_ppm", "co2_slope_10m", "goal_min", "elapsed_min",
    "habit_min", "declines", "min_since_decline", "nudged",
)
CATEGORICAL = ("state", "energy", "hist_accept")
DERIVED = ("elapsed_over_goal", "elapsed_over_habit", "at_goal")
MODEL_VERSION = "mvp"
DEFAULT_MODEL_DIR = Path("models/decision")
RAW_FEATURE_ORDER = NUMERIC + DERIVED + CATEGORICAL


def model_filenames(version: str) -> tuple[str, str]:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", version) or version.endswith("-card"):
        raise ValueError("invalid model version (use a filename-safe version such as mvp.2 without a -card suffix)")
    return f"xgboost-{version}.json", f"xgboost-{version}-card.json"


MODEL_FILE, CARD_FILE = model_filenames(MODEL_VERSION)


def numeric_features(card: dict) -> dict:
    values = {name: card[name] for name in NUMERIC}
    elapsed, goal, habit = (card[name] for name in ("elapsed_min", "goal_min", "habit_min"))
    values.update(elapsed_over_goal=elapsed / goal, elapsed_over_habit=elapsed / habit, at_goal=int(elapsed >= goal))
    return values


@dataclass(frozen=True)
class Encoding:
    medians: dict[str, float]
    missing_indicators: tuple[str, ...]
    categories: dict[str, tuple[str, ...]]

    @classmethod
    def fit(cls, cards: list[dict]):
        rows = [numeric_features(card) for card in cards]
        medians = {}
        missing = []
        for name in NUMERIC + DERIVED:
            values = [row[name] for row in rows if row[name] is not None]
            medians[name] = float(median(values)) if values else 0.0
            if len(values) != len(rows):
                missing.append(name)
        return cls(medians, tuple(missing), {
            name: tuple(sorted({card[name] for card in cards})) for name in CATEGORICAL
        })

    @property
    def names(self) -> tuple[str, ...]:
        return (
            *NUMERIC, *DERIVED, *(f"{name}_missing" for name in self.missing_indicators),
            *(f"{name}_{category}" for name in CATEGORICAL for category in self.categories[name]),
        )

    def vector(self, card: dict) -> list[float]:
        values = numeric_features(card)
        return [
            *(self.medians[name] if values[name] is None else values[name] for name in NUMERIC + DERIVED),
            *(int(values[name] is None) for name in self.missing_indicators),
            *(int(card[name] == category) for name in CATEGORICAL for category in self.categories[name]),
        ]


@dataclass(frozen=True)
class Prediction:
    action: str
    probabilities: dict[str, float]
    vector: list[float]


@dataclass
class DecisionModel:
    booster: object
    encoding: Encoding
    env_defaults: dict[str, float]
    np: object
    sha256: str | None = None

    def margins(self, cards):
        vectors = self.np.asarray([self.encoding.vector(card) for card in cards], dtype=float)
        return self.booster.inplace_predict(vectors, predict_type="margin")

    def predict(self, card: dict) -> Prediction:
        vector = self.encoding.vector(card)
        raw = self.booster.inplace_predict(self.np.array([vector], dtype=float))[0]
        return Prediction(ACTIONS[int(raw.argmax())], dict(zip(ACTIONS, map(float, raw), strict=True)), vector)


def card_encoding(directory: Path) -> tuple[Encoding, dict, dict]:
    card = json.loads((directory / CARD_FILE).read_text(encoding="utf-8"))
    encoding = Encoding(**card["encoding"])
    if (
        card["version"] != MODEL_VERSION or card["class_order"] != list(ACTIONS)
        or card["feature_order"] != list(encoding.names)
    ):
        raise ValueError("incompatible feature or class order")
    return encoding, card["missing_environment_defaults"], card


def load_decision_model(directory: str | Path = DEFAULT_MODEL_DIR) -> tuple[DecisionModel | None, str | None]:
    directory = Path(directory)
    if not (directory / MODEL_FILE).is_file() or not (directory / CARD_FILE).is_file():
        return None, "model_missing"
    try:
        import numpy as np
        from xgboost import Booster
    except (ImportError, OSError, ValueError):
        return None, "xgboost_unavailable"
    try:
        encoding, env_defaults, card = card_encoding(directory)
        with (directory / MODEL_FILE).open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != card["model_sha256"]:
                return None, "model_invalid"
        booster = Booster(params={"nthread": 1})
        booster.load_model(directory / MODEL_FILE)
        if booster.num_features() != len(encoding.names):
            return None, "model_incompatible"
        return DecisionModel(booster, encoding, env_defaults, np, card["model_sha256"]), None
    except (OSError, ValueError, KeyError, TypeError):
        return None, "model_invalid"
