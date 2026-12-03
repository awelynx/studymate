"""Reproduce the preregistered synthetic-user experiment."""

from collections import defaultdict
from copy import deepcopy
import csv
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from math import log, sqrt
from pathlib import Path
import random
from statistics import mean, median, stdev
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

from studymate.agent.adapter_store import ACTION_LABELS
from studymate.agent.config import load_config
from studymate.agent.decision_model import ACTIONS, load_decision_model
from studymate.agent.exploration import CHOICES, eligible
from studymate.agent.fast_decisions import DecisionEngine, adapter_point, map_features
from studymate.agent.personal_adapter import DAY_MS, Label, Replay, WEAK_LABEL, fit_candidates

HERE = Path(__file__).resolve().parent
OUTPUT = HERE.parent / "local" / "personas-v1"
sys.path.insert(0, str(HERE.parent / "vignettes-v2"))
from gen import card as generate_card
from rubric import label as rubric_label

SEEDS = range(4101, 4109)
PERSONAS = ("Deep focus", "Short cycle", "Air sensitive", "Evening fatigue", "Rubric control")
METHODS = ("Base", "Base + statistics", "Linear", "Residual trees", "Replay gate", "Oracle")
CHECKPOINTS = (1, 3, 5, 10, 20, 40)
METRICS = ("Accuracy", "Macro F1", "False interruptions", "Missed reminders", "Log loss")
NOISELESS = {action: {name: float(name == action) for name in ACTIONS} for action in ACTIONS}
START_MS = int(datetime(2025, 1, 1, tzinfo=UTC).timestamp() * 1000)


@dataclass(frozen=True)
class Setting:
    noise: float = 0.15
    shift: bool = False
    probes: bool = True
    l2: float = 1
    half_life: int = 14


MAIN = Setting()
VARIANTS = {
    "Main (15% noise)": MAIN,
    "No label noise": replace(MAIN, noise=0),
    "10% label noise": replace(MAIN, noise=0.1),
    "20% label noise": replace(MAIN, noise=0.2),
    "Preference switch": replace(MAIN, shift=True),
    "No self-assessment labels": replace(MAIN, probes=False),
    "L2 = 4": replace(MAIN, l2=4),
    "Half-life = 7 days": replace(MAIN, half_life=7),
}


def preference(persona, card, duration, hour):
    action = rubric_label(card)
    # The simulator's independent preference labels share settled-pause eligibility.
    if card["state"] != "pause" or card["pause_s"] < 10:
        return "silent"
    elapsed = card["elapsed_min"]
    if persona == 0 and elapsed < 0.85 * duration:
        return "ventilate" if action == "ventilate" and card["co2_ppm"] >= 1400 else "silent"
    if persona == 1 and elapsed >= 25 and card["pause_s"] >= 45 and action in ("silent", "selfcheck"):
        return "short_rest"
    if persona == 2 and card["co2_slope_10m"] >= 100:
        return "ventilate"
    if (persona == 3 and hour >= 18 and card["energy"] == "low" and elapsed >= 10
            and card["pause_s"] >= 45 and action in ("silent", "selfcheck")):
        return "short_rest"
    return action


@dataclass(frozen=True)
class Opportunity:
    at: int
    card: dict
    hour: int
    mode: str
    expression: str | None
    target: str
    probe: bool
    reply_draw: float
    error_draw: float
    probe_reply_draw: float
    probe_error_draw: float


def make_sessions(seed, persona, shift):
    rng = random.Random(seed * 10 + persona)
    for day in range(41):
        user = (1, 0, 3, 2, 4)[persona] if shift and day >= 20 else persona
        duration = rng.randint(*((80, 90), (25, 30), (40, 60), (40, 60), (40, 60))[user])
        hour = rng.randrange(8, 23)
        mode = rng.choice(("focus", "buddy"))
        reference = generate_card(rng, day, "persona")
        start = START_MS + day * DAY_MS + hour * 3_600_000
        points = list(range(5, duration + 1, 5))
        probes = {min(points, key=lambda mark: abs(mark - fraction * duration)) for fraction in (0.2, 0.8)}
        opportunities = []
        for minute in points:
            card = generate_card(rng, minute, "point")
            card.update(goal_min=reference["goal_min"], elapsed_min=minute, habit_min=duration)
            # The hidden preference sees an exogenous scenario. Each policy observes its own feedback history.
            card.update(declines=0, min_since_decline=None)
            expression = None
            if rng.random() < 0.7:
                expression = "tired" if rng.random() < (0.65 if card["energy"] == "low" else 0.1) else "neutral"
            target = preference(user, card, duration, hour)
            opportunities.append(Opportunity(
                start + minute * 60_000, card, hour, mode, expression, target, minute in probes,
                rng.random(), rng.random(), rng.random(), rng.random(),
            ))
        yield duration, start + duration * 60_000, opportunities


