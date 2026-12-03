
import argparse
import json
import time
from pathlib import Path
from datetime import datetime, timezone
from types import SimpleNamespace

import cv2

from perception.camera import Camera, MJPEGCamera
from perception.vision import VisionDetector
from perception.features import FeatureExtractor
from perception.identity import TargetVerifier
from perception.tracker import TargetPoseTracker
from perception.computer_activity import ComputerActivityMonitor
from perception.calibration import summarize, draw_text


PROFILE_PATH = (
    Path(__file__).resolve().parent
    / "target_calibration_profile.json"
)

PREPARE_SECONDS = 8
SAMPLE_INTERVAL = 0.2

STAGES = [
    ("screen_reading", "Read screen without input", 20),
    ("screen_typing", "Use keyboard and mouse", 20),
    ("paper_study", "Read paper or write notes", 20),
    ("pause", "Pause studying", 20),
    ("away", "Leave your study seat", 20),
]

FEATURE_NAMES = [
    "head_position",
    "shoulder_ratio",
    "wrist_motion",
    "idle_seconds",
    "recent_input",
]


def enroll_target(camera, verifier):
    print("Enroll your session target.")

    while True:
        success, frame = camera.read()

        if not success:
            raise RuntimeError("Camera unavailable")

        faces = verifier.detect_faces(frame)

        display = frame.copy()

        draw_text(display, [
            "Target Enrollment",
            f"Faces: {len(faces)}",
            f"Samples: {len(verifier.references)}",
            "E: Add enrollment sample",
            "SPACE: Continue (min 3 samples)",
            "R: Reset    Q: Quit",
        ])

        cv2.imshow("StudyMate Calibration", display)

        key = cv2.waitKey(1) & 0xFF

        if key == ord("e"):
            verifier.enroll(frame, faces)

        elif key == ord("r"):
            verifier.clear()

        elif key == ord(" "):
            if len(verifier.references) >= 3:
                return

        elif key == ord("q"):
            raise KeyboardInterrupt


