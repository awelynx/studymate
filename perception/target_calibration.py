
import argparse
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
import time
from types import SimpleNamespace

import cv2

from perception.vision import VisionDetector
from perception.features import FeatureExtractor
from perception.identity import TargetVerifier
from perception.tracker import TargetPoseTracker
from perception.computer_activity import ACTIVE_THRESHOLD_SECONDS, ComputerActivityMonitor
from perception.calibration import summarize, draw_text
from perception.video_sources import VideoSource, load_sources, open_input


PROFILE_PATH = (
    Path(__file__).resolve().parent
    / "target_calibration_profile.json"
)

PREPARE_SECONDS = 8
SAMPLE_INTERVAL = 0.2
MIN_ENROLLMENT_SAMPLES = 3

STAGES = [
    ("screen_reading", "Read screen without input", 10),
    ("screen_typing", "Use keyboard and mouse", 10),
    ("paper_study", "Read paper or write notes", 10),
    ("pause", "Pause studying", 10),
    ("away", "Leave your study seat", 10),
]

FEATURE_NAMES = [
    "head_position",
    "shoulder_ratio",
    "wrist_motion",
    "idle_seconds",
    "recent_input",
]


def enroll_target(read, verifier):
    print("Enroll your session target.")

    while True:
        success, frame = read()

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
            if len(verifier.references) >= MIN_ENROLLMENT_SAMPLES:
                return

        elif key == ord("q"):
            raise KeyboardInterrupt


def observe_frame(frame, detector, verifier, tracker, extractor, *, now=None):
    faces = verifier.detect_faces(frame)
    identity = verifier.verify(frame, faces)
    pose_result = detector.detect(frame, timestamp_ms=None if now is None else round(now * 1000))
    target_pose, target_status = tracker.update(pose_result, identity, faces, frame.shape, now=now)

    # Only verified poses establish the personalized visual reference.
    selected = SimpleNamespace(
        pose_landmarks=[target_pose] if target_pose is not None and target_status == "verified" else [],
    )
    features = extractor.extract(selected, frame.shape, now=now)
    shoulder_width = features.get("shoulder_width")
    features["shoulder_ratio"] = shoulder_width / frame.shape[1] if shoulder_width is not None else None
    return selected, {
        **features, "target_status": target_status, "raw_pose_count": len(pose_result.pose_landmarks),
    }


