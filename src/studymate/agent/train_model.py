from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import file_digest
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from .decision_model import ACTIONS, MODEL_VERSION, Encoding, model_filenames

SPLITS = ("train", "val", "test", "test_boundary", "test_shift", "test_rare")


def read_cards(path: Path, expected: str) -> list[dict]:
    with path.open("rb") as stream:
        digest = file_digest(stream, "sha256").hexdigest()
    if digest != expected:
        raise ValueError(f"data SHA-256 does not match selection for {path.name}")
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def metrics(matrix) -> dict:
    def ratio(a, b):
        return float(a / b) if b else 0.0

    tp = matrix.diagonal()
    actual, predicted = matrix.sum(axis=1), matrix.sum(axis=0)
    return {
        "accuracy": ratio(tp.sum(), matrix.sum()),
        "macro_f1": sum(ratio(2 * t, a + p) for t, a, p in zip(tp, actual, predicted, strict=True)) / len(ACTIONS),
        "precision": [[int(t), int(p)] for t, p in zip(tp, predicted, strict=True)],
        "recall": [[int(t), int(a)] for t, a in zip(tp, actual, strict=True)],
        "confusion_matrix": matrix.tolist(),
        "false_interrupt": [int(actual[0] - tp[0]), int(actual[0])],
        "missed_suggestion": [int(matrix[1:, 0].sum()), int(actual[1:].sum())],
    }


def train(data: Path, selection_file: Path, directory: Path, *, version: str = MODEL_VERSION) -> dict:
    model_file, card_file = model_filenames(version)
    try:
        import numpy as np
        import xgboost
        from sklearn.metrics import confusion_matrix
    except (ImportError, OSError, ValueError):
        raise ValueError("install the model extra with uv sync --extra model") from None
    selection = json.loads(selection_file.read_text(encoding="utf-8"))
    hashes = {f"{split}.jsonl": selection["hashes"][f"{split}.jsonl"] for split in SPLITS}
    cards = {split: read_cards(data / f"{split}.jsonl", hashes[f"{split}.jsonl"]) for split in SPLITS}
    training = cards["train"] + cards["val"]
    encoding = Encoding.fit(training)

    def xy(rows):
        return (
            np.array([encoding.vector(card) for card in rows], dtype=float),
            np.array([ACTIONS.index(card["label"]) for card in rows]),
        )

    parameters = {
        **selection["models"]["xgb/derived"]["params"],
        "random_state": selection["main_seed"], "tree_method": "hist", "n_jobs": 1,
    }
    model = xgboost.XGBClassifier(**parameters)
    x, y = xy(training)
    started = perf_counter()
    model.fit(x, y)
    elapsed = perf_counter() - started
    scores = {}
    for split in SPLITS[2:]:
        x, y = xy(cards[split])
        scores[split] = metrics(confusion_matrix(y, model.predict(x), labels=range(len(ACTIONS))))
    env_defaults = {name: value for name, value in (("co2_ppm", 600), ("co2_slope_10m", 0))
                    if name not in encoding.missing_indicators}
    report = {
        "version": version,
        "training_data": data.name if data.is_absolute() else data.as_posix(),
        "label_source": "设计方条款，非用户数据",
        "training_splits": ["train", "val"],
        "data_sha256": hashes,
        "hyperparameters": parameters,
        "class_order": list(ACTIONS),
        "feature_order": list(encoding.names),
        "encoding": asdict(encoding),
        "missing_environment_defaults": env_defaults,
        "xgboost_version": xgboost.__version__,
        "trained_at": datetime.now(timezone.utc).isoformat(),
        "training_seconds": elapsed,
        "metrics": scores,
    }
    directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".train-", dir=directory) as temporary:
        tmp = Path(temporary)
        model.save_model(tmp / model_file)
        with (tmp / model_file).open("rb") as stream:
            report["model_sha256"] = file_digest(stream, "sha256").hexdigest()
        (tmp / card_file).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (tmp / model_file).replace(directory / model_file)
        (tmp / card_file).replace(directory / card_file)
    return report
