"""Evaluate already-fitted models and verify the standalone tree."""

from itertools import cycle, islice
import json
import platform
from statistics import mean, median, pstdev
from time import perf_counter_ns

import joblib
import numpy as np

from compare import (
    ACTIONS, ROBUST_SEEDS, TEST_NAMES, TREE_METHODS, error_gaps, fit, load_split, metrics,
    model_path, write_json,
)
from export_tree import create_source


def latency(predict, cards):
    for card in cards[:50]:
        predict(card)
    elapsed = []
    for card in islice(cycle(cards[:100]), 501):
        start = perf_counter_ns()
        predict(card)
        elapsed.append(perf_counter_ns() - start)
    return median(elapsed) / 1000


def stability_metrics(models, splits):
    runs = {
        seed: {
            name: float((model.predict(cards) == labels).mean())
            for name, (_, cards, labels) in splits.items()
        }
        for seed, model in models.items()
    }
    return {
        "runs": runs,
        "summary": {
            name: {
                "mean": mean(result[name] for result in runs.values()),
                "std": pstdev(result[name] for result in runs.values()),
            }
            for name in TEST_NAMES
        },
    }


def evaluate(args):
    manifest = json.loads((args.results / "selection.json").read_text())
    if (args.results / "evaluation.json").exists():
        raise FileExistsError("Final evaluation already exists. Use a fresh results directory to reproduce.")
    models = {key: joblib.load(model_path(args, key)) for key in manifest["ranked"]}
    _, val_cards, _ = load_split(args.data, "val", manifest["hashes"])
    exports, costs = {}, {}
    for key, model in models.items():
        costs[key] = {"latency_us": latency(lambda card: model.predict([card]), val_cards)}
        if manifest["models"][key]["method"] in TREE_METHODS:
            source, structure = create_source(key, model)
            namespace = {}
            exec(compile(source, f"<standalone {key}>", "exec"), namespace)
            predict = namespace["predict"]
            single = [predict(card) for card in val_cards]
            original = [ACTIONS[i] for i in model.predict(val_cards)]
            assert single == original, f"Standalone prediction mismatch on validation: {key}"
            exports[key] = (source, structure, predict)
    print("All choices frozen; tree exports agree on validation. Opening the four holdouts.", flush=True)
    splits = {name: load_split(args.data, name, manifest["hashes"]) for name in TEST_NAMES}
    scores, outputs = {}, {}
    for key, model in models.items():
        outputs[key] = {name: model.predict(cards) for name, (_, cards, _) in splits.items()}
        scores[key] = {
            name: metrics(labels, outputs[key][name]) for name, (_, _, labels) in splits.items()
        }
        print(f"Scored {key}: " + " ".join(
            f"{name}={value['accuracy']:.4f}" for name, value in scores[key].items()
        ), flush=True)

    # This ranking only reports the locked test outcomes. It cannot change any fitted model.
    passed = [
        key for key, result in scores.items() if not any(error_gaps(result["test"], result["test_rare"]))
    ]

    def deployment_rank(key):
        return (
            -scores[key]["test_shift"]["accuracy"],
            key not in exports,
            exports[key][1]["python_bytes"] if key in exports else float("inf"),
            costs[key]["latency_us"],
        )

    passed.sort(key=deployment_rank)
    recommendation = passed[0] if passed else None
    primary = recommendation or manifest["primary"]
    best_tree = next((key for key in passed if key in exports), manifest["best_tree"])
    source, export_info, predict = exports[best_tree]
    _, cards, _ = splits["test"]
    same = sum(predict(card) == ACTIONS[i] for card, i in zip(cards, outputs[best_tree]["test"], strict=True))
    export_info.update({
        "model": best_tree, "test_matching": [same, len(cards)], "latency_us": latency(predict, val_cards),
    })
    (args.results / "exported_tree.py").write_text(source)
    print(f"Pure Python {best_tree}: {same}/{len(cards)} exact prediction matches", flush=True)

    stability = {}
    for key in manifest["robustness"]:
        seeds = {seed: joblib.load(model_path(args, key, seed)) for seed in ROBUST_SEEDS}
        stability[key] = stability_metrics(seeds, splits)
    errors = []
    for name in ("test", "test_boundary"):
        rows, _, labels = splits[name]
        errors.extend(
            {"split": name, "prediction": ACTIONS[predicted], **row}
            for row, label, predicted in zip(rows, labels, outputs[primary][name], strict=True)
            if label != predicted
        )
    with (args.results / "errors.jsonl").open("w") as output:
        for record in errors:
            output.write(json.dumps(record, ensure_ascii=False) + "\n")
    write_json(args.results / "evaluation.json", {
        "actions": ACTIONS, "cpu": platform.processor(), "scores": scores, "costs": costs,
        "passed": passed, "recommendation": recommendation, "error_model": primary,
        "export": export_info, "robustness": stability,
    })
    assert same == len(cards), f"Pure Python export mismatch for {best_tree}"


def complete_robustness(args):
    """Report fixed-seed variance for the passers and closest locked configurations."""
    result = json.loads((args.results / "evaluation.json").read_text())
    manifest = json.loads((args.results / "selection.json").read_text())
    destination = args.results / "robustness.json"
    if destination.exists():
        raise FileExistsError("Robustness results already exist.")
    scores = result["scores"]
    ranked = sorted(scores, key=lambda key: (
        sum(error_gaps(scores[key]["test"], scores[key]["test_rare"])), manifest["ranked"].index(key),
    ))
    candidates = list(dict.fromkeys(result["passed"] + ranked))
    first = candidates[0]
    second = next(key for key in candidates if manifest["models"][key]["method"] != manifest["models"][first]["method"])
    selected = (first, second)
    stability = {key: result["robustness"][key] for key in selected if key in result["robustness"]}
    _, train_cards, train_labels = load_split(args.data, "train", manifest["hashes"])
    _, val_cards, val_labels = load_split(args.data, "val", manifest["hashes"])
    combined_labels = np.concatenate((train_labels, val_labels))
    new_runs = {}
    for key in selected:
        if key in stability:
            print(f"Reusing five previously evaluated seeds for {key}", flush=True)
            continue
        config = manifest["models"][key]
        new_runs[key] = {}
        for seed in ROBUST_SEEDS:
            model, _, _ = fit(config["method"], config["derived"], config["params"], seed,
                              train_cards + val_cards, combined_labels)
            new_runs[key][seed] = model
        print(f"Refit {key} with frozen parameters, seeds {ROBUST_SEEDS}", flush=True)
    if new_runs:
        splits = {name: load_split(args.data, name, manifest["hashes"]) for name in TEST_NAMES}
        for key, models in new_runs.items():
            stability[key] = stability_metrics(models, splits)
    write_json(destination, {"selected": selected, "scores": stability})
