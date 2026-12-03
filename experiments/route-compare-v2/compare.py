"""StudyMate v2: select on validation data, then evaluate frozen models."""

import argparse
from collections import Counter
import csv
import hashlib
from itertools import product
import json
from pathlib import Path
import platform
from time import perf_counter
import warnings

import joblib
import numpy as np
from scipy.sparse import csr_matrix
import sklearn
from sklearn.base import BaseEstimator, TransformerMixin
from sklearn.compose import ColumnTransformer
from sklearn.dummy import DummyClassifier
from sklearn.ensemble import HistGradientBoostingClassifier, RandomForestClassifier
from sklearn.exceptions import ConvergenceWarning
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import confusion_matrix
from sklearn.neural_network import MLPClassifier
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import OneHotEncoder, PolynomialFeatures, StandardScaler
from sklearn.tree import DecisionTreeClassifier
from threadpoolctl import threadpool_limits
from xgboost import XGBClassifier, __version__ as xgb_version


ACTIONS = ("silent", "ventilate", "short_rest", "wrapup", "selfcheck")
DEFAULT_DATA = Path(__file__).resolve().parents[2] / "data" / "vignettes-v2"
SILENT, SELFCHECK = 0, 4
NUMERIC = (
    "pause_s", "engaged_ratio_10m", "co2_ppm", "co2_slope_10m", "goal_min",
    "elapsed_min", "habit_min", "declines", "min_since_decline", "nudged",
)
CATEGORICAL = ("state", "energy", "hist_accept")
DERIVED = ("elapsed_over_goal", "elapsed_over_habit", "at_goal")
KEYS = set(NUMERIC + CATEGORICAL) | {"id", "label"}
SEED = 42
ROBUST_SEEDS = (43, 44, 45, 46, 47)
CURVE_METHODS = {"tree_full", "tree_limited", "xgb", "logreg", "logreg_pairs"}
CURVE_SIZES = (200, 500, 1000, 2000, 4800)
TEST_NAMES = ("test", "test_boundary", "test_shift", "test_rare")
EXPECTED = dict(zip(("train", "val", *TEST_NAMES), (4800, 1200, 2000, 2000, 2000, 600)))
METHOD_ORDER = (
    "majority", "tree_full", "tree_limited", "forest", "xgb", "hist",
    "logreg", "logreg_bins", "logreg_pairs", "mlp",
)
TREE_METHODS = set(METHOD_ORDER[1:6])


def search_space(method):
    """Fixed before running. Each method has at most 40 configurations across both groups."""
    if method == "majority":
        return [{}]
    if method == "tree_full":
        return [dict(criterion=c) for c in ("gini", "log_loss")]
    if method == "tree_limited":
        return [
            dict(max_depth=d, criterion=c)
            for d, c in product((4, 6, 8, 10, 12, 16), ("gini", "log_loss"))
        ]
    if method == "forest":
        return [
            dict(n_estimators=n, max_depth=d, max_features=f)
            for n, d, f in product((100, 250), (8, 14, None), ("sqrt", 1.0))
        ]
    if method == "xgb":
        return [
            dict(max_depth=d, n_estimators=n, learning_rate=r, min_child_weight=w)
            for d, n, r, w in product((3, 5, 8), (120, 300), (0.08, 0.2), (1,))
        ] + [
            dict(max_depth=d, n_estimators=n, learning_rate=0.12, min_child_weight=0)
            for d, n in product((3, 5, 8), (120, 300))
        ]
    if method == "hist":
        return [
            dict(max_leaf_nodes=d, max_iter=n, learning_rate=r, min_samples_leaf=m)
            for d, n, r, m in product((15, 31), (120, 260), (0.12,), (2, 5, 15))
        ]
    if method == "logreg":
        return [dict(C=c) for c in (0.01, 0.1, 1, 10, 100, 1000)]
    if method in {"logreg_bins", "logreg_pairs"}:
        return [
            dict(n_bins=b, C=c)
            for b, c in product((5, 10, 20), (0.01, 0.1, 1, 10, 100))
        ]
    if method == "mlp":
        return [
            dict(hidden_layer_sizes=h, alpha=a)
            for h, a in product(((16,), (32,), (64,), (16, 16), (32, 32), (64, 32)), (0.0001, 0.01))
        ]
    raise ValueError(method)


