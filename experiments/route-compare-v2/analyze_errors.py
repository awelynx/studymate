"""After evaluation, locate misclassifications with reference-label counterfactuals."""

import argparse
from collections import Counter
import hashlib
import json
from math import ceil
from pathlib import Path
from runpy import run_path


def boundaries(card):
    goal = card["goal_min"]
    habit = card["habit_min"]
    return (
        ("min_since_decline", 5, 1, "R1a 冷却 5 分钟"),
        ("min_since_decline", 15, 1, "R1b 冷却 15 分钟"),
        ("pause_s", 10, 1, "R2 停顿 10 秒"),
        ("elapsed_min", goal, 1, "R3/R4/R5a 到目标时长"),
        ("co2_ppm", 1000, 1, "R4 CO₂ 1000 ppm"),
        ("co2_ppm", 1400, 1, "R4 CO₂ 1400 ppm"),
        ("co2_slope_10m", 100, 1, "R4 CO₂ 斜率 100 ppm/10 分钟"),
        ("pause_s", 45, 1, "R4/R5b/R5c 停顿 45 秒"),
        ("elapsed_min", ceil(1.5 * habit), 1, "R5b 1.5 倍惯常时长"),
        ("elapsed_min", ceil(0.85 * goal), 1, "R5c 85% 目标时长"),
        ("pause_s", 90, 1, "R5c/R5d 停顿 90 秒"),
        ("elapsed_min", 10, 1, "R5d 已学 10 分钟"),
        ("elapsed_min", ceil(0.5 * goal), 1, "R6 一半目标时长"),
        ("pause_s", 120, 1, "R6 停顿 120 秒"),
        ("engaged_ratio_10m", 60, 100, "R6 投入占比 0.60"),
    )


def locate(card, label):
    original, predicted = card["label"], card["prediction"]
    assert label(card) == original
    matches = []
    for field, upper, scale, title in boundaries(card):
        if card[field] is None:
            continue
        lower = upper - 1
        left = label(dict(card, **{field: lower / scale}))
        right = label(dict(card, **{field: upper / scale}))
        value = round(card[field] * scale)
        same, other = (left, right) if value < upper else (right, left)
        if (same, other) != (original, predicted):
            continue
        target = upper if value < upper else lower
        matches.append({
            "rule": title, "field": field, "value": card[field],
            "threshold": upper / scale, "counterfactual_value": target / scale,
            "steps": abs(target - value),
        })
    return sorted(matches, key=lambda match: match["steps"])


def diagnose(data, results):
    selection = json.loads((results / "selection.json").read_text())
    reference = data / "rubric.py"
    assert hashlib.sha256(reference.read_bytes()).hexdigest() == selection["hashes"]["rubric.py"]
    label = run_path(str(reference))["label"]
    summaries = {"test": Counter(), "test_boundary": Counter()}
    with (results / "errors.jsonl").open() as source, (results / "error_analysis.jsonl").open("w") as output:
        for line in source:
            card = json.loads(line)
            candidates = locate(card, label)
            if candidates:
                first = candidates[0]
                prefix = "邻近" if first["steps"] <= 2 else "较远"
                group = f"{prefix} · {first['rule']}"
            else:
                group = "无可连接两标签的单变量数值阈值"
            summaries[card["split"]][group] += 1
            output.write(json.dumps(
                {**card, "group": group, "threshold_candidates": candidates}, ensure_ascii=False,
            ) + "\n")
    (results / "error_counts.json").write_text(json.dumps(summaries, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path,
                        default=Path(__file__).resolve().parents[2] / "data" / "vignettes-v2",
                        help="Dataset directory (default: data/vignettes-v2 in the repository)")
    parser.add_argument("--results", type=Path, default=Path("results"))
    args = parser.parse_args()
    diagnose(args.data, args.results)
