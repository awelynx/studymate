
import argparse
import json
import time
from datetime import datetime, timezone
from pathlib import Path

import cv2
import numpy as np

from perception.camera import Camera
from perception.vision import VisionDetector
from perception.features import FeatureExtractor


PROFILE_PATH = (
    Path(__file__).resolve().parent
    / "calibration_profile.json"
)

SAMPLE_INTERVAL = 0.2
PREPARE_SECONDS = 5

STAGES = [
    ("empty_desk", 5, "Leave your seat"),
    ("screen_study", 10, "Read screen or type"),
    ("paper_study", 10, "Read paper or write"),
    ("pause", 5, "Sit without operating"),
]

FEATURE_NAMES = [
    "head_position",
    "shoulder_ratio",
    "wrist_motion",
]


def summarize(values, total_samples):
    values = np.asarray(values, dtype=float)
    values = values[np.isfinite(values)]

    if len(values) == 0:
        return {
            "count": 0,
            "availability": 0.0,
            "median": None,
            "std": None,
            "mad": None,
            "q10": None,
            "q90": None,
        }

    median = np.median(values)

    return {
        "count": int(len(values)),
        "availability": round(
            len(values) / max(total_samples, 1), 4
        ),
        "median": round(float(median), 4),
        "std": round(float(np.std(values)), 4),
        "mad": round(
            float(np.median(np.abs(values - median))),
            4,
        ),
        "q10": round(
            float(np.percentile(values, 10)), 4
        ),
        "q90": round(
            float(np.percentile(values, 90)), 4
        ),
    }


def summarize_stage(samples):
    total = len(samples)

    summary = {
        "sample_count": total,
        "person_detection_rate": round(
            sum(s["person_detected"] for s in samples)
            / max(total, 1),
            4,
        ),
        "valid_pose_rate": round(
            sum(s["vision_valid"] for s in samples)
            / max(total, 1),
            4,
        ),
        "features": {},
    }

    for name in FEATURE_NAMES:
        values = [
            s[name]
            for s in samples
            if s.get(name) is not None
        ]

        summary["features"][name] = summarize(
            values, total
        )

    return summary


def draw_text(frame, lines, color=(0, 255, 0)):
    for i, line in enumerate(lines):
        cv2.putText(
            frame,
            line,
            (10, 30 + i * 28),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.6,
            color,
            2,
        )


def collect_stage(
    camera,
    detector,
    extractor,
    label,
    duration,
    instruction,
):
    samples = []
    started_at = None
    next_sample = 0

    extractor.reset()

    while True:
        success, frame = camera.read()

        if not success:
            raise RuntimeError("Camera frame unavailable")

        now = time.monotonic()

        result = detector.detect(frame)

        features = extractor.extract(
            result, frame.shape
        )

        # Normalize shoulder width by image width.
        shoulder_width = features.get(
            "shoulder_width"
        )

        features["shoulder_ratio"] = (
            shoulder_width / frame.shape[1]
            if shoulder_width is not None
            else None
        )

        detector.draw(frame, result)

        if started_at is None:
            lines = [
                f"Stage: {label}",
                instruction,
                "Press SPACE to start",
                "Press Q to cancel",
            ]

        elif now - started_at < PREPARE_SECONDS:
            remaining = (
                PREPARE_SECONDS - (now - started_at)
            )

            lines = [
                f"Stage: {label}",
                instruction,
                f"Prepare: {remaining:.1f}s",
            ]

        else:
            elapsed = (
                now - started_at - PREPARE_SECONDS
            )

            if elapsed >= duration:
                break

            if now >= next_sample:
                samples.append(features.copy())
                next_sample = now + SAMPLE_INTERVAL

            lines = [
                f"Recording: {label}",
                f"Remaining: {duration - elapsed:.1f}s",
                f"Samples: {len(samples)}",
                f"Pose: {features['person_detected']}",
                f"Head: {features.get('head_position')}",
            ]

        draw_text(frame, lines)

        cv2.imshow(
            "StudyMate Calibration", frame
        )

        key = cv2.waitKey(1) & 0xFF

        if key == ord("q"):
            raise KeyboardInterrupt

        if key == ord(" ") and started_at is None:
            started_at = time.monotonic()

            print(f"Starting stage: {label}")

    print(
        f"Completed {label}: "
        f"{len(samples)} samples"
    )

    return summarize_stage(samples)


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--camera", type=int, default=0
    )

    args = parser.parse_args()

    camera = Camera(camera_id=args.camera)
    detector = VisionDetector()
    extractor = FeatureExtractor()

    profile = {
        "calibration_version": 1,
        "created_at": datetime.now(
            timezone.utc
        ).isoformat(),
        "camera_id": args.camera,
        "sample_interval_seconds": SAMPLE_INTERVAL,
        "states": {},
    }

    try:
        camera.open()

        for label, duration, instruction in STAGES:
            summary = collect_stage(
                camera,
                detector,
                extractor,
                label,
                duration,
                instruction,
            )

            profile["states"][label] = summary

        # Check that seated calibration has enough
        # usable head-position observations.
        for label in [
            "screen_study",
            "paper_study",
            "pause",
        ]:
            head = profile["states"][label][
                "features"
            ]["head_position"]

            if head["count"] < 5:
                print(
                    f"Calibration failed: "
                    f"insufficient valid data for {label}"
                )
                print(
                    "Adjust the camera and try again."
                )
                return

        PROFILE_PATH.write_text(
            json.dumps(profile, indent=2),
            encoding="utf-8",
        )

        print("\nCalibration completed!")
        print(f"Profile saved to: {PROFILE_PATH}")

        print(json.dumps(profile, indent=2))

    except KeyboardInterrupt:
        print("\nCalibration cancelled.")

    finally:
        camera.release()
        detector.close()
        cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
