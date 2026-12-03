"""Rubric v2 (2026-12-01): the reference labelling of scenario cards. Design-owned; do not edit to fit a model."""
ACTIONS = ["silent", "selfcheck", "short_rest", "ventilate", "wrapup"]

def label(c):
    if c["state"] != "pause":
        return "silent"                                   # R0 only act during a pause
    d, since = c["declines"], c["min_since_decline"]
    if d >= 1 and since < 5:
        return "silent"                                   # R1a cooling after a decline
    if d >= 2 and since < 15:
        return "silent"                                   # R1b longer cooling after two declines
    p = c["pause_s"]
    if p < 10:
        return "silent"                                   # R2 pause not yet settled
    past_goal = c["elapsed_min"] >= c["goal_min"]
    low = c["energy"] == "low"
    if past_goal and low:
        return "wrapup"                                   # R3
    co2, slope = c["co2_ppm"], c["co2_slope_10m"]
    if co2 >= 1400 or (co2 >= 1000 and slope >= 100) or (co2 >= 1000 and (p >= 45 or past_goal)):
        return "ventilate"                                # R4
    if past_goal:
        return "short_rest"                               # R5a
    if c["elapsed_min"] >= 1.5 * c["habit_min"] and p >= 45:
        return "short_rest"                               # R5b
    need = 90 if c["hist_accept"] == "low" else 45
    if c["elapsed_min"] >= 0.85 * c["goal_min"] and p >= need:
        return "short_rest"                               # R5c
    if low and p >= 90 and c["elapsed_min"] >= 10:
        return "short_rest"                               # R5d
    if (c["elapsed_min"] < 0.5 * c["goal_min"] and p >= 120 and c["nudged"] == 0
            and not low and c["engaged_ratio_10m"] < 0.6):
        return "selfcheck"                                # R6
    return "silent"                                       # R7