def snapshot(opportunity, habit, counts, suggestions, last_suggestion, declines, last_decline, nudged):
    card, at = opportunity.card, opportunity.at
    energy = {"ok": "good", "low": "low", "none": None}[card["energy"]]
    return {
        "state": "unknown" if card["state"] == "uncertain" else card["state"],
        "person_ts_ms": at, "state_since_ms": at - card["pause_s"] * 1000 if card["pause_s"] is not None else at,
        "engaged_ratio_10m": card["engaged_ratio_10m"], "recent_energy": energy,
        "energy_answered_ms": at if energy else None, "historical_acceptance": counts,
        "goal_ms": card["goal_min"] * 60_000, "continuous_ms": card["elapsed_min"] * 60_000,
        "profile_habitual_ms": habit * 60_000 if habit else None, "habitual_ms": card["goal_min"] * 60_000,
        "environment_available": True, "co2_ppm": card["co2_ppm"], "co2_change_ppm": card["co2_slope_10m"],
        "co2_high": card["co2_ppm"] >= 1000, "co2_rising": card["co2_slope_10m"] >= 100,
        "rejections": declines, "last_rejected_ms": last_decline, "nudged": nudged,
        "last_suggestion_ms": last_suggestion, "suggestions_for_mode": suggestions, "load": "normal",
        "interaction_mode": opportunity.mode, "local_hour": opportunity.hour, "expression": opportunity.expression,
    }


def response(truth, reply_draw, error_draw, setting):
    return None if reply_draw < 0.2 else truth != (error_draw < setting.noise)


@dataclass(frozen=True)
class ExplorationRun:
    threshold: float
    choice_fraction: float
    seed: int


