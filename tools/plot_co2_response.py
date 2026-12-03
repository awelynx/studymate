"""Plot recorded SCD40 samples without treating cue times as exact breath onset."""

import csv
from datetime import datetime
import json
from pathlib import Path
import statistics

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt


def main():
    folder = Path(Path("data/local/current-co2-recording.txt").read_text().strip())
    with (folder / "readings.csv").open() as stream:
        rows = list(csv.DictReader(stream))
    valid = [r for r in rows if r["status"] == "valid" and r["co2_ppm"]]
    times = [datetime.fromisoformat(r["sample_estimated_utc"]).timestamp() for r in valid]
    values = [float(r["co2_ppm"]) for r in valid]
    if not values:
        raise ValueError("No valid CO2 samples to plot")
    origin = times[0]
    elapsed = [(t - origin) / 60 for t in times]
    reference = [v for t, v in zip(times, values) if 0 <= t - origin <= 40]
    median = statistics.median(reference)
    peak_index = max(range(len(values)), key=values.__getitem__)
    markers = json.loads((folder / "phases.json").read_text())
    move = next(m for m in markers if m["phase"] == "recovery")
    move_s = move["ts_ms"] / 1000
    before = [v for t, v in zip(times, values) if t <= move_s]
    after = [v for t, v in zip(times, values) if t > move_s]
    tail = [v for t, v in zip(times, values) if t >= times[-1] - 30]
    summary = {
        "scenario": "breath-generated local CO2 rise, then ambient relocation to simulate ventilation",
        "data_origin": "real", "scenario_simulated": True,
        "valid_samples": len(valid), "invalid_samples": len(rows) - len(valid),
        "duration_seconds": round(times[-1] - times[0], 1),
        "initial_reference_window_seconds": 40, "initial_reference_samples": len(reference),
        "initial_reference_median_ppm": median,
        "initial_reference_range_ppm": [min(reference), max(reference)],
        "peak_sensor_output_ppm": values[peak_index],
        "peak_estimated_utc": valid[peak_index]["sample_estimated_utc"],
        "last_sample_before_relocation_report_ppm": before[-1] if before else None,
        "first_sample_after_relocation_report_ppm": after[0] if after else None,
        "last_sensor_output_ppm": values[-1], "final_30_seconds_median_ppm": statistics.median(tail),
        "peak_minus_initial_reference_ppm": max(values) - median,
        "boot_ids": sorted({r["boot_id"] for r in valid}),
        "phase_quality_note": "Breath onset was not precisely marked. The first 40-second reference window is retrospective. The curve was already falling before the relocation report; actual relocation may precede that report.",
        "scope": "Qualitative sensor-response demonstration, not room ventilation, air-exchange rate, accuracy calibration or reminder-policy validation.",
    }
    original = folder / "summary.json"
    preserved = folder / "summary_logger_original.json"
    if original.exists() and not preserved.exists():
        original.replace(preserved)
    original.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")

    plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 11})
    fig, ax = plt.subplots(figsize=(12, 6.75), dpi=160)
    fig.patch.set_facecolor("#ffffff")
    fig.subplots_adjust(left=.09, right=.97, top=.83, bottom=.20)
    fig.text(.09, .94, "CO₂ rise and recovery", size=22, weight="bold", color="#163047")
    fig.text(.09, .895, "Real SCD40 readings · simulated ventilation scenario", size=12, color="#526574")
    ax.axvspan(0, 40 / 60, color="#d7e0e8", alpha=.55, label="Initial 40 s reference")
    ax.plot(elapsed, values, color="#2167b0", linewidth=2, marker="o", markersize=3,
            label="Recorded CO₂ samples")
    ax.axhline(1000, linestyle="--", color="#bd6b14", linewidth=1.1,
               label="Project threshold: 1000 ppm")
    ax.axhline(median, linestyle=":", color="#647581", linewidth=1,
               label=f"Initial reference median: {median:g} ppm")
    move_x = (move_s - origin) / 60
    ax.axvline(move_x, linestyle="--", color="#23856b", linewidth=1.3)
    ax.text(move_x + .07, max(values) * .73, "Relocation reported\n(approximate timing)", color="#20745e", size=10)
    ax.annotate(f"Peak output: {max(values):,.0f} ppm", xy=(elapsed[peak_index], max(values)),
                xytext=(elapsed[peak_index] + .35, max(values) * 1.10), color="#163047",
                arrowprops={"arrowstyle": "-", "color": "#6d7e89"}, size=11)
    ax.set(xlabel="Elapsed time (minutes)", ylabel="CO₂ sensor output (ppm)",
           xlim=(0, max(elapsed) + .12), ylim=(0, max(values) * 1.22))
    ax.spines[["top", "right"]].set_visible(False)
    ax.grid(axis="y", color="#e1e7ec", linewidth=.7)
    ax.set_axisbelow(True)
    ax.legend(loc="upper right", frameon=False, fontsize=9)
    fig.text(.09, .09, "Breath onset was not timestamped; relocation is marked from the operator's chat report.",
             size=10, color="#526574")
    fig.text(.09, .055, "Lines connect recorded samples. No smoothing. This is not a room air-exchange measurement.",
             size=10, color="#526574")
    fig.savefig(folder / "co2_response.png", dpi=160)
    fig.savefig(folder / "co2_response.svg")
    plt.close(fig)

    report = f'''# CO₂ 升高与回落：模拟通风场景

数据来自真实 SCD40，场景为呼气提高局部 CO₂、再将探头移到远离呼气源的位置。它用于演示传感器响应；没有测量房间换气率，也没有验证真实开窗通风效果。

![实测曲线](co2_response.png)

| 指标 | 结果 |
| --- | --- |
| 有效样本 | {len(valid)} 条 |
| 无效／网络错误记录 | {len(rows) - len(valid)} 条，原始记录保留 |
| 初始参考值 | 前 40 秒 {len(reference)} 条有效样本的中位数 {median:g} ppm |
| 初始参考范围 | {min(reference):g}–{max(reference):g} ppm |
| 读数峰值 | {max(values):g} ppm |
| 最后读数 | {values[-1]:g} ppm |
| 最后 30 秒中位数 | {statistics.median(tail):g} ppm |

初始参考窗口是事后选取，不能把 CSV 中整个 `baseline` 标签区间当作未受呼气影响的对照。呼气开始时间没有精确标记；曲线在“已移开”消息标记前已经开始下降，实际移开动作也可能早于消息时间。图中竖线是操作报告时间，不是精确测得的物理动作时刻。

原始读数和原阶段标签均未重写，采样时间使用设备数据龄和请求往返时间估计。高值只用于观察输出趋势，不用于气体精度校准。SCD40 厂家公布的精度范围为 400–2000 ppm，本轮峰值高于该范围。[Sensirion 官方规格](https://sensirion.com/products/catalog/SCD40)

视频可标注：**模拟通风场景；CO₂ 为实测；未实际开窗。**

文件：[原始 CSV](readings.csv)、[阶段标记](phases.json)、[汇总](summary.json)、[SVG 曲线](co2_response.svg)。
'''
    (folder / "实验结果.md").write_text(report)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("Artifacts:", folder)


if __name__ == "__main__":
    main()