class CardFields(TransformerMixin, BaseEstimator):
    def __init__(self, derived=False):
        self.derived = derived

    def fit(self, cards, labels=None):
        return self

    def transform(self, cards):
        rows = []
        for card in cards:
            numbers = [card[key] for key in NUMERIC]
            if self.derived:
                elapsed, goal, habit = (card[key] for key in ("elapsed_min", "goal_min", "habit_min"))
                numbers.extend((elapsed / goal, elapsed / habit, int(elapsed >= goal)))
            rows.append(numbers + [card[key] for key in CATEGORICAL])
        return np.array(rows, dtype=object)


class QuantileBins(TransformerMixin, BaseEstimator):
    """One-hot numeric bins fit on observed values, with a slot for missing."""

    def __init__(self, n_bins=10):
        self.n_bins = n_bins

    def fit(self, values, labels=None):
        probabilities = np.arange(1, self.n_bins) / self.n_bins
        self.cuts_ = []
        for column in np.asarray(values, dtype=float).T:
            observed = column[~np.isnan(column)]
            cuts = np.array([])
            if observed.size:
                cuts = np.unique(np.quantile(observed, probabilities, method="linear"))
                cuts = cuts[cuts > observed.min()]
            self.cuts_.append(cuts)
        return self

    def transform(self, values):
        values = np.asarray(values, dtype=float)
        rows = np.arange(len(values))
        columns = []
        offset = 0
        for column, cuts in zip(values.T, self.cuts_, strict=True):
            indices = np.searchsorted(cuts, column, side="right")
            indices[np.isnan(column)] = len(cuts) + 1
            columns.append(indices + offset)
            offset += len(cuts) + 2
        return csr_matrix(
            (np.ones(values.size), (np.tile(rows, values.shape[1]), np.concatenate(columns))),
            shape=(len(values), offset),
        )


def pipeline(method, derived, params, seed):
    fields = CardFields(derived)
    if method == "majority":
        return make_pipeline(fields, DummyClassifier(strategy="most_frequent"))
    numeric_end = len(NUMERIC) + len(DERIVED) * derived
    options = params.copy()
    n_bins = options.pop("n_bins", None)
    if n_bins:
        numeric = QuantileBins(n_bins)
    else:
        numeric = SimpleImputer(strategy="median", add_indicator=True, keep_empty_features=True)
        if method in {"logreg", "mlp"}:
            numeric = make_pipeline(numeric, StandardScaler())
    columns = ColumnTransformer([
        ("numeric", numeric, list(range(numeric_end))),
        ("categorical", OneHotEncoder(handle_unknown="ignore", sparse_output=bool(n_bins)),
         list(range(numeric_end, numeric_end + len(CATEGORICAL)))),
    ], sparse_threshold=1.0 if n_bins else 0.0)
    if method in {"tree_full", "tree_limited"}:
        model = DecisionTreeClassifier(random_state=seed, **options)
    elif method == "forest":
        model = RandomForestClassifier(random_state=seed, n_jobs=1, **options)
    elif method == "xgb":
        model = XGBClassifier(random_state=seed, tree_method="hist", n_jobs=1, **options)
    elif method == "hist":
        model = HistGradientBoostingClassifier(random_state=seed, early_stopping=False, **options)
    elif method == "mlp":
        model = MLPClassifier(random_state=seed, max_iter=500, **options)
    else:
        model = LogisticRegression(l1_ratio=0, solver="lbfgs", max_iter=1000, **options)
    if method == "logreg_pairs":
        return make_pipeline(fields, columns, PolynomialFeatures(
            degree=2, interaction_only=True, include_bias=False,
        ), model)
    return make_pipeline(fields, columns, model)


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def verify_input(data):
    hashes = {}
    for line in (data / "SHA256SUMS").read_text().splitlines():
        expected_hash, filename = line.split()
        assert digest(data / filename) == expected_hash, filename
        hashes[filename] = expected_hash
    assert set(hashes) == {f"{name}.jsonl" for name in EXPECTED} | {"rubric.py", "gen.py"}
    return hashes