def run_method(model, config, sessions, method, setting, *, exploration=None, question_log=None):
    engine = DecisionEngine(config, model)
    labels, durations = [], []
    counts = defaultdict(lambda: [0, 0])
    checkpoints = {}
    last_fitted = 0
    for day, (duration, ends, opportunities) in enumerate(sessions):
        count_before = len(labels)
        suggestions = declines = 0
        last_suggestion = last_decline = None
        nudged = False
        asked = False
        habit = median(durations) if len(durations) >= 3 and method != "Base" else None
        frozen_counts = deepcopy(counts)
        rows = []
        questions = []
        for opportunity in opportunities:
            at, truth = opportunity.at, opportunity.target
            if method == "Oracle":
                rows.append((truth, truth, 1.0))
                continue
            key = opportunity.card["elapsed_min"] >= opportunity.card["goal_min"]
            conditions = snapshot(
                opportunity, habit, frozen_counts[key] if method != "Base" else [0, 0],
                suggestions, last_suggestion, declines, last_decline, nudged,
            )
            decision, diagnostics = engine.evaluate(conditions, at)
            action = ACTION_LABELS[(decision.action, decision.variant)]
            probabilities = diagnostics["probabilities"] or NOISELESS["silent"]
            rows.append((truth, action, probabilities[truth]))
            card, _ = map_features(conditions, at, model.env_defaults)
            point = adapter_point(card, conditions, at, config)
            if exploration and eligible(conditions, at, action, diagnostics, exploration.threshold, used=asked, live=True):
                asked = True
                suggestions += 1
                last_suggestion = at
                rng = random.Random(f"exploration:{exploration.seed}:{at}")
                answer = response(truth in CHOICES, rng.random(), rng.random(), setting)
                target = None
                if answer is not None:
                    if answer:
                        chosen = rng.random() < exploration.choice_fraction
                        target = (truth if truth in CHOICES else rng.choice(CHOICES)) if chosen else WEAK_LABEL
                    else:
                        target = "silent"
                        declines += 1
                        last_decline = at
                    labels.append(Label(f"exploration:{at}", at, point, target, strength=1))
                questions.append((truth, target))
            elif action != "silent":
                suggestions += 1
                last_suggestion = at
                nudged |= action == "selfcheck"
                accepted = response(truth == action, opportunity.reply_draw, opportunity.error_draw, setting)
                if accepted is not None:
                    counts[key][0] += accepted
                    counts[key][1] += 1
                    if not accepted:
                        declines += 1
                        last_decline = at
                    labels.append(Label(f"feedback:{at}", at, point, action if accepted else "silent"))
            if setting.probes and opportunity.probe:
                suitable = response(truth != "silent", opportunity.probe_reply_draw, opportunity.probe_error_draw, setting)
                if suitable is not None:
                    labels.append(Label(f"probe:{at}", at, point, WEAK_LABEL if suitable else "silent"))
        if day in CHECKPOINTS:
            checkpoints[day] = rows, count_before, engine.active_adapter[1].kind if engine.active_adapter[1] else "base"
        if question_log is not None:
            question_log[day] = questions
        durations.append(duration)
        if day == 40 or len(labels) == last_fitted:
            continue
        if method in ("Linear", "Residual trees", "Replay gate"):
            replay = Replay(model, labels, ends, setting.half_life)
            kinds = {"Linear": ("linear",), "Residual trees": ("tree",), "Replay gate": ("linear", "tree")}[method]
            _, reports, winner, candidates, _ = fit_candidates(replay, engine.active_adapter[1], setting.l2, kinds)
            selected = winner if method == "Replay gate" else next(iter(candidates), None)
            if selected:
                engine.active_adapter = ("simulated", candidates[selected][0])
            if any(report["reasons"] == ["fit_failed"] for report in reports.values()):
                raise RuntimeError("candidate fit failed during experiment")
            last_fitted = len(labels)
    return checkpoints


def metrics(rows):
    actual = [truth for truth, _, _ in rows]
    output = [predicted for _, predicted, _ in rows]
    f1 = []
    for action in ACTIONS:
        denominator = actual.count(action) + output.count(action)
        f1.append(2 * sum(a == p == action for a, p, _ in rows) / denominator if denominator else 0)
    silent = actual.count("silent")
    active = len(rows) - silent
    return (
        sum(a == p for a, p, _ in rows) / len(rows),
        mean(f1),
        sum(a == "silent" and p != "silent" for a, p, _ in rows) / silent if silent else 0,
        sum(a != "silent" and p == "silent" for a, p, _ in rows) / active if active else 0,
        mean(-log(max(1e-15, probability)) for _, _, probability in rows),
    )


def interval(samples):
    center = mean(samples)
    width = 2.3646242516 * stdev(samples) / sqrt(len(samples))
    return center, center - width, center + width


def fmt(samples, multiplier=100, digits=2):
    value, low, high = (number * multiplier for number in interval(samples))
    return f"{value:.{digits}f} [{low:.{digits}f}, {high:.{digits}f}]"


def samples(results, methods, checkpoint, personas):
    return [
        metrics([row for user in personas for row in results[seed][user][methods][checkpoint][0]])
        for seed in SEEDS
    ]


