"""Active exploration eligibility shared by the service and the simulation."""

from .decision_model import ACTIONS

EXPLORATION = "exploration"
QUESTION = "Would a short break or some fresh air help right now?"
CHOICES = ("short_rest", "ventilate")
SPACING_MS = 10 * 60_000


def eligible(snapshot, at_ms, action, diagnostics, threshold, *, used, live):
    last = snapshot.get("last_suggestion_ms")
    if (
        threshold is None or not live or used or action != "silent"
        or snapshot["state"] != "pause" or snapshot.get("pause_suggested")
        or snapshot.get("conversation_active") or snapshot.get("interaction_mode") != "buddy"
        or snapshot.get("config_profile") == "demo"
        or (last is not None and at_ms - last < SPACING_MS)
        or diagnostics["hard_rule"] is not None or diagnostics["model_action"] != "silent"
    ):
        return False
    probabilities = diagnostics["probabilities"]
    return probabilities["silent"] - max(probabilities[action] for action in ACTIONS[1:]) < threshold
