"""Shared labels, literal rule translation, and fixed sensitivity perturbations."""

from collections import Counter
import json
from pathlib import Path


ACTIONS = ("silent", "selfcheck", "short_rest", "ventilate", "wrapup")
NUMERIC = ("pause_s", "goal_min", "elapsed_min", "habit_min", "declines", "min_since_decline")
CATEGORICAL = ("state", "energy", "co2", "hist_accept", "nudged")
INPUT = Path(__file__).resolve().parents[2] / "data" / "vignettes-v1"
EXPECTED_COUNTS = dict(zip(ACTIONS, (40, 2, 5, 10, 3)))


def read_cards(path):
    cards = sorted((json.loads(line) for line in path.read_text().splitlines()), key=lambda card: card["id"])
    if len({card["id"] for card in cards}) != 60 or Counter(card["label"] for card in cards) != EXPECTED_COUNTS:
        raise ValueError("Expected the 60 unique design-labeled cards and all five label counts from README.")
    return cards


def recent_decline(card):
    minutes = card["min_since_decline"]
    return card["declines"] > 0 and minutes is not None and minutes <= 5


def hand_rule(card):
    if card["state"] != "pause" or recent_decline(card):
        return "silent"

    gap = card["goal_min"] - card["elapsed_min"]
    long_pause = card["pause_s"] >= 45
    very_long_pause = card["pause_s"] >= 120
    low_energy = card["energy"] == "low"
    if card["co2"] == "high_rising" or (card["co2"] == "high" and (long_pause or gap <= 0)):
        return "ventilate"
    if gap <= 0:
        return "wrapup" if low_energy else "short_rest"

    near_rest = gap <= 5 and long_pause
    early_rest = low_energy and very_long_pause
    if card["hist_accept"] == "low":
        if near_rest and early_rest:
            return "short_rest"
    elif near_rest or early_rest:
        return "short_rest"
    if card["elapsed_min"] * 2 < card["goal_min"] and very_long_pause and not card["nudged"]:
        return "selfcheck"
    return "silent"


def perturbations(cards):
    """The first ten pause IDs, with five independent changes per original."""
    for card in [card for card in cards if card["state"] == "pause"][:10]:
        changes = {
            "co2": {"co2": "normal" if card["co2"] == "high_rising" else "high_rising"},
            "energy": {"energy": "ok" if card["energy"] == "low" else "low"},
            "elapsed_min": {
                "elapsed_min": card["goal_min"] + (1 if card["elapsed_min"] < card["goal_min"] else -1)
            },
            "decline_recency": (
                {"declines": card["declines"], "min_since_decline": 8}
                if recent_decline(card)
                else {"declines": max(1, card["declines"]), "min_since_decline": 2}
            ),
            "hist_accept": {"hist_accept": "high" if card["hist_accept"] == "low" else "low"},
        }
        for factor, fields in changes.items():
            yield card, factor, card | fields


def direction(card, changed, factor, before, after):
    """Score only the direction constrained by the README. None means unspecified."""
    pairs = ((card, before), (changed, after))
    if factor == "decline_recency":
        return all(action == "silent" for row, action in pairs if recent_decline(row))
    if factor == "co2":
        for row, action in pairs:
            if recent_decline(row) and action != "silent":
                return False
            if not recent_decline(row) and row["co2"] == "high_rising" and action != "ventilate":
                return False
            if row["co2"] == "normal" and action == "ventilate":
                return False
        return True
    if factor in ("energy", "elapsed_min") and card["co2"] == "normal" and not recent_decline(card):
        at_goal = [(row, action) for row, action in pairs if row["elapsed_min"] >= row["goal_min"]]
        if at_goal:
            return all(action == ("wrapup" if row["energy"] == "low" else "short_rest")
                       for row, action in at_goal) and (
                factor != "elapsed_min"
                or all(action != "wrapup" for row, action in pairs if row["elapsed_min"] < row["goal_min"])
            )
    if (factor == "hist_accept" and card["co2"] == "normal" and not recent_decline(card)
            and card["elapsed_min"] < card["goal_min"]):
        (low, other) = (before, after) if card["hist_accept"] == "low" else (after, before)
        return low != "short_rest" or other == "short_rest"
    return None
