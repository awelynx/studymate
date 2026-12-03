"""Calibrate and evaluate the preregistered exploration rule."""

from statistics import mean

from run import MAIN, OUTPUT, SEEDS, ExplorationRun, fmt, make_sessions, metrics, run_method
from studymate.agent.config import load_config
from studymate.agent.decision_model import load_decision_model
from studymate.agent.exploration import CHOICES
from studymate.agent.personal_adapter import WEAK_LABEL

DEVELOPMENT = range(4201, 4209)
THRESHOLDS = (0.05, 0.10, 0.20, 0.30)
CHECKPOINT = 10
TARGET = (2, 3)
NON_CONTROL = (0, 1, 2, 3)
CONTROL = (4,)
ALL = (*NON_CONTROL, *CONTROL)


def simulate(model, config, seeds, method, threshold=None, choice_fraction=0):
    result = []
    for seed in seeds:
        users = []
        for user in ALL:
            questions = {}
            strategy = ExplorationRun(threshold, choice_fraction, seed * 10 + user) if threshold is not None else None
            checkpoints = run_method(model, config, make_sessions(seed, user, shift=False), method, MAIN,
                                     exploration=strategy, question_log=questions)
            history = [target for day in range(CHECKPOINT) for _, target in questions[day]]
            users.append((checkpoints[CHECKPOINT][0], questions[CHECKPOINT], history))
        result.append(users)
    return result


def measurements(results, group):
    observed = []
    for users in results:
        rows = [row for user in group for row in users[user][0]]
        questions = [question for user in group for question in users[user][1]]
        accuracy, f1, _, misses, loss = metrics(rows)
        silent = sum(truth == "silent" for truth, _, _ in rows)
        wrong = sum(truth == "silent" and action != "silent" for truth, action, _ in rows)
        wrong += sum(truth == "silent" for truth, _ in questions)
        observed.append({
            "accuracy": accuracy, "f1": f1, "false_interruptions": wrong / silent if silent else 0,
            "misses": misses, "loss": loss,
            "interruptions": (sum(action != "silent" for _, action, _ in rows) + len(questions)) / len(rows),
            "questions": len(questions) / len(group),
        })
    return observed


def series(results, group, key):
    return [row[key] for row in measurements(results, group)]


def difference(current, previous, group, key):
    return [a - b for a, b in zip(series(current, group, key), series(previous, group, key), strict=True)]


def relative_drop(current, previous, group, key):
    baseline = series(previous, group, key)
    drop = difference(previous, current, group, key)
    baseline_mean = mean(baseline)
    if not baseline_mean:
        return [0.0] * len(baseline)
    ratio = mean(drop) / baseline_mean
    return [ratio + (delta - ratio * old) / baseline_mean for delta, old in zip(drop, baseline, strict=True)]


def criteria(current, gate, base):
    measures = (
        relative_drop(current, gate, TARGET, "misses"),
        difference(current, gate, ALL, "interruptions"),
        difference(current, gate, CONTROL, "accuracy"),
        relative_drop(current, base, NON_CONTROL, "false_interruptions"),
        difference(current, base, NON_CONTROL, "accuracy"),
        difference(current, base, CONTROL, "accuracy"),
    )
    miss_drop, extra, control, false_drop, accuracy, control_vs_base = map(mean, measures)
    passes = (miss_drop >= 0.30, extra <= 0.02, control >= -0.01, false_drop >= 0.30,
              accuracy > 0, control_vs_base >= -0.01)
    return measures, passes


def select(candidates, gate, base):
    checks = {threshold: criteria(candidate, gate, base) for threshold, candidate in candidates.items()}
    passing = [threshold for threshold, (_, passes) in checks.items() if all(passes)]
    within_budget = [threshold for threshold, (_, passes) in checks.items() if passes[1] and passes[2]]
    possible = passing or within_budget
    if not possible:
        return min(candidates), checks
    return min(possible, key=lambda threshold: (mean(series(candidates[threshold], TARGET, "misses")), threshold)), checks


