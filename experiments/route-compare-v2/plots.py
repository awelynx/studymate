"""Render the model-selection figures from the frozen experiment results."""

import csv
import json
from collections import defaultdict
from pathlib import Path

import matplotlib

matplotlib.use("Agg")

from matplotlib import pyplot as plt
from matplotlib.colors import PowerNorm
from matplotlib.lines import Line2D
from matplotlib.patches import Patch
from matplotlib.ticker import PercentFormatter


EXPERIMENT = Path(__file__).resolve().parent
RESULTS = EXPERIMENT / "results"
FIGURES = EXPERIMENT.parents[1] / "docs" / "figures"
METHODS = {
    "majority": ("Majority class", "#474D54", "X"),
    "tree_full": ("Unrestricted tree", "#0072B2", "o"),
    "tree_limited": ("Depth-limited tree", "#56B4E9", "v"),
    "forest": ("Random forest", "#007D65", "s"),
    "xgb": ("XGBoost", "#D55E00", "D"),
    "hist": ("HistGradientBoosting", "#7651A8", "^"),
    "logreg": ("L2 logistic regression", "#515E69", "P"),
    "logreg_bins": ("L2 + bins", "#936600", "h"),
    "logreg_pairs": ("L2 + bins + interactions", "#B55085", "p"),
    "mlp": ("MLP", "#287E90", ">"),
}
TESTS = {
    "test": ("Test", ""),
    "test_boundary": ("Boundary", "//"),
    "test_shift": ("Distribution shift", "oo"),
    "test_rare": ("Rare actions", "xx"),
}
OUTLINE = "#303A43"
REFERENCE = "#374151"


def save(fig, name):
    fig.savefig(FIGURES / name, dpi=160, facecolor="white")
    plt.close(fig)


def percent_axis(ax, limits, ticks):
    ax.set(ylim=limits, yticks=ticks)
    ax.yaxis.set_major_formatter(PercentFormatter(xmax=100, decimals=0))
    ax.grid(axis="y", color="#DDE4EA")
    ax.set_axisbelow(True)


def accuracy_by_testset(scores):
    methods = sorted(
        (method for method in METHODS if method != "majority"),
        key=lambda method: -scores[f"{method}/derived"]["test"]["accuracy"],
    )
    labels = {
        "tree_full": "Unrestricted\ntree",
        "tree_limited": "Depth-limited\ntree",
        "forest": "Random\nforest",
        "hist": "HistGradient\nBoosting",
        "logreg": "L2 logistic\nregression",
        "logreg_pairs": "L2 + bins +\ninteractions",
    }
    fig, ax = plt.subplots(figsize=(10, 5.25))
    fig.subplots_adjust(left=0.09, right=0.985, bottom=0.20, top=0.81)
    fig.suptitle("Accuracy across test sets with derived ratios", y=0.97)
    width = 0.19
    handles = []
    for index, (split, (label, hatch)) in enumerate(TESTS.items()):
        ax.bar(
            [x + (index - 1.5) * width for x in range(len(methods))],
            [100 * scores[f"{method}/derived"][split]["accuracy"] for method in methods],
            width=width,
            color=[METHODS[method][1] for method in methods],
            edgecolor=OUTLINE, linewidth=0.6, hatch=hatch,
        )
        handles.append(Patch(facecolor="#E3E8ED", edgecolor=OUTLINE, hatch=hatch, label=label))
    reference = ax.axhline(99, color=REFERENCE, linewidth=1.2, linestyle="--", label="99% reference")
    fig.legend(handles=[*handles, reference], loc="upper center", bbox_to_anchor=(0.5, 0.906), ncols=5)
    ax.set(
        xticks=range(len(methods)),
        xticklabels=[labels.get(method, METHODS[method][0]) for method in methods],
        xlabel="Method", ylabel="Accuracy (%)",
    )
    ax.tick_params(axis="x", labelsize=9)
    percent_axis(ax, (65, 103), [65, 70, 75, 80, 85, 90, 95, 100])
    save(fig, "fig1_accuracy_by_testset.png")


