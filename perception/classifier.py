
import json
import math
import time
from pathlib import Path
from statistics import median


PROFILE_PATH = (
    Path(__file__).resolve().parent
    / "target_calibration_profile.json"
)


class ActivityClassifier:

    STAGES = [
        "screen_reading",
        "screen_typing",
        "paper_study",
        "pause",
    ]

    VISUAL_FEATURES = [
        "head_position",
        "shoulder_ratio",
    ]

    SCALE_FLOORS = {
        "head_position": 0.03,
        "shoulder_ratio": 0.04,
    }

    def __init__(
        self,
        profile_path=PROFILE_PATH,
        max_distance=2.0,
        min_margin=0.35,
        away_seconds=5.0,
    ):
        self.profile = json.loads(
            Path(profile_path).read_text(
                encoding="utf-8"
            )
        )

        if self.profile.get("calibration_version") != 2:
            raise ValueError(
                "Version 2 calibration required"
            )

        self.stages = self.profile["stage_details"]

        self.max_distance = max_distance
        self.min_margin = min_margin
        self.away_seconds = away_seconds

        self.scales = self.build_scales()

        self.reset()

    def reset(self):
        self.absence_started = None
        self.has_verified_target = False

    def build_scales(self):
        scales = {}

        for name in self.VISUAL_FEATURES:
            values = []

            for stage in self.STAGES:
                stats = self.stages[stage]["features"][name]

                if stats["std"] is not None:
                    values.append(stats["std"])

            scale = median(values) if values else 0

            scales[name] = max(
                scale,
                self.SCALE_FLOORS[name],
            )

        return scales

    def visual_distance(self, features, stage):
        distances = []

        reference = self.stages[stage]["features"]

        for name in self.VISUAL_FEATURES:
            value = features.get(name)
            stats = reference[name]

            if (
                value is None
                or not math.isfinite(value)
                or stats["median"] is None
                or stats["availability"] < 0.6
            ):
                continue

            distance = abs(
                value - stats["median"]
            ) / self.scales[name]

            distances.append(distance)

        # Require both visual features in this version.
        if len(distances) < 2:
            return float("inf")

        return sum(distances) / len(distances)

    def result(
        self,
        activity,
        reason,
        scores=None,
        margin=None,
    ):
        return {
            "activity": activity,
            "reason": reason,
            "confidence": None,
            "score_margin": (
                round(margin, 4)
                if margin is not None
                else None
            ),
            "scores": {
                key: round(value, 4)
                for key, value in (scores or {}).items()
                if math.isfinite(value)
            },
        }

    def classify(
        self,
        features,
        computer,
        target_status,
        raw_pose_count,
        raw_face_count,
        camera_ok,
        *,
        replay=False,
    ):
        now = time.monotonic()

        computer_valid = computer.get(
            "computer_signal_valid", False
        )

        recent_input = computer.get("recent_input")
        empty_view = raw_pose_count == 0 and raw_face_count == 0

        if not camera_ok and not (replay and self.has_verified_target and empty_view):
            self.absence_started = None

            return self.result(
                "unknown",
                "camera_quality_insufficient",
            )

        # 1. Target presence and absence handling.
        if target_status != "verified":

            absence_evidence = (
                self.has_verified_target
                and empty_view
                and (replay or (computer_valid and recent_input is False))
            )

            if absence_evidence:
                if self.absence_started is None:
                    self.absence_started = now

                elapsed = now - self.absence_started

                if elapsed >= self.away_seconds:
                    return self.result(
                        "away",
                        "sustained_empty_view" if replay else "sustained_empty_view_and_idle",
                    )
            else:
                self.absence_started = None

            return self.result(
                "unknown",
                "target_not_verified",
            )

        self.has_verified_target = True
        self.absence_started = None

        # 2. Visual evidence quality.
        if not features.get("vision_valid"):
            return self.result(
                "unknown",
                "insufficient_visual_features",
            )

        # 3. Personalized prototype distances.
        stage_scores = {
            stage: self.visual_distance(
                features, stage
            )
            for stage in self.STAGES
        }

        if not any(
            math.isfinite(v)
            for v in stage_scores.values()
        ):
            return self.result(
                "unknown",
                "missing_calibrated_features",
            )

        # 4. Fuse recent computer activity.
        # Lower scores indicate a better match.
        if computer_valid:

            if recent_input is True:
                stage_scores["paper_study"] += 0.75
                stage_scores["pause"] += 0.75

            elif recent_input is False:
                stage_scores["screen_typing"] += 1.0

        # Screen reading and typing belong to
        # the same final activity category.
        scores = {
            "screen_study": min(
                stage_scores["screen_reading"],
                stage_scores["screen_typing"],
            ),
            "paper_study": stage_scores["paper_study"],
            "pause": stage_scores["pause"],
        }

        ranked = sorted(
            scores.items(),
            key=lambda item: item[1],
        )

        best_label, best_score = ranked[0]
        second_score = ranked[1][1]

        margin = second_score - best_score

        # 5. Reject out-of-distribution observations.
        if best_score > self.max_distance:
            return self.result(
                "unknown",
                "outside_calibrated_distribution",
                scores,
            )

        # 6. Reject ambiguous activity predictions.
        if margin < self.min_margin:
            return self.result(
                "unknown",
                "ambiguous_activity",
                scores,
                margin,
            )

        return self.result(
            best_label,
            "prototype_match",
            scores,
            margin,
        )