def report(threshold, checks, gate, base, explored, with_choice):
    measures, passes = criteria(explored, gate, base)
    lines = [
        "# 主动探索",
        "",
        "**合成用户模拟。** 使用预登记探索协议的固定种子，结果为八个种子的均值及 95% 区间。",
        "",
        f"**{'达标' if all(passes) else '未达标'}。** 开发集锁定阈值为 {threshold:.2f}。确认集主判定使用语音 yes 只产生弱标注的策略。",
        "",
        "### 第 11 段的确认结果",
        "",
        "| 策略 | 空气敏感漏提醒（%） | 晚间疲惫漏提醒（%） | 两类合计漏提醒（%） | 全部用户总打扰（%） | 每段提问数 | 对照一致率（%） |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    treatments = (("闸门", gate), ("闸门加探索", explored), ("闸门加探索，50% 的 yes 带选择", with_choice))
    for name, data in treatments:
        columns = [
            fmt(series(data, group, key), unit, precision)
            for group, key, unit, precision in (
                ((2,), "misses", 100, 2), ((3,), "misses", 100, 2), (TARGET, "misses", 100, 2),
                (ALL, "interruptions", 100, 2), (ALL, "questions", 1, 3), (CONTROL, "accuracy", 100, 2),
            )
        ]
        lines.append(f"| {name} | " + " | ".join(columns) + " |")
    lines.extend([
        "",
        "### 前 10 段累计的探索反馈",
        "",
        "每个种子合计五位合成用户的探索，区间按种子计算。完整动作标注替代对应的弱标注。",
        "",
        "| 策略 | 提问数 | 静默标注 | 弱标注 | 完整动作标注 |",
        "|---|---:|---:|---:|---:|",
    ])
    for name, data in treatments[1:]:
        histories = [[target for user in users for target in user[2]] for users in data]
        columns = [fmt(counts, 1) for counts in (
            [len(history) for history in histories],
            [history.count("silent") for history in histories],
            [history.count(WEAK_LABEL) for history in histories],
            [sum(target in CHOICES for target in history) for history in histories],
        )]
        lines.append(f"| {name} | " + " | ".join(columns) + " |")
    lines.extend([
        "",
        "### 原指标复核",
        "",
        "| 策略 | 非对照一致率（%） | 宏 F1（%） | 误打扰（%） | 漏提醒（%） | 对数损失 |",
        "|---|---:|---:|---:|---:|---:|",
    ])
    for name, data in (("底座", base), *treatments):
        columns = [fmt(series(data, NON_CONTROL, key), 1 if key == "loss" else 100,
                       3 if key == "loss" else 2)
                   for key in ("accuracy", "f1", "false_interruptions", "misses", "loss")]
        lines.append(f"| {name} | " + " | ".join(columns) + " |")
    lines.extend([
        "",
        "| 预登记门槛 | 主设定 | 结论 |",
        "|---|---:|---|",
    ])
    for label, values, passed in zip((
        "两类漏提醒相对下降 ≥30%（%）", "总打扰增加 ≤2 个百分点", "对照比闸门下降 ≤1 个百分点",
        "非对照误打扰比底座相对下降 ≥30%（%）", "非对照比底座一致率上升（百分点）",
        "对照比底座下降 ≤1 个百分点",
    ), measures, passes, strict=True):
        lines.append(f"| {label} | {fmt(values)} | {'通过' if passed else '未通过'} |")
    selected = "默认关闭" if not all(passes) else "建议启用"
    lines.extend([
        "",
        "### 开发集阈值选择",
        "",
        "| 阈值 | 合计漏提醒相对下降（%） | 总打扰变化（百分点） | 对照一致率变化（百分点） | 全部门槛 |",
        "|---|---:|---:|---:|---|",
    ])
    for value, (development, dev_passes) in checks.items():
        cells = " | ".join(fmt(series) for series in development[:3])
        lines.append(f"| {value:.2f} | {cells} | {'通过' if all(dev_passes) else '未通过'} |")
    lines.extend([
        "",
        f"阈值建议为 {threshold:.2f}，产品结论为{selected}。提问占用整段提醒预算。已发出的探索"
        "计入总打扰，应静默时也计入误打扰。应提醒时，提问仍计作漏提醒。区间反映合成种子差异。",
        "",
        "复现命令为 `uv run --locked --extra model --extra plots python data/personas-v1/run_exploration.py`。",
    ])
    OUTPUT.mkdir(parents=True, exist_ok=True)
    (OUTPUT / "RESULTS-exploration.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    model, reason = load_decision_model()
    if model is None:
        raise SystemExit(f"Could not load frozen decision model: {reason}")
    config = load_config()
    development_base = simulate(model, config, DEVELOPMENT, "Base")
    development_gate = simulate(model, config, DEVELOPMENT, "Replay gate")
    candidates = {}
    for threshold in THRESHOLDS:
        candidates[threshold] = simulate(model, config, DEVELOPMENT, "Replay gate", threshold)
        print(f"Completed development threshold {threshold:.2f}", flush=True)
    threshold, checks = select(candidates, development_gate, development_base)
    print(f"Locked threshold {threshold:.2f}", flush=True)
    gate = simulate(model, config, SEEDS, "Replay gate")
    base = simulate(model, config, SEEDS, "Base")
    explored = simulate(model, config, SEEDS, "Replay gate", threshold)
    with_choice = simulate(model, config, SEEDS, "Replay gate", threshold, 0.5)
    report(threshold, checks, gate, base, explored, with_choice)


if __name__ == "__main__":
    main()
