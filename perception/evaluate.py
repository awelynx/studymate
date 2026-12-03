import argparse
import json
import math
import statistics
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


LOG_DIR = Path(__file__).resolve().parent / "evaluation_logs"
SCENARIOS = {
    "1": ("screen_reading", "screen_study"),
    "2": ("screen_typing", "screen_study"),
    "3": ("paper_study", "paper_study"),
    "4": ("pause", "pause"),
    "5": ("away", "away"),
    "6": ("occlusion", "unknown"),
}
KNOWN_STATES = ["screen_study", "paper_study", "pause", "away"]
ALL_STATES = KNOWN_STATES + ["unknown"]
EXPRESSION_SCENARIOS = {
    "1": ("neutral", "neutral"),
    "2": ("smile", "smile"),
    "3": ("frown", "frown"),
    "4": ("mouth_open", "mouth_open"),
}
EXPRESSION_STATES = [label for _, label in EXPRESSION_SCENARIOS.values()]
PREP_SECONDS = 8
SAMPLE_SECONDS = 30
MAX_SAMPLE_GAP = 1.5


def nonnegative_seconds(value):
    seconds = float(value)
    if not math.isfinite(seconds) or seconds < 0:
        raise argparse.ArgumentTypeError("expected a finite, nonnegative duration")
    return seconds


def positive_seconds(value):
    seconds = nonnegative_seconds(value)
    if seconds == 0:
        raise argparse.ArgumentTypeError("expected a positive duration")
    return seconds


class EvaluationRecorder:
    def __init__(self, mode="activity", duration=SAMPLE_SECONDS, prep=PREP_SECONDS):
        self.mode = mode
        self.duration = duration
        self.prep = prep
        self.scenarios = SCENARIOS if mode == "activity" else EXPRESSION_SCENARIOS
        self.path = None
        self.trial = 0
        self.trial_id = None
        self.message = "Evaluation: idle"

    def start(self, key):
        self.cancel("replaced")
        self.scenario, self.ground_truth = self.scenarios[key]
        self.trial += 1
        self.trial_id = uuid4().hex
        self.sample_start = time.monotonic() + self.prep
        self.sample_end = self.sample_start + self.duration
        self.write("trial_start", prep_s=self.prep, duration_s=self.duration)

    def cancel(self, reason="cancelled"):
        if self.trial_id is not None:
            self.finish(False, reason, time.monotonic())

    def finish_if_due(self, now):
        if self.trial_id is not None and now >= self.sample_end:
            self.finish(True, "window_ended", now)

    def finish(self, completed, reason, now):
        self.write(
            "trial_end", completed=completed, reason=reason,
            elapsed_s=min(self.duration, max(0, now - self.sample_start)),
        )
        self.trial_id = None
        outcome = "complete" if completed else "stopped"
        self.message = f"Evaluation {outcome}: {self.scenario}"

    def status(self):
        if self.trial_id is None:
            return self.message
        now = time.monotonic()
        if now < self.sample_start:
            return f"Prepare: {self.scenario} ({math.ceil(self.sample_start - now)}s)"
        if now < self.sample_end:
            return f"Recording: {self.scenario} ({math.ceil(self.sample_end - now)}s)"
        return f"Evaluation complete: {self.scenario}"

    def record(self, output, state, vision_only, latency_ms, now):
        self.finish_if_due(now)
        if self.trial_id is None or now < self.sample_start:
            return

        common = {
            "elapsed_s": now - self.sample_start,
            "processing_ms": round(latency_ms, 3),
            "target_status": state["target_status"],
        }
        if self.mode == "activity":
            self.write(
                "sample", **common,
                raw_activity=state["raw_activity"],
                smoothed_activity=state["activity"],
                decision_ready=state["decision_ready"],
                transition_pending=state["transition_pending"],
                vision_only=vision_only,
            )
        else:
            expression = output["expression"]
            self.write(
                "sample", **common,
                facial_expression=expression["facial_expression"],
                expression_valid=expression["expression_valid"],
                robot_expression_hint=expression["robot_expression_hint"],
            )

    def write(self, event, **fields):
        timestamp = datetime.now(timezone.utc)
        if self.path is None:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            self.path = LOG_DIR / f"evaluation_{timestamp:%Y%m%dT%H%M%S_%fZ}.jsonl"

        row = {
            "event": event,
            "timestamp": timestamp.isoformat(),
            "trial": self.trial,
            "trial_id": self.trial_id,
            "mode": self.mode,
            "scenario": self.scenario,
            "ground_truth": self.ground_truth,
            **fields,
        }
        with self.path.open("a", encoding="utf-8") as log:
            log.write(json.dumps(row) + "\n")


