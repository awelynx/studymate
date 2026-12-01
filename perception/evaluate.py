import argparse
import json
import math
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path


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


class EvaluationRecorder:
    PREP_SECONDS = 8
    SAMPLE_SECONDS = 30

    def __init__(self):
        self.path = None
        self.trial = 0
        self.cancel()

    def start(self, key):
        self.scenario, self.ground_truth = SCENARIOS[key]
        self.trial += 1
        self.sample_start = time.monotonic() + self.PREP_SECONDS
        self.sample_end = self.sample_start + self.SAMPLE_SECONDS

    def cancel(self):
        self.scenario = None

    def status(self):
        if self.scenario is None:
            return "Evaluation: idle"
        now = time.monotonic()
        if now < self.sample_start:
            return f"Prepare: {self.scenario} ({math.ceil(self.sample_start - now)}s)"
        if now < self.sample_end:
            return f"Recording: {self.scenario} ({math.ceil(self.sample_end - now)}s)"
        return f"Evaluation complete: {self.scenario}"

    def record(self, output, vision_only, latency_ms):
        now = time.monotonic()
        if self.scenario is None or not self.sample_start <= now < self.sample_end:
            return

        timestamp = datetime.now(timezone.utc)
        if self.path is None:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            self.path = LOG_DIR / f"evaluation_{timestamp:%Y%m%dT%H%M%S_%fZ}.jsonl"

        row = {
            "timestamp": timestamp.isoformat(),
            "trial": self.trial,
            "scenario": self.scenario,
            "ground_truth": self.ground_truth,
            "latency_ms": round(latency_ms, 3),
            "vision_only": vision_only,
            **output,
        }
        with self.path.open("a", encoding="utf-8") as log:
            log.write(json.dumps(row) + "\n")


def score(rows, predict):
    counts = Counter((row["ground_truth"], predict(row)) for row in rows)
    return {
        "samples": len(rows),
        "accuracy": (
            sum(counts[state, state] for state in ALL_STATES) / len(rows)
            if rows else None
        ),
        "confusion_matrix": {
            truth: {prediction: counts[truth, prediction] for prediction in ALL_STATES}
            for truth in ALL_STATES
        },
    }


def summarize(rows):
    known = [row for row in rows if row["ground_truth"] in KNOWN_STATES]
    seated = [row for row in rows if row["ground_truth"] in KNOWN_STATES[:3]]
    occluded = [row for row in rows if row["scenario"] == "occlusion"]
    raw = lambda row: row["prediction"]["activity"]
    stable = lambda row: row["stable_prediction"]["activity"]
    return {
        "known_activities": {
            "multimodal_raw": score(known, raw),
            "multimodal_stable": score(known, stable),
        },
        "seated_ablation": {
            "multimodal_raw": score(seated, raw),
            "vision_only_raw": score(seated, lambda row: row["vision_only"]),
        },
        "occlusion_rejection": {
            "multimodal_raw": score(occluded, raw)["accuracy"],
            "multimodal_stable": score(occluded, stable)["accuracy"],
            "samples": len(occluded),
        },
        "mean_latency_ms": (
            sum(row["latency_ms"] for row in rows) / len(rows) if rows else None
        ),
    }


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
