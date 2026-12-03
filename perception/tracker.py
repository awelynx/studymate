
import argparse
import json
import math
import time
from pathlib import Path
from queue import Empty, Queue
from types import SimpleNamespace

import cv2
import numpy as np

from perception.camera import Camera
from perception.classifier import ActivityClassifier
from perception.computer_activity import ComputerActivityMonitor
from perception.enrollment import DEFAULT_ENROLLMENT_PATH, EnrollmentControl, EnrollmentStore
from perception.evaluate import EvaluationRecorder
from perception.expression import ExpressionDetector
from perception.identity import SFACE_MODEL_NAME, SFACE_MODEL_VERSION, TargetVerifier
from perception.interface import STATE_PATH_ENV, StatePublisher
from perception.local_preview import LocalPerceptionServer
from perception.managed import is_managed
from perception.smoothing import ActivitySmoother
from perception.uncalibrated import DEFAULT_IDLE_SECONDS, UncalibratedFallback
from perception.vision import VisionDetector
from perception.features import FeatureExtractor
from perception.video_sources import SourceControls, VideoCapture, draw_source_label, load_sources, open_input

NO_COMPUTER_INPUT = {"computer_signal_valid": False, "recent_input": None, "idle_seconds": None}


class TargetPoseTracker:
    """Associate a verified face with a pose and track it across frames."""

    HEAD_LANDMARKS = [0, 2, 5]

    def __init__(self, max_unverified_seconds=8.0):
        self.max_unverified_seconds = max_unverified_seconds
        self.max_frame_gap = 1.0
        self.reset()

    def reset(self):
        self.previous_center = None
        self.previous_width = None
        self.verified_center = None
        self.verified_width = None
        self.last_verified_time = None
        self.last_seen_time = None

    def associate(self, pose_result, bbox, frame_shape):
        if bbox is None:
            return None

        height, width = frame_shape[:2]
        x, y, w, h = bbox

        # Allow small localization differences.
        margin_x = w * 0.15
        margin_y = h * 0.15

        candidates = []

        for landmarks in pose_result.pose_landmarks:
            votes = 0

            for index in self.HEAD_LANDMARKS:
                lm = landmarks[index]

                if (
                    lm.visibility is None
                    or lm.visibility < 0.5
                ):
                    continue

                px = lm.x * width
                py = lm.y * height

                inside = (
                    x - margin_x <= px
                    <= x + w + margin_x
                    and y - margin_y <= py
                    <= y + h + margin_y
                )

                if inside:
                    votes += 1

            if votes >= 2:
                candidates.append(landmarks)

        # Reject ambiguous associations.
        if len(candidates) != 1:
            return None

        return candidates[0]

    def pose_geometry(self, landmarks, frame_shape):
        height, width = frame_shape[:2]
        points = []
        for index in (11, 12):
            lm = landmarks[index]
            if (
                lm.visibility is None
                or lm.visibility < 0.5
                or not (0 <= lm.x <= 1)
                or not (0 <= lm.y <= 1)
            ):
                return None
            points.append(np.array([lm.x * width, lm.y * height], dtype=float))

        left, right = points
        center = (left + right) / 2
        shoulder_width = float(np.linalg.norm(left - right))
        if shoulder_width < 1:
            return None
        return center, shoulder_width

    def has_visible_face(self, center, width, faces):
        cx, cy = center
        for face in faces:
            x, y, w, h = face[:4]
            face_x = x + w / 2
            face_y = y + h / 2
            if (
                abs(face_x - cx) <= 0.65 * width
                and cy - 1.2 * width <= face_y <= cy + 0.2 * width
            ):
                return True
        return False

    def update(self, pose_result, identity, faces, frame_shape, *, now=None):
        if now is None:
            now = time.monotonic()
        if identity["status"] == "matched":
            target = self.associate(pose_result, identity["target_bbox"], frame_shape)
            if target is None:
                self.reset()
                return None, "unknown"
            geometry = self.pose_geometry(target, frame_shape)
            if geometry is None:
                self.reset()
                return None, "unknown"

            center, width = geometry
            self.previous_center = center
            self.previous_width = width
            self.verified_center = center.copy()
            self.verified_width = width
            self.last_verified_time = now
            self.last_seen_time = now
            return target, "verified"

        if (
            identity["status"] == "not_enrolled"
            or self.last_verified_time is None
            or now - self.last_verified_time > self.max_unverified_seconds
            or now - self.last_seen_time > self.max_frame_gap
        ):
            self.reset()
            return None, "unknown"

        # Bound motion between frames and drift from the last verified pose.
        candidates = []
        for landmarks in pose_result.pose_landmarks:
            geometry = self.pose_geometry(landmarks, frame_shape)
            if geometry is None:
                continue
            center, width = geometry
            if (
                np.linalg.norm(center - self.previous_center) > 0.5 * self.previous_width
                or not (0.75 <= width / self.previous_width <= 1.33)
                or np.linalg.norm(center - self.verified_center) > self.verified_width
                or not (0.65 <= width / self.verified_width <= 1.5)
            ):
                continue

            if self.has_visible_face(center, width, faces):
                self.reset()
                return None, "unknown"
            candidates.append((landmarks, center, width))

        if len(candidates) > 1:
            self.reset()
        if len(candidates) != 1:
            return None, "unknown"

        target, self.previous_center, self.previous_width = candidates[0]
        self.last_seen_time = now
        return target, "tracked"