def score(pairs, labels, correct=None):
    counts = Counter(pairs)
    valid = set(labels) - {"unknown", "invalid"}
    total = sum(counts.values())
    if correct is None:
        correct = sum(counts[label, label] for label in labels)
    return {
        "samples": total,
        "accuracy": correct / total if total else None,
        "per_class": {
            truth: {
                "samples": sum(counts[truth, predicted] for predicted in labels),
                "valid_predictions": sum(counts[truth, predicted] for predicted in valid),
                "correct": counts[truth, truth],
            }
            for truth in labels if truth != "invalid"
        },
        "confusion_matrix": {
            truth: {predicted: counts[truth, predicted] for predicted in labels}
            for truth in labels if truth != "invalid"
        },
    }


def processing_stats(values):
    values = sorted(values)
    if not values:
        return {"samples": 0, "mean": None, "median": None, "p95": None}
    return {
        "samples": len(values),
        "mean": statistics.mean(values),
        "median": statistics.median(values),
        "p95": values[math.ceil(0.95 * len(values)) - 1],
    }


def activity_prediction(row, field, legacy_field):
    prediction = row.get(field)
    if field not in row:
        legacy = row.get(legacy_field)
        prediction = legacy.get("activity") if isinstance(legacy, dict) else None
    return prediction if prediction in ALL_STATES else "invalid"


def expression_prediction(row):
    if row.get("expression_valid") is not True:
        return "invalid"
    prediction = row.get("facial_expression")
    if prediction == "brow_furrow":
        return "frown"
    return prediction if prediction in EXPRESSION_STATES + ["unknown"] else "invalid"


def convergence(points, truth):
    first = previous = None
    for elapsed, prediction in points:
        if prediction == "invalid" or prediction != truth:
            first = previous = None
            continue
        if previous is None or elapsed - previous > MAX_SAMPLE_GAP:
            first = elapsed
        if elapsed - first >= 2:
            return first
        previous = elapsed
    return None


def trial_result(points, truth, duration):
    votes = Counter(
        prediction for elapsed, prediction in points
        if max(0, duration - 3) <= elapsed < duration
        and prediction != "invalid"
        and (prediction != "unknown" or truth == "unknown")
    )
    ranked = votes.most_common(2)
    if not ranked or (len(ranked) > 1 and ranked[0][1] == ranked[1][1]):
        return "unknown", False
    return ranked[0][0], ranked[0][0] == truth


def evaluate_predictions(trials, legacy, labels, predict):
    pairs = []
    results = []
    for start, samples in trials:
        truth = start["ground_truth"]
        duration = start["duration_s"]
        pairs.extend((truth, predict(row)) for row in samples)
        points = sorted(
            (row["elapsed_s"], predict(row)) for row in samples
            if isinstance(row.get("elapsed_s"), (int, float))
            and 0 <= row["elapsed_s"] < duration
        )
        prediction, correct = trial_result(points, truth, duration)
        results.append({
            "trial_id": start["trial_id"],
            "ground_truth": truth,
            "prediction": prediction,
            "correct": correct,
            "convergence_s": convergence(points, truth),
        })

    trial_pairs = [(row["ground_truth"], row["prediction"]) for row in results]
    trial_score = score(trial_pairs, labels, sum(row["correct"] for row in results))
    if "unknown" in trial_score["per_class"]:
        trial_score["per_class"]["unknown"]["correct"] = sum(
            row["ground_truth"] == "unknown" and row["correct"] for row in results
        )
    return {
        "sample_level": score(pairs, labels),
        "trial_level": trial_score,
        "convergence_seconds": processing_stats(
            row["convergence_s"] for row in results if row["convergence_s"] is not None
        ),
        "unconverged_trials": sum(row["convergence_s"] is None for row in results),
        "trials": results,
        "legacy_sample_level": score(
            [(row["ground_truth"], predict(row)) for row in legacy], labels
        ),
    }