def ratio_features(scores):
    methods = ("tree_full", "forest", "xgb", "hist")
    labels = ("Unrestricted\ntree", "Random\nforest", "XGBoost", "HistGradient\nBoosting")
    fig, axes = plt.subplots(1, 2, figsize=(10, 5.15), sharey=True)
    fig.subplots_adjust(left=0.09, right=0.98, bottom=0.20, top=0.75, wspace=0.15)
    fig.suptitle("Derived ratios improve accuracy under distribution shift", y=0.97)
    feature_handles = [
        Line2D([], [], marker="o", color=OUTLINE, markerfacecolor="white", linestyle="none",
               label="Original features"),
        Line2D([], [], marker="o", color=OUTLINE, linestyle="none", label="With derived ratios"),
    ]
    fig.legend(handles=feature_handles, loc="upper center", bbox_to_anchor=(0.5, 0.905), ncols=2)
    for ax, split, title in zip(axes, ("test", "test_shift"), ("In-distribution test", "Distribution shift test")):
        for index, method in enumerate(methods):
            color = METHODS[method][1]
            original = 100 * scores[f"{method}/original"][split]["accuracy"]
            derived = 100 * scores[f"{method}/derived"][split]["accuracy"]
            left, right = index - 0.16, index + 0.16
            ax.plot([left, right], [original, derived], color=color, linewidth=2)
            ax.scatter(left, original, s=76, facecolor="white", edgecolor=color, linewidth=1.8, zorder=3)
            ax.scatter(right, derived, s=76, color=color, zorder=3)
            if split == "test_shift":
                ax.text(index, 88.6, f"{derived - original:+.2f} pp", color=OUTLINE,
                        fontsize=9, ha="center", va="bottom")
        ax.set(title=title, xticks=range(len(methods)), xticklabels=labels, xlim=(-0.55, 3.55))
        percent_axis(ax, (88, 102), [88, 90, 92, 94, 96, 98, 100, 102])
    axes[0].set_ylabel("Accuracy (%)")
    fig.supxlabel("Method", y=0.045, fontsize=11)
    save(fig, "fig2_ratio_features.png")


def learning_curve():
    curves = defaultdict(list)
    with (RESULTS / "learning.csv").open(newline="", encoding="utf-8") as source:
        for row in csv.DictReader(source):
            method, features = row["model"].split("/")
            curves[method, features].append((int(row["n"]), 100 * float(row["accuracy"])))

    fig, ax = plt.subplots(figsize=(10, 5.8))
    fig.subplots_adjust(left=0.09, right=0.97, bottom=0.30, top=0.87)
    fig.suptitle("Validation accuracy by training set size", y=0.97)
    sizes = sorted({n for points in curves.values() for n, _ in points})
    indexes = {size: index for index, size in enumerate(sizes)}
    for (method, features), points in curves.items():
        name, color, marker = METHODS[method]
        x, y = zip(*sorted(points))
        original = features == "original"
        marker_size = 4.5 if method == "tree_limited" else 7
        ax.plot(
            [indexes[n] for n in x], y, label=f"{name} ({features})", color=color, marker=marker,
            linestyle="--" if original else "-",
            markerfacecolor="white" if original else color, markersize=marker_size,
            linewidth=2.6 if method == "xgb" else 1.8,
        )
    reference = ax.axhline(99, color=REFERENCE, linewidth=1.1, linestyle=":", label="99% reference")
    handles = [
        Line2D([], [], color=color, marker=marker, linewidth=2, label=name)
        for method, (name, color, marker) in METHODS.items()
        if (method, "original") in curves
    ]
    handles.extend([
        Line2D([], [], color=OUTLINE, marker="o", markerfacecolor="white", linestyle="--", label="Original features"),
        Line2D([], [], color=OUTLINE, marker="o", linestyle="-", label="With derived ratios"),
        reference,
    ])
    fig.legend(handles=handles, loc="lower center", bbox_to_anchor=(0.5, 0.025), ncols=4)
    ax.set(
        xticks=range(len(sizes)), xticklabels=[f"{n:,}" for n in sizes],
        xlabel="Training cards (count)", ylabel="Validation accuracy (%)",
    )
    percent_axis(ax, (80, 101), [80, 85, 90, 95, 100])
    save(fig, "fig3_learning_curve.png")