def port_number(value):
    port = int(value)
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return port


def parse_args(argv=None):
    parser = argparse.ArgumentParser()
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--camera", type=int, metavar="N", help="camera:N (default: camera:0)")
    source.add_argument("--source", help="source id, camera:N, file:PATH, or http:URL")
    parser.add_argument("--sources-config", type=Path, metavar="PATH", help="TOML video source configuration")
    parser.add_argument("--uncalibrated-fallback", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--uncalibrated-idle-seconds", type=float, default=DEFAULT_IDLE_SECONDS)
    parser.add_argument(
        "--state-path", type=Path, metavar="PATH",
        help=f"snapshot path (default: ${STATE_PATH_ENV} or perception/state.json)",
    )
    listener = parser.add_mutually_exclusive_group()
    listener.add_argument(
        "--preview-port", type=port_number, metavar="PORT",
        help="enable MJPEG at http://127.0.0.1:PORT/preview.mjpg (off by default)",
    )
    listener.add_argument(
        "--control-port", type=port_number, metavar="PORT",
        help="enable loopback controls without video (requires --no-window)",
    )
    parser.add_argument(
        "--no-window", action="store_true",
        help=(
            "disable the OpenCV window and its keyboard shortcuts; use Ctrl+C to quit. "
            "Requires --preview-port or --control-port for POST /control/enroll, "
            "/control/reset, /control/evaluation/{1-6}, and /control/evaluation/stop."
        ),
    )
    args = parser.parse_args(argv)
    if args.no_window and not (args.preview_port or args.control_port):
        parser.error("--no-window requires --preview-port or --control-port")
    if args.control_port and not args.no_window:
        parser.error("--control-port requires --no-window")
    if args.camera is not None and args.camera < 0:
        parser.error("--camera must be nonnegative")
    if not math.isfinite(args.uncalibrated_idle_seconds) or args.uncalibrated_idle_seconds <= 0:
        parser.error("--uncalibrated-idle-seconds must be finite and positive")
    try:
        args.sources, args.selected_source, args.loop_file = load_sources(
            args.sources_config, args.source if args.source is not None else f"camera:{args.camera or 0}",
        )
    except (OSError, ValueError):
        parser.error("invalid video source selection or sources configuration")
    return args


def main(argv=None):
    args = parse_args(argv)
    managed = is_managed()
    try:
        classifier = ActivityClassifier()
        vision_baseline = ActivityClassifier()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        classifier = vision_baseline = None
    fallback = (
        UncalibratedFallback(args.uncalibrated_idle_seconds)
        if classifier is None and args.uncalibrated_fallback else None
    )

    video = VideoCapture(
        args.selected_source, loop_file=args.loop_file,
        factory=lambda source: open_input(source, Camera),
    )
    source_controls = SourceControls(args.sources, video)
    detector = VisionDetector(num_poses=3)
    verifier = TargetVerifier()
    enrollment = EnrollmentControl(verifier, EnrollmentStore(
        DEFAULT_ENROLLMENT_PATH, model_name=SFACE_MODEL_NAME, model_version=SFACE_MODEL_VERSION,
    )) if managed else None
    tracker = TargetPoseTracker()
    extractor = FeatureExtractor()
    computer = None
    recorder = EvaluationRecorder()
    smoother = ActivitySmoother()
    publisher = StatePublisher(args.state_path)
    expression_detector = ExpressionDetector()

    last_print = float("-inf")
    last_offline = None
    commands = Queue(maxsize=32) if args.no_window else None
    port = args.preview_port or args.control_port
    server = None

    def describe_source():
        fields = video.source.snapshot_fields(classifier.profile if classifier is not None else {})
        if classifier is None:
            fields["calibration"] = "fallback" if fallback is not None and video.source.kind != "file" else "missing"
        else:
            fields["calibration"] = "source_mismatch" if fields["calibration_source_mismatch"] else "ready"
        return fields

    source_fields = describe_source()

    def reset_pipeline():
        extractor.reset()
        tracker.reset()
        if classifier is not None:
            classifier.reset()
        if fallback is not None:
            fallback.reset()
        smoother.reset()
        if vision_baseline is not None:
            vision_baseline.reset()
        expression_detector.reset()

    try:
        if port is not None:
            server = LocalPerceptionServer(
                port, preview=args.preview_port is not None, commands=commands, sources=source_controls,
                enrollment=enrollment,
            )
            server.start()
        video.open()

        while True:
            if source_controls.process(reset_pipeline):
                source_fields = describe_source()
                last_print = float("-inf")
            frame = video.read()
            if video.needs_reset:
                reset_pipeline()
                video.needs_reset = False
                last_print = float("-inf")

            if frame is None:
                now = time.monotonic()
                reason = video.offline_reason
                if reason and (reason != last_offline or now - last_print >= 1):
                    publisher.publish_offline(
                        reason, **source_fields, **(enrollment.snapshot_fields() if enrollment else {}),
                    )
                    last_offline, last_print = reason, now
                if not args.no_window and cv2.waitKey(1) & 0xFF == ord("q"):
                    break
                # Remain responsive to control requests between frames and retry attempts.
                if video.capture is None:
                    time.sleep(0.05)
                elif video.next_frame_at > now:
                    time.sleep(min(video.next_frame_at - now, 0.05))
                continue
            last_offline = None

            start = time.perf_counter()

            # Face verification.
            faces = verifier.detect_faces(frame)
            if enrollment is not None and enrollment.process(frame, faces):
                reset_pipeline()
                recorder.cancel()
                last_print = float("-inf")
            identity = verifier.verify(frame, faces)
            expression_result = expression_detector.detect(frame, identity)

            # Multi-person body pose detection.
            pose_result = detector.detect(frame)

            # Select only the associated target pose.
            target_pose, target_status = tracker.update(
                pose_result,
                identity,
                faces,
                frame.shape,
            )

            selected_result = SimpleNamespace(
                pose_landmarks=(
                    [target_pose]
                    if target_pose is not None
                    else []
                )
            )

            features = extractor.extract(
                selected_result,
                frame.shape,
            )
            shoulder_width = features.get("shoulder_width")
            features["shoulder_ratio"] = (
                shoulder_width / frame.shape[1]
                if shoulder_width is not None
                else None
            )
            replay = video.source.kind == "file"
            if replay:
                computer_features = NO_COMPUTER_INPUT
            else:
                if computer is None:
                    computer = ComputerActivityMonitor()
                computer_features = computer.snapshot()
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            camera_ok = (
                10 < float(gray.mean()) < 245
                and float(gray.std()) > 5
            )
            classification_inputs = dict(
                features=features,
                target_status=target_status,
                raw_pose_count=len(pose_result.pose_landmarks),
                raw_face_count=len(faces),
                camera_ok=camera_ok,
                replay=replay,
            )
            if source_fields["calibration"] == "fallback":
                prediction = fallback.classify(
                    now=time.monotonic(), identity=identity["status"], computer=computer_features,
                    raw_face_count=len(faces), raw_pose_count=len(pose_result.pose_landmarks), camera_ok=camera_ok,
                )
            elif classifier is None:
                prediction = {"activity": "unknown", "reason": "needs_calibration"}
            else:
                prediction = classifier.classify(computer=computer_features, **classification_inputs)
            stable_prediction = smoother.update(prediction["activity"])
            latency = (time.perf_counter() - start) * 1000
            vision_prediction = (
                vision_baseline.classify(computer=NO_COMPUTER_INPUT, **classification_inputs)
                if vision_baseline is not None else {"activity": "unknown", "reason": "needs_calibration"}
            )

            output = {
                "identity_status": identity["status"],
                "target_status": target_status,
                "raw_face_count": len(faces),
                "raw_pose_count": len(pose_result.pose_landmarks),
                "target_pose_detected": target_pose is not None,
                "camera_ok": camera_ok,
                "features": features,
                "computer": computer_features,
                "prediction": prediction,
                "stable_prediction": stable_prediction,
                "expression": expression_result,
            }

            now = time.monotonic()

            if now - last_print >= 1:
                state = publisher.build_state(
                    prediction=prediction,
                    stable_prediction=stable_prediction,
                    target_status=target_status,
                    computer=computer_features,
                )
                state.update({
                    **source_fields,
                    **(enrollment.snapshot_fields() if enrollment else {}),
                    "expression_valid": expression_result["expression_valid"],
                    "facial_expression": expression_result["facial_expression"],
                    "robot_expression_hint": (
                        "standby"
                        if stable_prediction["activity"] == "away"
                        else expression_result["robot_expression_hint"]
                    ),
                })
                publisher.publish(state)
                print(json.dumps(output))
                if verifier.enrolled:
                    recorder.record(
                        output=output,
                        vision_only=vision_prediction["activity"],
                        latency_ms=latency,
                    )
                last_print = now

            key = -1
            if not args.no_window or (server is not None and server.has_viewers):
                # Draw only the selected target pose.
                display = frame.copy()

                detector.draw(
                    display,
                    selected_result,
                )

                bbox = identity["target_bbox"]

                if bbox is not None:
                    x, y, w, h = bbox

                    cv2.rectangle(
                        display,
                        (x, y),
                        (x + w, y + h),
                        (0, 255, 0),
                        2,
                    )

                draw_source_label(display, video.source)
                lines = [
                    f"Identity: {identity['status']}",
                    f"Target: {target_status}",
                    f"Raw: {prediction['activity']}",
                    f"Stable: {stable_prediction['activity']}",
                    f"Expression: {expression_result['facial_expression']}",
                    f"Robot: {expression_result['robot_expression_hint']}",
                    f"Vision Only: {vision_prediction['activity']}",
                    f"Duration: {stable_prediction['state_duration_seconds']}s",
                    f"Reason: {prediction['reason']}",
                    f"Head: {features['head_position']}",
                    f"Idle: {computer_features['idle_seconds']}s",
                    f"Latency: {latency:.1f} ms",
                    f"Samples: {len(verifier.references)}",
                    "E: Enroll  R: Reset  Q: Quit",
                    recorder.status(),
                    "1-6: Evaluate  0: Stop",
                ]
                if video.source.kind == "file":
                    lines.insert(0, "REPLAY")

                for i, line in enumerate(lines, start=1):
                    cv2.putText(
                        display,
                        line,
                        (10, 25 + i * 23),
                        cv2.FONT_HERSHEY_SIMPLEX,
                        0.55,
                        (0, 255, 255),
                        1,
                    )

                if server is not None and server.preview:
                    server.publish_frame(display)
                if not args.no_window:
                    cv2.imshow("StudyMate Target Pose", display)
                    key = cv2.waitKey(1) & 0xFF
            elif server is not None and server.preview:
                # Record a processed frame without rendering an image for an empty stream.
                server.publish_frame(None)

            if commands is not None:
                try:
                    key = commands.get_nowait()
                except Empty:
                    pass

            if key == ord("e"):
                if verifier.enroll(frame, faces):
                    reset_pipeline()
                    recorder.cancel()

            elif key == ord("r"):
                verifier.clear()
                reset_pipeline()
                recorder.cancel()

            elif key in range(ord("1"), ord("6") + 1):
                if verifier.enrolled:
                    recorder.start(chr(key))

            elif key == ord("0"):
                recorder.cancel()

            elif key == ord("q"):
                break

    except KeyboardInterrupt:
        pass
    finally:
        if server is not None:
            server.close()
        publisher.close(**source_fields)
        expression_detector.close()
        verifier.clear()
        detector.close()
        video.release()
        if not args.no_window:
            cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
