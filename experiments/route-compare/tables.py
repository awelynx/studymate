"""Print the published tables and error IDs from raw experiment results."""

import argparse
import csv
import json
from pathlib import Path


NAMES = {
    "majority": "1 多数类",
    "rule": "2 手写规则",
    "logreg": "3 L2 多项逻辑回归",
    "boosting": "4 梯度提升树",
    "tabpfn": "5 TabPFN v2",
    "kev": "6 Kev-0.8B · MLX",
    "logreg_kev": "7 L2 逻辑回归 + Kev 概率",
}
FACTORS = {
    "co2": "CO₂",
    "energy": "精力",
    "elapsed_min": "已学习时长",
    "decline_recency": "拒绝次数与距上次拒绝",
    "hist_accept": "历史接受度",
}


def markdown(headers, rows):
    print("| " + " | ".join(headers) + " |")
    print("| " + " | ".join("---" for _ in headers) + " |")
    for row in rows:
        print("| " + " | ".join(row) + " |")
    print()


def total(data):
    rows = []
    actions = data["actions"]
    for method, name in NAMES.items():
        if method in data["skipped"]:
            rows.append([name, "跳过"] + ["—"] * (4 + len(actions)))
            continue
        row = data["metrics"][method]
        stats = row["repeat_summary"]
        fixed = row["full_sample"] is not None

        def pct(key, i=None):
            mean, sd = stats[key]["mean"], stats[key]["sd"]
            if i is not None:
                mean, sd = mean[i], sd[i]
            return f"{mean * 100:.1f}" if fixed else f"{mean * 100:.1f} ± {sd * 100:.1f}"

        row = [name, "全量 60" if fixed else "10 次 OOF"]
        row.extend(pct(k) for k in ("accuracy", "macro_f1", "false_interrupt", "missed_suggestion"))
        row.extend(f"{pct('precision', i)} / {pct('recall', i)}" for i in range(len(actions)))
        rows.append(row)
    markdown(["方法", "口径", "准确率", "宏 F1", "误打扰", "漏建议", *actions], rows)


def matrices(data):
    print("```text")
    for method, name in NAMES.items():
        if method in data["metrics"]:
            result = data["metrics"][method]
            print(name)
            if result["full_sample"] is not None:
                for row in result["full_sample"]["matrix"]:
                    print(" ".join(f"{item:>9}" for item in row))
            else:
                matrix = result["repeat_summary"]["matrix"]
                for mean, sd in zip(matrix["mean"], matrix["sd"]):
                    print(" ".join(f"{m:4.1f}±{s:3.1f}" for m, s in zip(mean, sd)))
    print("```\n")


def sensitivity(rows, methods):
    table = []
    for factor, name in FACTORS.items():
        cells = []
        for method in methods:
            group = [row for row in rows if row["factor"] == factor and row["method"] == method]
            changed = sum(row["changed"] == "True" for row in group)
            assessed = sum(bool(row["direction_matches"]) for row in group)
            matches = sum(row["direction_matches"] == "True" for row in group)
            if not group:
                cells.append("—")
            else:
                direction = f"{matches}/{assessed}" if assessed else "—"
                cells.append(f"{changed}/{len(group)} · {direction}")
        table.append([name, *cells])
    markdown(["单条件变化", *(NAMES[method] for method in methods)], table)


def latency(kev):
    if not kev:
        markdown(["模型", "状态"], [[NAMES["kev"], "无运行数据"]])
        return
    m = kev["measurements"]
    repeated = m["repeat_outputs"]
    same_action = len({row["action"] for row in repeated}) == 1
    max_delta = max(max(row["probabilities"][action] for row in repeated)
                    - min(row["probabilities"][action] for row in repeated)
                    for action in repeated[0]["probabilities"])
    markdown(["项目", "Kev-0.8B · MLX"], [
        ["热运行单次中位数", f"{m['warm_median_ms']:.2f} ms（{m['warm_count']} 次）"],
        ["热运行单次 p95", f"{m['warm_p95_ms']:.2f} ms"],
        ["冷启动至就绪", f"{m['cold_process_to_ready_ms']:.2f} ms"],
        ["冷启动后首条 HTTP 判断", f"{m['cold_request']['http_ms']:.2f} ms"],
        ["冷启动至首条判断返回", f"{m['cold_process_to_answer_ms']:.2f} ms"],
        ["服务进程就绪 RSS", f"{m['ready_rss_kib'] / 1024:.1f} MiB"],
        ["服务进程采样峰值 RSS", f"{m['sampled_peak_rss_kib'] / 1024:.1f} MiB"],
        [f"同一输入重复 5 次（{m['repeat_id']}）",
         f"{'动作一致' if same_action else '动作有变化'}，"
         f"{' / '.join(row['action'] for row in repeated)}，概率最大差 {max_delta:.6f}"],
    ])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--results", type=Path, default=Path(__file__).resolve().parent / "results")
    results = parser.parse_args().results
    data = json.loads((results / "metrics.json").read_text())
    with (results / "sensitivity.csv").open(newline="") as handle:
        sensitivity_rows = list(csv.DictReader(handle))
    kev = json.loads((results / "kev.json").read_text()) if "kev" in data["metrics"] else None
    total(data)
    matrices(data)
    sensitivity(sensitivity_rows, ["rule", "logreg", "kev"])
    latency(kev)
    for key, ids in data["mistakes"].items():
        if key != "by_card":
            print(f"{key} = {', '.join(ids) or '无'}")
    accuracy = data["boosting_train_accuracy"]
    print(f"boosting_train_accuracy = {accuracy['mean'] * 100:.1f} ± {accuracy['sd'] * 100:.1f}")