def error_tradeoff(scores):
    positions = {
        "majority": (12, 8), "tree_full": (52, 52), "tree_limited": (52, 31),
        "forest": (28, 17), "xgb": (56, 1), "hist": (69, 87),
        "logreg": (-10, 7), "logreg_bins": (12, 4), "logreg_pairs": (12, 6), "mlp": (13, -3),
    }
    fig, (upper, lower) = plt.subplots(
        2, 1, figsize=(10, 5.8), sharex=True, gridspec_kw={"height_ratios": (1, 4)},
    )
    fig.subplots_adjust(left=0.11, right=0.97, bottom=0.14, top=0.81, hspace=0.08)
    fig.suptitle("Interruption and missed-suggestion rates on the test set", y=0.97)
    for ax in (upper, lower):
        threshold = ax.axvline(1, color=REFERENCE, linewidth=1.1, linestyle="--", label="1% interruption threshold")
    fig.legend(handles=[threshold], loc="upper center", bbox_to_anchor=(0.5, 0.905))
    for method, (name, color, marker) in METHODS.items():
        test = scores[f"{method}/derived"]["test"]
        interruptions, silent = test["false_interrupt"]
        misses, suggestions = test["missed_suggestion"]
        point = (100 * interruptions / silent, 100 * misses / suggestions)
        ax = upper if method == "majority" else lower
        size = 34 if method == "tree_limited" else 76
        ax.scatter(*point, color=color, marker=marker, s=size, edgecolor="white", linewidth=0.7, zorder=4)
        dx, dy = positions[method]
        align_right = method == "logreg"
        ax.annotate(
            name, point, xytext=(dx, dy), textcoords="offset points",
            ha="right" if align_right else "left", va="center", color=OUTLINE,
            fontsize=9 if method == "majority" else 10,
            fontweight="bold" if method == "xgb" else "normal",
            bbox={"facecolor": "white", "edgecolor": "none", "pad": 0.8},
            arrowprops={
                "arrowstyle": "-", "color": color, "linewidth": 0.9, "shrinkA": 2, "shrinkB": 4,
                "relpos": (1 if align_right else 0, 0.5),
            },
        )
    percent_axis(upper, (96, 104), [100])
    percent_axis(lower, (-1, 21), [0, 5, 10, 15, 20])
    upper.spines["bottom"].set_visible(False)
    lower.spines["top"].set_visible(False)
    upper.tick_params(axis="x", bottom=False)
    for ax, edge in ((upper, 0), (lower, 1)):
        ax.plot([0, 1], [edge, edge], transform=ax.transAxes, marker=[(-1, -0.5), (1, 0.5)],
                linestyle="none", markersize=10, markeredgecolor=OUTLINE, markeredgewidth=1, clip_on=False)
    lower.set(xlim=(-0.25, 7.5), xticks=range(8), xlabel="False interruption rate (%)")
    lower.xaxis.set_major_formatter(PercentFormatter(xmax=100, decimals=0))
    fig.supylabel("Missed suggestion rate (%)", x=0.025, y=0.49, fontsize=11)
    save(fig, "fig4_error_rates.png")


def confusion_xgboost(scores, actions):
    model = scores["xgb/derived"]
    matrices = [model[split]["confusion_matrix"] for split in ("test", "test_boundary")]
    pretty = {"silent": "Silent", "ventilate": "Ventilate", "short_rest": "Short\nrest",
              "wrapup": "Wrap up", "selfcheck": "Self-check"}
    labels = [pretty[action] for action in actions]
    column_labels = [label.replace("Wrap up", "Wrap\nup") for label in labels]
    norm = PowerNorm(gamma=0.32, vmin=0, vmax=max(max(row) for matrix in matrices for row in matrix))
    fig, (left, right, bar) = plt.subplots(
        1, 3, figsize=(10, 4.95), gridspec_kw={"width_ratios": (1, 1, 0.045)},
    )
    fig.subplots_adjust(left=0.15, right=0.91, bottom=0.19, top=0.82, wspace=0.34)
    fig.suptitle("XGBoost confusion matrices with derived ratios", y=0.97)
    for ax, matrix, title in zip((left, right), matrices, ("In-distribution test", "Boundary test")):
        image = ax.imshow(matrix, cmap="Oranges", norm=norm)
        ax.set(
            title=title, xticks=range(len(actions)), xticklabels=column_labels,
            yticks=range(len(actions)), yticklabels=labels, xlabel="Predicted action",
        )
        ax.tick_params(axis="both", length=0, labelsize=9)
        for row, counts in enumerate(matrix):
            for col, count in enumerate(counts):
                rgb = image.cmap(norm(count))[:3]
                brightness = sum(channel * weight for channel, weight in zip(rgb, (0.2126, 0.7152, 0.0722)))
                ax.text(col, row, f"{count:,}", ha="center", va="center",
                        color="white" if brightness < 0.52 else OUTLINE)
    left.set_ylabel("True action")
    right.tick_params(labelleft=False)
    fig.colorbar(image, cax=bar, label="Cell count")
    save(fig, "fig5_confusion_xgboost.png")


def main():
    evaluation = json.loads((RESULTS / "evaluation.json").read_text(encoding="utf-8"))
    scores = evaluation["scores"]
    FIGURES.mkdir(parents=True, exist_ok=True)
    with plt.rc_context({
        "font.family": "DejaVu Sans", "font.size": 10, "figure.titlesize": 16,
        "figure.titleweight": "bold", "axes.labelsize": 11, "axes.titlesize": 12,
        "axes.spines.right": False, "axes.spines.top": False, "axes.edgecolor": OUTLINE,
        "text.color": OUTLINE, "axes.labelcolor": OUTLINE, "legend.frameon": False,
        "legend.fontsize": 9,
    }):
        accuracy_by_testset(scores)
        ratio_features(scores)
        learning_curve()
        error_tradeoff(scores)
        confusion_xgboost(scores, evaluation["actions"])


if __name__ == "__main__":
    main()
