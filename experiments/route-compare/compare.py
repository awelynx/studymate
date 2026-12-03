"""Repeated stratified out-of-fold comparison for the StudyMate design cards."""

import argparse
from collections import Counter
import csv
import hashlib
import json
from pathlib import Path
import traceback
import warnings

import numpy as np
import sklearn
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import GradientBoostingClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, confusion_matrix, precision_recall_fscore_support
from sklearn.model_selection import StratifiedKFold
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import OneHotEncoder, OrdinalEncoder, StandardScaler
from threadpoolctl import threadpool_limits

from conditions import ACTIONS, CATEGORICAL, INPUT, NUMERIC, direction, hand_rule, perturbations, read_cards


SEEDS = range(20261201, 20261211)
N_ACTIONS = len(ACTIONS)
NUM_INDICES = list(range(len(NUMERIC)))
N_FEATURES = len(NUMERIC) + len(CATEGORICAL)
CAT_INDICES = list(range(len(NUMERIC), N_FEATURES))
KEV_INDICES = list(range(N_FEATURES, N_FEATURES + N_ACTIONS))


def features(cards):
    return np.array([[card[key] for key in NUMERIC + CATEGORICAL] for card in cards], dtype=object)


def estimator(method, seed, checkpoint=None):
    if method == "tabpfn":
        from tabpfn import TabPFNClassifier

        transform = ColumnTransformer([
            ("numeric", "passthrough", NUM_INDICES),
            ("categorical", OrdinalEncoder(handle_unknown="use_encoded_value", unknown_value=-1), CAT_INDICES),
        ])
        return make_pipeline(transform, TabPFNClassifier(
            model_path=checkpoint, device="mps", categorical_features_indices=CAT_INDICES, random_state=seed,
        ))

    numeric = make_pipeline(SimpleImputer(strategy="median", add_indicator=True), StandardScaler())
    model = LogisticRegression(C=1, l1_ratio=0.0, solver="lbfgs", max_iter=1_000)
    if method == "boosting":
        numeric = SimpleImputer(strategy="median", add_indicator=True)
        model = GradientBoostingClassifier(random_state=seed)
    columns = [
        ("numeric", numeric, NUM_INDICES),
        ("categorical", OneHotEncoder(handle_unknown="ignore", sparse_output=False), CAT_INDICES),
    ]
    if method == "logreg_kev":
        columns.append(("kev_probabilities", StandardScaler(), KEV_INDICES))
    return make_pipeline(ColumnTransformer(columns), model)


def fit_repeated(method, x, y, splits, checkpoint=None):
    all_predictions, train_accuracies = [], []
    for seed, folds in splits.items():
        predictions = np.empty(len(y), dtype=object)
        for train, test in folds:
            model = estimator(method, seed, checkpoint)
            model.fit(x[train], y[train])
            predictions[test] = model.predict(x[test])
            if method == "boosting":
                train_accuracies.append(accuracy_score(y[train], model.predict(x[train])))
        all_predictions.append(predictions)
        if method == "tabpfn":
            print(f"TabPFN complete seed {seed}", flush=True)
    return np.array(all_predictions), train_accuracies


def metrics(y, pred):
    precision, recall, f1, support = precision_recall_fscore_support(y, pred, labels=ACTIONS, zero_division=0)
    matrix = confusion_matrix(y, pred, labels=ACTIONS)
    return {
        "accuracy": float(np.mean(y == pred)),
        "macro_f1": float(f1.mean()),
        "precision": precision,
        "recall": recall,
        "support": support,
        "false_interrupt": float(matrix[0, 1:].sum() / matrix[0, :].sum()),
        "missed_suggestion": float(matrix[1:, 0].sum() / matrix[1:, :].sum()),
        "matrix": matrix,
    }


def summary(rows):
    return {
        key: {"mean": np.mean([row[key] for row in rows], axis=0),
              "sd": np.std([row[key] for row in rows], axis=0)}
        for key in rows[0]
    }


def metric_runs(y, pred, splits, static):
    repeats = [metrics(y, row) for row in pred]
    folds = [{"seed": seed, "fold": f, **metrics(y[idx], row[idx])}
             for row, (seed, split) in zip(pred, splits.items())
             for f, (_, idx) in enumerate(split, 1)]
    fold_metrics = [{k: value for k, value in row.items() if k not in {"seed", "fold"}} for row in folds]
    return {
        "full_sample": repeats[0] if static else None,
        "repeat_summary": summary(repeats),
        "repeat_metrics": dict(zip(splits, repeats)),
        "fold_summary": summary(fold_metrics),
        "fold_metrics": folds,
    }