def collect_stage(
    read,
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

    tracker.reset()
    extractor.reset()

    while True:
        success, frame = read()

        if not success:
            raise RuntimeError("Camera unavailable")

        selected, features = observe_frame(frame, detector, verifier, tracker, extractor)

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
                samples.append({**features, **computer.snapshot()})

                next_sample = now + SAMPLE_INTERVAL

            lines = [
                f"Recording: {label}",
                f"Remaining: {duration - elapsed:.1f}s",
                f"Samples: {len(samples)}",
                f"Target: {features['target_status']}",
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


@dataclass(frozen=True)
class Segment:
    source: VideoSource
    start_s: float
    end_s: float


def read_manifest(path, sources_config, default_selection):
    manifest = json.loads(path.read_text(encoding="utf-8"))
    labels = ["enroll", *(label for label, _, _ in STAGES)]
    if not isinstance(manifest, dict):
        raise ValueError("manifest must be a JSON object")
    if extra := set(manifest) - set(labels):
        raise ValueError(f"unknown manifest stages: {', '.join(sorted(extra))}")
    resolved = {}
    segments = {}
    for label in labels:
        row = manifest.get(label)
        if not isinstance(row, dict) or not {"start_s", "end_s"} <= row.keys() or (
            row.keys() - {"start_s", "end_s", "source"}
        ):
            raise ValueError(f"{label}: expected start_s and end_s, with an optional source")
        start, end = row["start_s"], row["end_s"]
        try:
            valid_range = (
                all(type(value) in (int, float) and math.isfinite(value) for value in (start, end))
                and 0 <= start < end
            )
        except OverflowError:
            valid_range = False
        if not valid_range:
            raise ValueError(f"{label}: expected finite seconds with 0 <= start_s < end_s")
        selection = row.get("source", default_selection)
        if not isinstance(selection, str) or not selection.strip():
            raise ValueError(f"{label}: set source or pass --source")
        try:
            if "source" in row and selection.startswith("file:") and selection[5:].strip():
                selection = f"file:{path.parent / Path(selection[5:]).expanduser()}"
            if selection not in resolved:
                _, resolved[selection], _ = load_sources(sources_config, selection)
        except (OSError, ValueError, RuntimeError) as error:
            raise ValueError(f"{label}: invalid source selection or sources configuration") from error
        source = resolved[selection]
        if source.kind != "file":
            raise ValueError(f"{label}: manifest segments require a file source")
        segments[label] = Segment(source, start, end)
    return segments


def reached(now, deadline):
    return now >= deadline or math.isclose(now, deadline, rel_tol=0, abs_tol=1e-9)


def segment_frames(segment):
    capture = open_input(segment.source)
    try:
        capture.open()
        fps = capture.fps()
        frame_interval = 1 / fps if math.isfinite(fps) and fps > 0 else None
        previous = None
        found = False
        # Decode in order so frame timestamps also work on variable-rate clips.
        while True:
            success, frame = capture.read()
            if not success or frame is None:
                if found and frame_interval is not None and reached(previous + frame_interval, segment.end_s):
                    break
                raise RuntimeError(f"video ended or could not decode through {segment.end_s:g} s")

            timestamp = capture.timestamp_seconds()
            if not math.isfinite(timestamp) or timestamp < 0 or (previous is not None and timestamp <= previous):
                if frame_interval is None:
                    raise RuntimeError("video frame timestamps and FPS are unavailable")
                timestamp = 0.0 if previous is None else previous + frame_interval
            if reached(timestamp, segment.end_s):
                break
            previous = timestamp
            if reached(timestamp, segment.start_s):
                found = True
                yield max(0.0, timestamp - segment.start_s), frame
        if not found:
            raise RuntimeError("time range contains no frames")
    finally:
        capture.release()


def enroll_segment(segment, verifier):
    with closing(segment_frames(segment)) as frames:
        for _, frame in frames:
            faces = verifier.detect_faces(frame)
            if len(faces) == 1:
                verifier.enroll(frame, faces)
                if len(verifier.references) >= MIN_ENROLLMENT_SAMPLES:
                    return
    raise RuntimeError(
        f"need at least {MIN_ENROLLMENT_SAMPLES} valid single-face samples, obtained {len(verifier.references)}",
    )


def collect_segment(segment, detector, verifier, tracker, extractor, label, offset):
    samples = []
    next_sample = 0
    active = label == "screen_typing"
    computer = {
        "computer_signal_valid": True,
        "recent_input": active,
        "idle_seconds": 0.0 if active else ACTIVE_THRESHOLD_SECONDS,
    }
    tracker.reset()
    extractor.reset()

    with closing(segment_frames(segment)) as frames:
        for elapsed, frame in frames:
            _, features = observe_frame(frame, detector, verifier, tracker, extractor, now=offset + elapsed)
            if reached(elapsed, next_sample):
                samples.append({**features, **computer})
                next_sample = elapsed + SAMPLE_INTERVAL

    print(f"Completed {label}: {len(samples)} samples")
    return samples


def collect_manifest(segments, detector, verifier, tracker, extractor):
    label = "enroll"
    collected = {}
    offset = 0.0
    try:
        enroll_segment(segments[label], verifier)
        for label, _, _ in STAGES:
            segment = segments[label]
            collected[label] = collect_segment(segment, detector, verifier, tracker, extractor, label, offset)
            offset += segment.end_s - segment.start_s
    except (OSError, RuntimeError, OverflowError, cv2.error) as error:
        raise RuntimeError(f"{label}: {error}") from error
    return collected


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


def paced_file_reader(capture):
    fps = capture.fps()
    if not math.isfinite(fps) or fps <= 0:
        raise RuntimeError("video FPS unavailable")
    deadline = time.monotonic()

    def read():
        nonlocal deadline
        time.sleep(max(0.0, deadline - time.monotonic()))
        deadline = time.monotonic() + 1 / fps
        return capture.read()

    return read


def collect_interactive(source, detector, verifier, tracker, extractor):
    computer = ComputerActivityMonitor()
    camera = open_input(source)
    label = "enroll"
    collected = {}
    try:
        camera.open()
        read = paced_file_reader(camera) if source.kind == "file" else camera.read
        enroll_target(read, verifier)
        for label, instruction, duration in STAGES:
            collected[label] = collect_stage(
                read, detector, verifier, tracker, extractor, computer, label, instruction, duration,
            )
    except (OSError, RuntimeError, cv2.error) as error:
        raise RuntimeError(f"{label}: {error}") from error
    finally:
        camera.release()
        cv2.destroyAllWindows()
    return collected


def make_profile(collected, source, *, from_manifest):
    return {
        "calibration_version": 2,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "camera_id": source.value if source.kind == "camera" else None,
        "source_id": source.id,
        "source_kind": source.kind,
        **({"computer_signal_origin": "manifest"} if from_manifest else {}),
        "states": {
            "screen_study": summarize_samples(collected["screen_reading"] + collected["screen_typing"]),
            "paper_study": summarize_samples(collected["paper_study"]),
            "pause": summarize_samples(collected["pause"]),
            "away": summarize_samples(collected["away"]),
        },
        "stage_details": {label: summarize_samples(samples) for label, samples in collected.items()},
    }


def quality_failures(profile):
    warnings = []
    for label in ("screen_reading", "screen_typing", "paper_study", "pause"):
        stage = profile["stage_details"][label]
        if stage["valid_pose_rate"] < 0.6:
            warnings.append(f"{label}: valid_pose_rate {stage['valid_pose_rate']:.1%} is below 60%")
        if stage["computer_valid_rate"] < 0.8:
            warnings.append(f"{label}: computer_valid_rate {stage['computer_valid_rate']:.1%} is below 80%")

    away = profile["states"]["away"]
    if away["verified_rate"] > 0 or away["tracked_rate"] > 0:
        warnings.append(
            f"away: target associated (verified_rate {away['verified_rate']:.1%}, tracked_rate {away['tracked_rate']:.1%})",
        )
    return warnings


def main(argv=None):
    parser = argparse.ArgumentParser()
    source_group = parser.add_mutually_exclusive_group()
    source_group.add_argument("--camera", type=int, metavar="N", help="camera:N (interactive default: camera:0)")
    source_group.add_argument("--source", help="source id, camera:N, file:PATH, or http:URL")
    parser.add_argument("--sources-config", type=Path, help="TOML video source configuration")
    parser.add_argument("--manifest", type=Path, help="JSON file with enrollment and stage time ranges")
    args = parser.parse_args(argv)
    if args.camera is not None and args.camera < 0:
        parser.error("--camera must be nonnegative")
    selection = f"camera:{args.camera}" if args.camera is not None else args.source
    try:
        if args.manifest is not None:
            segments = read_manifest(args.manifest, args.sources_config, selection)
            source = segments["enroll"].source
        else:
            _, source, _ = load_sources(args.sources_config, "camera:0" if selection is None else selection)
    except (OSError, ValueError, RuntimeError) as error:
        parser.error(str(error))

    try:
        with ExitStack() as cleanup:
            detector = VisionDetector(num_poses=3)
            cleanup.callback(detector.close)
            verifier = TargetVerifier()
            cleanup.callback(verifier.clear)
            tracker = TargetPoseTracker()
            cleanup.callback(tracker.reset)
            extractor = FeatureExtractor()
            if args.manifest is not None:
                collected = collect_manifest(segments, detector, verifier, tracker, extractor)
            else:
                collected = collect_interactive(source, detector, verifier, tracker, extractor)

        profile = make_profile(collected, source, from_manifest=args.manifest is not None)
        warnings = quality_failures(profile)
        if warnings:
            print("Calibration quality check failed:", file=sys.stderr)
            for warning in warnings:
                print(f"- {warning}", file=sys.stderr)
            return 1
        content = json.dumps(profile, indent=2)
        PROFILE_PATH.write_text(content, encoding="utf-8")
        print(content)
        print("Calibration completed!")
        print(f"Profile saved to: {PROFILE_PATH}")
    except KeyboardInterrupt:
        print("Calibration cancelled.", file=sys.stderr)
        return 130
    except (OSError, RuntimeError, cv2.error) as error:
        print(f"Calibration failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
