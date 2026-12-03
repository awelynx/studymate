"""Render the result tables from the retained evaluation data."""

import argparse
import csv
import json
from pathlib import Path
import re


MODELS = {
    "majority": "多数类", "tree_full": "单树不限深", "tree_limited": "单树限深",
    "forest": "随机森林", "xgb": "XGBoost", "hist": "HistGradientBoosting",
    "logreg": "L2 逻辑回归", "logreg_bins": "L2 + 分箱", "logreg_pairs": "L2 + 分箱 + 交互",
    "mlp": "MLP",
}
SPLITS = ("test", "test_boundary", "test_shift", "test_rare")
CLASSES = ("安静", "通风", "短休", "收尾", "自查")
SIZES = (200, 500, 1000, 2000, 4800)


def rate(count):
    hits, total = count
    return hits / total if total else 0


def percent(value):
    return f"{100 * value:.2f}%"


def fraction(count):
    return "/".join(map(str, count))


def counted(count):
    return f"{percent(rate(count))} ({fraction(count)})" if count[1] else "未定义 (0/0)"


def name(key):
    method, group = key.split("/")
    return MODELS[method], "比值" if group == "derived" else "原始"


def read(path):
    return json.loads(path.read_text())


def table(headers, rows):
    lines = [headers, ["---"] * len(headers), *rows]
    return "\n".join("| " + " | ".join(map(str, row)) + " |" for row in lines)


def outcomes(selection, evaluation):
    lines = []
    for key, config in selection["models"].items():
        scores = evaluation["scores"][key]
        main, rare = scores["test"], scores["test_rare"]
        accuracy_f1 = [f"{percent(scores[s]['accuracy'])} / {scores[s]['macro_f1']:.4f}" for s in SPLITS]
        lines.append([
            *name(key), percent(config["val"]["accuracy"]), *accuracy_f1,
            percent(min(map(rate, main["recall"]))), fraction(main["recall"][4]),
            f"{fraction(rare['precision'][4])} / {fraction(rare['recall'][4])}",
            percent(rate(main["false_interrupt"])), percent(rate(main["missed_suggestion"])),
            "通过" if key in evaluation["passed"] else "未过",
        ])
    return table(
        ["方法", "特征", "val 准确率", *SPLITS, "test 最低召回", "test 自查召回",
         "rare 自查 P / R", "test 误打扰", "test 漏建议", "门槛"], lines,
    )


def learning_table(csv_rows):
    data = {(row["model"], int(row["n"])): row for row in csv_rows}
    keys = list(dict.fromkeys(row["model"] for row in csv_rows))
    rows = []
    for key in keys:
        outcomes_by_n = [data[key, n] for n in SIZES]
        values = [
            f"{percent(float(row['accuracy']))} / {float(row['macro_f1']):.4f}" for row in outcomes_by_n
        ]
        hits = [row["n"] for row in outcomes_by_n if float(row["accuracy"]) >= 0.99]
        rows.append([*name(key), *values, hits[0] if hits else "未出现"])
    return table(["方法", "特征", *SIZES, "首个 ≥99% 的测点"], rows)


def costs(selection, evaluation):
    rows = [
        [*name(key), f"{config['model_bytes']:,}", f"{evaluation['costs'][key]['latency_us']:.2f}",
         f"{config['train_seconds']:.4f}"]
        for key, config in selection["models"].items()
    ]
    return table(["方法", "特征", "模型（字节）", "中位延迟（µs）", "最终拟合（秒）"], rows)


def robustness(result):
    rows = []
    for key in result["selected"]:
        summary = result["scores"][key]["summary"]
        cells = [f"{100 * summary[s]['mean']:.3f}% ± {100 * summary[s]['std']:.3f} pp" for s in SPLITS]
        rows.append([*name(key), *cells])
    return table(["方法", "特征", *SPLITS], rows)


def errors(counts):
    keys = sorted(set().union(*counts.values()))
    rows = [[key, counts["test"].get(key, 0), counts["test_boundary"].get(key, 0)] for key in keys]
    return table(
        ["错例分组", "test", "test_boundary"],
        rows + [["合计", sum(counts["test"].values()), sum(counts["test_boundary"].values())]],
    )