def sensitivity(cards, kev):
    """Fit #3 once with the same pipeline for paired probes, outside the accuracy evaluation."""
    variants = list(perturbations(cards))
    model = estimator("logreg", SEEDS[0]).fit(features(cards), [card["label"] for card in cards])
    original = model.predict(features([card for card, _, _ in variants]))
    perturbed = model.predict(features([changed for _, _, changed in variants]))
    rows = []
    for i, (card, factor, changed) in enumerate(variants):
        pairs = {"rule": (hand_rule(card), hand_rule(changed)), "logreg": (original[i], perturbed[i])}
        if kev is not None:
            pairs["kev"] = (kev["original"][card["id"]]["action"],
                            kev["perturbations"][f"{card['id']}:{factor}"]["action"])
        fields = ("declines", "min_since_decline") if factor == "decline_recency" else (factor,)
        for method, (before, after) in pairs.items():
            rows.append({
                "card": card["id"], "factor": factor, "method": method,
                "condition_before": json.dumps({key: card[key] for key in fields}),
                "condition_after": json.dumps({key: changed[key] for key in fields}),
                "action_before": before, "action_after": after, "changed": before != after,
                "direction_matches": direction(card, changed, factor, before, after),
            })
    return rows


def write_csv(path, rows):
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def json_default(value):
    return value.tolist() if isinstance(value, np.ndarray) else value.item()


def run(cards_path, output, kev, checkpoint):
    cards = read_cards(cards_path)
    y = np.array([card["label"] for card in cards], dtype=object)
    x = features(cards)
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="The least populated class in y has only.*")
        splits = {seed: list(StratifiedKFold(5, shuffle=True, random_state=seed).split(x, y)) for seed in SEEDS}
    print("Five stratified folds per seed. selfcheck (2) and wrapup (3) are absent from some test folds.")
    static = {"majority": ["silent"] * len(cards), "rule": [hand_rule(card) for card in cards]}
    if kev is not None:
        static["kev"] = [kev["original"][card["id"]]["action"] for card in cards]
    predictions = {name: np.tile(pred, (len(splits), 1)) for name, pred in static.items()}
    predictions["logreg"], _ = fit_repeated("logreg", x, y, splits)
    predictions["boosting"], train_scores = fit_repeated("boosting", x, y, splits)
    if kev is not None:
        prob = [[kev["original"][card["id"]]["probabilities"][label] for label in ACTIONS] for card in cards]
        predictions["logreg_kev"], _ = fit_repeated("logreg_kev", np.column_stack((x, prob)), y, splits)
    skipped = {}
    if checkpoint is None:
        skipped["tabpfn"] = "No local TabPFN checkpoint was passed."
    else:
        try:
            predictions["tabpfn"], _ = fit_repeated("tabpfn", x, y, splits, checkpoint.resolve(strict=True))
        except Exception as error:
            traceback.print_exc()
            skipped["tabpfn"] = f"{type(error).__name__}: {error}"
    if kev is None:
        skipped.update(kev="No local Kev score file was passed.", logreg_kev="Requires Kev probabilities.")

    results = {
        "actions": ACTIONS,
        "cards_sha256": hashlib.sha256(cards_path.read_bytes()).hexdigest(),
        "sklearn": sklearn.__version__,
        "skipped": skipped,
        "metrics": {method: metric_runs(y, pred, splits, method in static)
                    for method, pred in predictions.items()},
        "boosting_train_accuracy": {"mean": np.mean(train_scores), "sd": np.std(train_scores)},
    }
    forecast_rows = []
    for r, (seed, folds) in enumerate(splits.items()):
        for f, (_, idx) in enumerate(folds, 1):
            for i in idx:
                forecast_rows.append({"seed": seed, "fold": f, "card": cards[i]["id"], "label": y[i],
                                      **{method: preds[r, i] for method, preds in predictions.items()}})

    consensus = {method: [max(ACTIONS, key=Counter(column).__getitem__) for column in preds.T]
                 for method, preds in predictions.items()}
    results["mistakes"] = {
        "rule": [card["id"] for i, card in enumerate(cards) if static["rule"][i] != y[i]],
        "all_methods_all_repeats": [
            card["id"] for i, card in enumerate(cards) if all(np.all(pred[:, i] != y[i]) for pred in predictions.values())
        ],
        "all_methods_consensus": [card["id"] for i, card in enumerate(cards)
                                  if all(pred[i] != y[i] for pred in consensus.values())],
        "by_card": {card["id"]: {"label": y[i], **{method: pred[i] for method, pred in consensus.items()}}
                    for i, card in enumerate(cards)},
    }
    with (output / "metrics.json").open("w") as handle:
        json.dump(results, handle, indent=2, default=json_default)
        handle.write("\n")
    write_csv(output / "predictions.csv", forecast_rows)
    write_csv(output / "sensitivity.csv", sensitivity(cards, kev))
    print(f"Completed methods: {', '.join(predictions)}. Skipped: {skipped}.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--cards", default=INPUT / "cards-labeled.jsonl", type=Path)
    parser.add_argument("--results", default=Path(__file__).resolve().parent / "results", type=Path)
    parser.add_argument("--kev", type=Path, help="Local kev.json obtained from kev_bench.py")
    parser.add_argument("--tab-checkpoint", type=Path, help="Only a predownloaded local checkpoint is used")
    args = parser.parse_args()
    args.results.mkdir(parents=True, exist_ok=True)
    kev_results = json.loads(args.kev.read_text()) if args.kev is not None else None
    with threadpool_limits(4):
        run(args.cards, args.results, kev_results, args.tab_checkpoint)