def result_table(results, checkpoint, group):
    lines = ["| Method | Accuracy (%) | Macro F1 (%) | False interruptions (%) | Missed reminders (%) | Log loss |",
             "|---|---:|---:|---:|---:|---:|"]
    for method in METHODS:
        values = samples(results, method, checkpoint, group)
        cells = [fmt(series) if i < 4 else fmt(series, 1, 3) for i, series in enumerate(zip(*values, strict=True))]
        lines.append(f"| {method} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def contrasts(result, checkpoint):
    base = samples(result, "Base", checkpoint, range(4))
    gate = samples(result, "Replay gate", checkpoint, range(4))
    base_control = samples(result, "Base", checkpoint, [4])
    gate_control = samples(result, "Replay gate", checkpoint, [4])
    return (
        [b[2] - g[2] for b, g in zip(base, gate, strict=True)],
        [g[0] - b[0] for b, g in zip(base, gate, strict=True)],
        [g[0] - b[0] for b, g in zip(base_control, gate_control, strict=True)],
        mean(row[2] for row in base),
    )


def plot(results):
    fig, axes = plt.subplots(2, 3, figsize=(13, 7), sharex=True)
    for index, ax in enumerate(axes.flat[:5]):
        for method in METHODS:
            bands = [interval([sample[index] for sample in samples(results, method, day, range(4))])
                     for day in CHECKPOINTS]
            center, low, high = zip(*bands, strict=True)
            line, = ax.plot(CHECKPOINTS, center, marker="o", markersize=4, label=method)
            ax.fill_between(CHECKPOINTS, low, high, color=line.get_color(), alpha=0.1, linewidth=0)
        ax.set_title(METRICS[index], loc="left")
        ax.set_xticks(CHECKPOINTS)
        ax.grid(axis="y", alpha=0.25)
    axes.flat[5].legend(*axes.flat[0].get_legend_handles_labels(), loc="center left", frameon=False)
    axes.flat[5].set_axis_off()
    fig.suptitle("Personal adapter learning curves · Synthetic-user simulation", x=0.08, ha="left")
    fig.supxlabel("Completed sessions before prediction")
    fig.tight_layout(rect=(0, 0.01, 1, 0.95))
    fig.savefig(OUTPUT / "learning-curves.png", dpi=170)
    plt.close(fig)


def report(results):
    main = results[next(iter(VARIANTS))]
    false_change, accuracy, control, base_false = contrasts(main, 10)
    relative = mean(false_change) / base_false if base_false else 0
    base_by_seed = samples(main, "Base", 10, range(4))
    relative_draws = [
        relative + (difference - relative * base[2]) / base_false
        for difference, base in zip(false_change, base_by_seed, strict=True)
    ] if base_false else [0.0] * len(false_change)
    met = relative >= 0.30 and mean(accuracy) > 0 and mean(control) >= -0.01
    report = [
        "# 个人适配器结果",
        "",
        "**合成用户模拟。** 数字为 8 个种子的均值及 95% Student t 置信区间。每个种子包含四类非对照用户和一类对照用户。",
        "",
        "## 预设判定",
        "",
        f"**{'达标' if met else '未达标'}。** 完成 10 段后，闸门策略的非对照误打扰率相对底座下降 "
        f"{fmt(relative_draws)}%（比例区间用配对种子的 delta method 估计）。误打扰率下降 "
        f"{fmt(false_change)} 个百分点，非对照一致率变化 "
        f"{fmt(accuracy)} 个百分点，对照一致率变化 {fmt(control)} 个百分点。",
        "",
        "## 第 11 段预测",
        "",
        "### 四类非对照汇总",
        "",
        result_table(main, 10, range(4)),
        "",
        "### 对照用户",
        "",
        result_table(main, 10, [4]),
        "",
        "### 第 10 段后累计的有效标注",
        "",
        "| 合成用户 | 线性 | 残差树 | 闸门 | 闸门每个种子的条数 |",
        "|---|---:|---:|---:|---|",
    ]
    for user, name in enumerate(PERSONAS):
        counts = [[main[seed][user][method][10][1] for seed in SEEDS] for method in METHODS[2:5]]
        counts_text = ", ".join(map(str, counts[-1]))
        report.append(f"| {name} | " + " | ".join(fmt(item, 1, 1) for item in counts) + f" | {counts_text} |")
    report.extend(["", "### 第 11 段各用户的变化", "",
                   "| 合成用户 | 闸门一致率（%） | 闸门误打扰率（%） | 一致率变化（百分点） | 误打扰下降（百分点） |",
                   "|---|---:|---:|---:|---:|"])
    for user, name in enumerate(PERSONAS):
        base = samples(main, "Base", 10, [user])
        gate = samples(main, "Replay gate", 10, [user])
        agreement = [g[0] - b[0] for b, g in zip(base, gate, strict=True)]
        interruption = [b[2] - g[2] for b, g in zip(base, gate, strict=True)]
        report.append(f"| {name} | {fmt([g[0] for g in gate])} | {fmt([g[2] for g in gate])} | "
                      f"{fmt(agreement)} | {fmt(interruption)} |")
    report.extend([
        "",
        "## 学习曲线",
        "",
        "![合成用户的五项学习曲线](learning-curves.png)",
        "",
        "曲线为四类非对照用户汇总，阴影为种子间 95% 置信区间。硬规则禁止推理时以实际静默的一点分布计算对数损失。",
        "",
        "## 稳健性",
        "",
        "表中的误打扰变化为「底座减闸门」，一致率变化为「闸门减底座」，单位均为百分点。",
        "",
        "| 设定 | 已学段数 | 非对照误打扰下降 | 非对照一致率变化 | 对照一致率变化 |",
        "|---|---:|---:|---:|---:|",
    ])
    for description, result in results.items():
        for day in CHECKPOINTS:
            changes = contrasts(result, day)[:3]
            report.append(f"| {description} | {day} | " + " | ".join(fmt(item) for item in changes) + " |")
    report.extend([
        "",
        "## 局限",
        "",
        "模拟的隐藏偏好由五条设定规则给出。提醒反馈只在系统实际发出动作后可见，"
        "自评能提供「愿意接受某个提醒」的信号。稀有动作和单段会话中的样本数有限，"
        "各策略触发的间隔和上限不同。区间反映种子差异，结论适用于该模拟设置。",
        "",
        "第 11 段的汇总改善主要来自深度专注型。空气敏感型的平均一致率下降，差值区间跨过零。"
        "偏好切换后，闸门策略在第 41 段的一致率仍低于底座。关闭自评的变体中，对照用户第 11 段"
        "一致率的平均降幅超过 1 个百分点。",
        "",
        "结果使用修正树残差预测精度后的完整重跑。零树残差按与底座相同的精度比较，"
        "防止舍入误差影响严格回放闸门。假设、模拟设置与达标门槛沿用预先登记的方案。",
        "",
        "## 复现",
        "",
        "从仓库根目录运行 `uv run --locked --extra model --extra plots python data/personas-v1/run.py`。"
        "该命令生成图、[完整聚合指标](metrics.csv)及此报告的合成结果。真实会话口径独立保存在报告末节。",
    ])
    destination = OUTPUT / "RESULTS.md"
    if destination.exists():
        _, separator, real = destination.read_text(encoding="utf-8").partition("\n## 真实会话回放")
        if separator:
            report.extend(["", "## 真实会话回放" + real.rstrip()])
    destination.write_text("\n".join(report) + "\n", encoding="utf-8")


def write_metrics(results):
    metric_columns = [
        f"{metric.lower().replace(' ', '_')}_{stat}"
        for metric in METRICS
        for stat in ("mean", "ci_low", "ci_high")
    ]
    with (OUTPUT / "metrics.csv").open("w", encoding="utf-8", newline="") as destination:
        writer = csv.writer(destination, lineterminator="\n")
        writer.writerow([
            "setting", "completed_sessions", "persona", "method", *metric_columns,
            *(f"labels_{seed}" for seed in SEEDS),
            *(f"adapter_{seed}" for seed in SEEDS),
        ])
        for name, result in results.items():
            for day in CHECKPOINTS:
                for user, persona in enumerate(PERSONAS):
                    for method in METHODS:
                        values = samples(result, method, day, [user])
                        estimates = [
                            f"{stat:.10g}"
                            for series in zip(*values, strict=True)
                            for stat in interval(series)
                        ]
                        sessions = [result[seed][user][method][day] for seed in SEEDS]
                        writer.writerow([name, day, persona, method, *estimates,
                                         *(session[1] for session in sessions),
                                         *(session[2] for session in sessions)])


def main():
    model, reason = load_decision_model()
    if model is None:
        raise SystemExit(f"Could not load frozen decision model: {reason}")
    config = load_config()
    results = {}
    for name, setting in VARIANTS.items():
        results[name] = {
            seed: {
                user: {
                    method: run_method(model, config, sessions, method, setting)
                    for method in METHODS
                }
                for user in range(len(PERSONAS))
                for sessions in [list(make_sessions(seed, user, setting.shift))]
            }
            for seed in SEEDS
        }
        print(f"Completed {name}", flush=True)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    report(results)
    plot(results[next(iter(VARIANTS))])
    write_metrics(results)


if __name__ == "__main__":
    main()