def collect_stage(
    camera,
    detector,
    verifier,
    tracker,
    extractor,
    computer,
    label,
    instruction,
    duration,
):
    samples = []
    started_at = None
    next_sample = 0
    disconnected_at = None
    reconnect_timeout = 60

    tracker.reset()
    extractor.reset()

    while True:
        read_started = time.monotonic()
        success, frame = camera.read()

        if not success or frame is None:
            if disconnected_at is None:
                disconnected_at = read_started
                print(f"[{label}] Camera disconnected. Waiting for recovery...")
            if cv2.waitKey(1) & 0xFF == ord("q"):
                raise KeyboardInterrupt
            if time.monotonic() - disconnected_at >= reconnect_timeout:
                raise RuntimeError("Camera unavailable for 60 seconds")
            time.sleep(0.1)
            continue

        if disconnected_at is not None:
            downtime = time.monotonic() - disconnected_at
            if started_at is not None:
                started_at += downtime
            if next_sample > 0:
                next_sample += downtime
            tracker.reset()
            disconnected_at = None

        faces = verifier.detect_faces(frame)

        identity = verifier.verify(frame, faces)

        pose_result = detector.detect(frame)

        target_pose, target_status = tracker.update(
            pose_result,
            identity,
            faces,
            frame.shape,
        )

        # Only verified poses are used to establish
        # the personalized visual reference.
        selected = SimpleNamespace(
            pose_landmarks=(
                [target_pose]
                if target_pose is not None
                and target_status == "verified"
                else []
            )
        )

        features = extractor.extract(
            selected, frame.shape
        )

        shoulder_width = features.get(
            "shoulder_width"
        )

        features["shoulder_ratio"] = (
            shoulder_width / frame.shape[1]
            if shoulder_width is not None
            else None
        )

        now = time.monotonic()

        if started_at is None:
            lines = [
                f"Stage: {label}",
                instruction,
                "Press SPACE to begin",
            ]

        elif now - started_at < PREPARE_SECONDS:
            remaining = (
                PREPARE_SECONDS
                - (now - started_at)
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
                sample = {
                    **features,
                    **computer.snapshot(),
                    "target_status": target_status,
                    "raw_pose_count": len(
                        pose_result.pose_landmarks
                    ),
                }

                samples.append(sample)

                next_sample = now + SAMPLE_INTERVAL

            lines = [
                f"Recording: {label}",
                f"Remaining: {duration - elapsed:.1f}s",
                f"Samples: {len(samples)}",
                f"Target: {target_status}",
                f"Head: {features['head_position']}",
            ]

        display = frame.copy()

        detector.draw(display, selected)

        draw_text(display, lines)

        cv2.imshow("StudyMate Calibration", display)

        key = cv2.waitKey(1) & 0xFF

        if key == ord("q"):
            raise KeyboardInterrupt

        if key == ord(" ") and started_at is None:
            started_at = time.monotonic()

    print(f"Completed {label}: {len(samples)} samples")

    return samples


def summarize_samples(samples):
    total = max(len(samples), 1)

    return {
        "sample_count": len(samples),

        "verified_rate": sum(
            s["target_status"] == "verified"
            for s in samples
        ) / total,

        "tracked_rate": sum(
            s["target_status"] == "tracked"
            for s in samples
        ) / total,

        "valid_pose_rate": sum(
            s["vision_valid"]
            for s in samples
        ) / total,

        "raw_pose_rate": sum(
            s["raw_pose_count"] > 0
            for s in samples
        ) / total,

        "computer_valid_rate": sum(
            s["computer_signal_valid"]
            for s in samples
        ) / total,

        "features": {
            name: summarize(
                [
                    s[name]
                    for s in samples
                    if s.get(name) is not None
                ],
                len(samples),
            )
            for name in FEATURE_NAMES
        },
    }


def check_stage_quality(label, samples):
    state = summarize_samples(samples)
    issues = []

    if state["sample_count"] < 10:
        issues.append(f"Too few samples: {state['sample_count']} / 10")
    if state["computer_valid_rate"] < 0.8:
        issues.append("Invalid computer signal")
    if label == "away":
        if state["verified_rate"] > 0 or state["tracked_rate"] > 0:
            issues.append("Target still associated during away")
    elif state["valid_pose_rate"] < 0.6:
        issues.append(f"Low visual coverage: {state['valid_pose_rate']:.1%}")

    return state, issues


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--camera", type=int, default=0
    )

    parser.add_argument("--camera-url", type=str, default=None)
    args = parser.parse_args()
    profile_path = PROFILE_PATH
    if args.camera_url:
        profile_path = PROFILE_PATH.with_name("target_calibration_xiao.json")

    if args.camera_url:
        camera = MJPEGCamera(args.camera_url)
    else:
        camera = Camera(camera_id=args.camera)
    detector = VisionDetector(num_poses=3)
    verifier = TargetVerifier()
    tracker = TargetPoseTracker()
    extractor = FeatureExtractor()
    computer = ComputerActivityMonitor()

    collected = {}

    try:
        camera.open()

        enroll_target(camera, verifier)

        for label, instruction, duration in STAGES:
            attempt = 0
            while True:
                attempt += 1
                print(f"\nStage: {label} | Attempt: {attempt}")
                samples = collect_stage(
                    camera,
                    detector,
                    verifier,
                    tracker,
                    extractor,
                    computer,
                    label,
                    instruction,
                    duration,
                )
                state, issues = check_stage_quality(label, samples)
                print(f"Samples: {state['sample_count']}")
                print(f"Visual coverage: {state['valid_pose_rate']:.1%}")
                print(f"Valid computer signal: {state['computer_valid_rate']:.1%}")

                if not issues:
                    collected[label] = samples
                    break

                for issue in issues:
                    print("-", issue)
                print("Stage failed quality check. Press SPACE to retry or Q to quit.")

        profile = {
            "calibration_version": 2,

            "created_at": datetime.now(
                timezone.utc
            ).isoformat(),

            "camera_id": args.camera,

            "states": {
                "screen_study": summarize_samples(
                    collected["screen_reading"]
                    + collected["screen_typing"]
                ),

                "paper_study": summarize_samples(
                    collected["paper_study"]
                ),

                "pause": summarize_samples(
                    collected["pause"]
                ),

                "away": summarize_samples(
                    collected["away"]
                ),
            },

            "stage_details": {
                label: summarize_samples(samples)
                for label, samples
                in collected.items()
            },
        }

        print(json.dumps(profile, indent=2))

        warnings = []

        for label in [
            "screen_reading",
            "screen_typing",
            "paper_study",
            "pause",
        ]:
            state = profile["stage_details"][label]

            if state["valid_pose_rate"] < 0.6:
                warnings.append(
                    f"Low visual coverage: {label}"
                )

            if state["computer_valid_rate"] < 0.8:
                warnings.append(
                    f"Invalid computer signal: {label}"
                )

        away = profile["states"]["away"]

        if (
            away["verified_rate"] > 0
            or away["tracked_rate"] > 0
        ):
            warnings.append(
                "Target associated during away stage."
            )

        if warnings:
            print("Calibration quality check failed:")

            for warning in warnings:
                print("-", warning)

            return

        profile_path.write_text(
            json.dumps(profile, indent=2),
            encoding="utf-8",
        )

        print("Calibration completed!")
        print(f"Profile saved to: {profile_path}")

    except KeyboardInterrupt:
        print("Calibration cancelled.")

    finally:
        verifier.clear()
        tracker.reset()
        camera.release()
        detector.close()
        cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