def class_table(scores, models, split):
    rows = []
    for key in models:
        value = scores[key][split]
        metrics = [
            f"{counted(p)}<br>{counted(r)}"
            for p, r in zip(value["precision"], value["recall"], strict=True)
        ]
        matrix = "<br>".join("`" + str(item) + "`" for item in value["confusion_matrix"])
        rows.append([
            *name(key), percent(value["accuracy"]), f"{value['macro_f1']:.4f}", *metrics,
            counted(value["false_interrupt"]), counted(value["missed_suggestion"]), matrix,
        ])
    return table(["方法", "特征", "准确率", "宏 F1", *CLASSES, "误打扰", "漏建议", "混淆矩阵"], rows)


def gap_table(scores, models):
    rows = []
    for key in models:
        main = scores[key]["test"]
        for split in ("test_boundary", "test_shift"):
            shifted = scores[key][split]
            difference = shifted["accuracy"] - main["accuracy"]
            if abs(difference) <= 0.02000000000001:
                continue
            main_weights = [n for _, n in main["recall"]]
            shift_weights = [n for _, n in shifted["recall"]]
            main_recall = list(map(rate, main["recall"]))
            shift_recall = list(map(rate, shifted["recall"]))
            mixture = sum(
                (b / sum(shift_weights) - a / sum(main_weights)) * r
                for a, b, r in zip(main_weights, shift_weights, main_recall, strict=True)
            )
            contribution = [
                n / sum(shift_weights) * (b - a)
                for a, b, n in zip(main_recall, shift_recall, shift_weights, strict=True)
            ]
            index = max(range(len(CLASSES)), key=lambda i: abs(contribution[i]))
            rows.append([
                *name(key), split, f"{100 * difference:+.2f}", f"{100 * mixture:+.2f}",
                f"{100 * sum(contribution):+.2f}",
                f"{CLASSES[index]} {100 * contribution[index]:+.2f}" if contribution[index] else "0.00",
            ])
    return table(["方法", "特征", "集合", "总差", "类占比项", "类内召回项", "最大类内贡献"], rows)


def render(args):
    selection = read(args.results / "selection.json")
    evaluation = read(args.results / "evaluation.json")
    with (args.results / "learning.csv").open() as source:
        learning = list(csv.DictReader(source))
    sections = {
        "outcomes": outcomes(selection, evaluation),
        "learning": learning_table(learning),
        "costs": costs(selection, evaluation),
        "robustness": robustness(read(args.results / "robustness.json")),
        "errors": errors(read(args.results / "error_counts.json")),
    }
    report = args.report.read_text()
    for key, content in sections.items():
        pattern = rf"(<!-- {key} -->).*?(<!-- /{key} -->)"
        report, count = re.subn(pattern, lambda m: f"{m[1]}\n\n{content}\n\n{m[2]}", report, flags=re.S)
        assert count == 1, key
    args.report.write_text(report)
    details = [
        "# 第二轮逐类指标",
        "每个类别单元格先精确率，再召回率。混淆矩阵行是真值，列是预测，类别顺序为安静、通风、短休、收尾、自查。"
        "分母为零时表中写未定义，计算固定五类宏 F1 时对应 F1 记 0。",
    ]
    for split in SPLITS:
        details.extend([
            f"## `{split}`",
            class_table(evaluation["scores"], selection["models"], split),
        ])
    details.extend([
        "## 相对 test 的准确率差距超过 2 个百分点的组合",
        "单位为百分点。类占比项将 test 各类召回固定，只替换标签占比。"
        "类内召回项再换成该集合的各类召回。这个分解用于描述差距。",
        gap_table(evaluation["scores"], selection["models"]),
    ])
    (args.results / "DETAILS.md").write_text("\n\n".join(details) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, default=Path("results"))
    parser.add_argument("--report", type=Path, default=Path("REPORT.md"))
    render(parser.parse_args())