def summarize(rows):
    grouped = defaultdict(list)
    legacy = []
    for row in rows:
        if row.get("trial_id"):
            grouped[row["trial_id"]].append(row)
        elif row.get("event", "sample") == "sample" and "ground_truth" in row:
            legacy.append(row)

    report = {}
    for mode, states, predictors, legacy_fields in (
        ("activity", ALL_STATES, {
            "raw": lambda row: activity_prediction(row, "raw_activity", "prediction"),
            "smoothed": lambda row: activity_prediction(row, "smoothed_activity", "stable_prediction"),
        }, {
            "raw": ("raw_activity", "prediction"),
            "smoothed": ("smoothed_activity", "stable_prediction"),
        }),
        ("expression", EXPRESSION_STATES + ["unknown"], {
            "facial_action": expression_prediction,
        }, {
            "facial_action": ("facial_expression", "expression_valid"),
        }),
    ):
        complete = []
        incomplete = []
        for trial_id, events in grouped.items():
            first = next((row for row in events if row.get("event") == "trial_start"), None)
            header = first if first is not None else events[0]
            if header.get("mode", "activity") != mode:
                continue
            end = next((row for row in reversed(events) if row.get("event") == "trial_end"), {})
            samples = [row for row in events if row.get("event", "sample") == "sample"]
            if (first is not None and first.get("ground_truth") in states
                    and isinstance(first.get("duration_s"), (int, float))
                    and first["duration_s"] > 0 and end.get("completed") is True):
                complete.append((first, samples))
            else:
                incomplete.append({
                    "trial_id": trial_id,
                    "ground_truth": header.get("ground_truth"),
                    "samples": len(samples),
                    "reason": end.get("reason", "missing_trial_end"),
                })

        old = [row for row in legacy if row.get("mode", "activity") == mode
               and row["ground_truth"] in states]
        report[mode] = {
            "completed_trials": len(complete),
            "incomplete_trials": len(incomplete),
            "incomplete_trial_details": incomplete,
            "processing_ms": processing_stats(
                row["processing_ms"]
                for _, samples in complete for row in samples
                if isinstance(row.get("processing_ms"), (int, float))
            ),
            "legacy_processing_ms": processing_stats(
                row.get("processing_ms", row.get("latency_ms"))
                for row in old
                if isinstance(row.get("processing_ms", row.get("latency_ms")), (int, float))
            ),
            **{
                name: evaluate_predictions(
                    complete,
                    [row for row in old if any(field in row for field in legacy_fields[name])],
                    states + ["invalid"],
                    predict,
                )
                for name, predict in predictors.items()
            },
        }
        if mode == "activity":
            seated = [
                row for _, samples in complete for row in samples
                if row["ground_truth"] in KNOWN_STATES[:3] and "vision_only" in row
            ]
            legacy_seated = [
                row for row in old
                if row["ground_truth"] in KNOWN_STATES[:3] and "vision_only" in row
            ]
            for name, sample_rows in (
                ("seated_ablation", seated), ("legacy_seated_ablation", legacy_seated),
            ):
                report[mode][name] = {
                    "multimodal_raw": score(
                        [(row["ground_truth"], predictors["raw"](row)) for row in sample_rows],
                        states + ["invalid"],
                    ),
                    "vision_only_raw": score(
                        [(row["ground_truth"], activity_prediction(row, "vision_only", "prediction"))
                         for row in sample_rows],
                        states + ["invalid"],
                    ),
                }
    return report


def main():
    parser = argparse.ArgumentParser(description="Summarize StudyMate evaluation logs.")
    parser.add_argument("logs", type=Path, nargs="*", help="JSONL logs to summarize")
    args = parser.parse_args()
    paths = args.logs or sorted(LOG_DIR.glob("*.jsonl"))
    if not paths:
        parser.error(f"No evaluation logs found in {LOG_DIR}")

    rows = []
    for path in paths:
        with path.open(encoding="utf-8") as log:
            rows.extend(json.loads(line) for line in log if line.strip())
    print(json.dumps(summarize(rows), indent=2))


if __name__ == "__main__":
    main()