def load_split(data, name, hashes):
    path = data / f"{name}.jsonl"
    assert digest(path) == hashes[path.name], f"Input changed: {path}"
    with path.open() as source:
        rows = [json.loads(line) for line in source]
    assert len(rows) == EXPECTED[name]
    assert all(set(row) == KEYS for row in rows)
    assert len({row["id"] for row in rows}) == len(rows)
    labels = np.array([ACTIONS.index(row["label"]) for row in rows])
    cards = [{key: row[key] for key in NUMERIC + CATEGORICAL} for row in rows]
    return rows, cards, labels


def fraction(numerator, denominator):
    return [int(numerator), int(denominator)]


def rate(counts):
    numerator, denominator = counts
    return numerator / denominator if denominator else 0.0


def metrics(labels, predictions):
    matrix = confusion_matrix(labels, predictions, labels=np.arange(len(ACTIONS)))
    tp = matrix.diagonal()
    actual, predicted = matrix.sum(axis=1), matrix.sum(axis=0)
    return {
        "accuracy": float(tp.sum() / matrix.sum()),
        "macro_f1": sum(rate(fraction(2 * t, a + p)) for t, a, p in zip(tp, actual, predicted)) / len(ACTIONS),
        "precision": [fraction(t, d) for t, d in zip(tp, predicted)],
        "recall": [fraction(t, d) for t, d in zip(tp, actual)],
        "confusion_matrix": matrix.tolist(),
        "false_interrupt": fraction(matrix[SILENT, 1:].sum(), actual[SILENT]),
        "missed_suggestion": fraction(matrix[1:, SILENT].sum(), actual[1:].sum()),
    }


def error_gaps(main, rare):
    # Validation uses the same split as a proxy for the rare precision/recall gates.
    return [
        max(0.99 - main["accuracy"], 0),
        *[max(0.95 - rate(value), 0) for value in main["recall"]],
        max(0.95 - rate(rare["precision"][SELFCHECK]), 0),
        max(0.95 - rate(rare["recall"][SELFCHECK]), 0),
        max(rate(main["false_interrupt"]) - 0.01, 0),
    ]


def validation_rank(scores):
    return (
        sum(error_gaps(scores, scores)), -scores["macro_f1"], -scores["accuracy"],
    )


def fit(method, derived, params, seed, cards, labels):
    model = pipeline(method, derived, params, seed)
    with warnings.catch_warnings(record=True) as messages:
        warnings.simplefilter("always", ConvergenceWarning)
        started = perf_counter()
        model.fit(cards, labels)
        elapsed = perf_counter() - started
    return model, elapsed, sorted({str(message.message) for message in messages})


def write_json(path, content):
    path.write_text(json.dumps(content, ensure_ascii=False, indent=2) + "\n")


def write_csv(path, rows):
    with path.open("w", newline="") as destination:
        writer = csv.DictWriter(destination, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def support(labels):
    return {action: int(np.sum(labels == i)) for i, action in enumerate(ACTIONS)}


def train(args):
    if (args.results / "evaluation.json").exists():
        raise FileExistsError("Final evaluation already exists. Use a fresh results directory to reproduce.")
    hashes = verify_input(args.data)
    print("SHA-256 verified:", ", ".join(hashes), flush=True)
    _, train_cards, train_labels = load_split(args.data, "train", hashes)
    _, val_cards, val_labels = load_split(args.data, "val", hashes)
    print(f"Class counts: train={support(train_labels)} val={support(val_labels)}", flush=True)
    selected, tuning, curves = {}, [], []
    for method, derived in product(METHOD_ORDER, (False, True)):
        key = f"{method}/{'derived' if derived else 'original'}"
        candidates = search_space(method)
        assert 2 * len(candidates) <= 40
        ranked = []
        for index, params in enumerate(candidates):
            model, _, messages = fit(method, derived, params, SEED, train_cards, train_labels)
            scores = metrics(val_labels, model.predict(val_cards))
            rank = validation_rank(scores)
            ranked.append((rank, index, params, scores))
            tuning.append({
                "model": key, "index": index, "params": json.dumps(params),
                "val_gap": rank[0], "val_accuracy": scores["accuracy"], "val_macro_f1": scores["macro_f1"],
                "val_self_precision": "/".join(map(str, scores["precision"][SELFCHECK])),
                "val_self_recall": "/".join(map(str, scores["recall"][SELFCHECK])),
                "warnings": " | ".join(messages),
            })
        _, index, params, scores = min(ranked)
        selected[key] = {
            "method": method, "derived": derived, "params": params, "val": scores,
            "search_count": len(candidates), "selected_index": index,
        }
        print(f"{key}: {params} val={scores['accuracy']:.4f}, gap={validation_rank(scores)[0]:.4f}", flush=True)
        if method in CURVE_METHODS:
            for size in CURVE_SIZES:
                model, _, messages = fit(method, derived, params, SEED, train_cards[:size], train_labels[:size])
                prefix_scores = metrics(val_labels, model.predict(val_cards))
                if size == len(train_cards):
                    assert prefix_scores == scores
                curves.append({
                    "model": key, "n": size, "accuracy": prefix_scores["accuracy"],
                    "macro_f1": prefix_scores["macro_f1"],
                    "selfcheck_n": int(np.sum(train_labels[:size] == SELFCHECK)),
                    "warnings": " | ".join(messages),
                })
    ranking = sorted(selected, key=lambda key: validation_rank(selected[key]["val"]))
    primary = ranking[0]
    best_tree = next(key for key in ranking if selected[key]["method"] in TREE_METHODS)
    robustness = [primary, next(key for key in ranking if selected[key]["method"] != selected[primary]["method"])]
    write_csv(args.results / "tuning.csv", tuning)
    write_csv(args.results / "learning.csv", curves)
    print(f"Frozen validation choices: primary={primary}, tree={best_tree}, robustness={robustness}", flush=True)

    # Fit the chosen configurations before evaluation, including the five seed repeats.
    combined_cards = train_cards + val_cards
    combined_labels = np.concatenate((train_labels, val_labels))
    for key, config in selected.items():
        seeds = (SEED, *ROBUST_SEEDS) if key in robustness else (SEED,)
        for seed in seeds:
            model, elapsed, messages = fit(
                config["method"], config["derived"], config["params"], seed, combined_cards, combined_labels,
            )
            path = model_path(args, key, seed)
            joblib.dump(model, path, compress=0)
            if seed == SEED:
                config["train_seconds"] = elapsed
                config["model_bytes"] = path.stat().st_size
                config["warnings"] = messages
        print(f"Refit {key}: {len(seeds)} seed(s)", flush=True)

    write_json(args.results / "selection.json", {
        "hashes": hashes, "train_support": support(train_labels), "val_support": support(val_labels),
        "main_seed": SEED, "robust_seeds": ROBUST_SEEDS, "ranked": ranking, "primary": primary,
        "best_tree": best_tree, "robustness": robustness, "models": selected,
        "versions": {"python": platform.python_version(), "sklearn": sklearn.__version__,
                     "numpy": np.__version__, "xgboost": xgb_version, "platform": platform.platform()},
    })


def model_path(args, key, seed=SEED):
    return args.models / f"{key.replace('/', '-')}-{seed}.joblib"


def main():
    # Keep the serialised transformer classes importable across training and evaluation.
    import compare
    compare.run()


def run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("train", "evaluate", "robustness"))
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA,
                        help="Dataset directory (default: data/vignettes-v2 in the repository)")
    parser.add_argument("--results", type=Path, default=Path("results"))
    parser.add_argument("--models", type=Path, default=Path(".scratch/models"))
    args = parser.parse_args()
    args.results.mkdir(parents=True, exist_ok=True)
    args.models.mkdir(parents=True, exist_ok=True)
    with threadpool_limits(limits=1):
        if args.stage == "train":
            train(args)
        elif args.stage == "evaluate":
            from evaluate import evaluate
            evaluate(args)
        else:
            from evaluate import complete_robustness
            complete_robustness(args)


if __name__ == "__main__":
    main()
