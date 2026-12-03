
import argparse
import json
import time
from types import SimpleNamespace

import cv2
import numpy as np

from perception.camera import Camera, MJPEGCamera
from perception.classifier import PROFILE_PATH, ActivityClassifier
from perception.computer_activity import ComputerActivityMonitor
from perception.evaluate import (
    EvaluationRecorder,
    PREP_SECONDS,
    SAMPLE_SECONDS,
    nonnegative_seconds,
    positive_seconds,
)
from perception.expression import ExpressionDetector
from perception.identity import TargetVerifier
from perception.interface import StatePublisher
from perception.smoothing import ActivitySmoother
from perception.vision import VisionDetector
from perception.features import FeatureExtractor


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

    def update(self, pose_result, identity, faces, frame_shape):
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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--camera", type=int, default=0)
    parser.add_argument("--camera-url", type=str, default=None)
    parser.add_argument("--eval-duration", type=positive_seconds, default=SAMPLE_SECONDS,
                        help="evaluation sampling window in seconds (default: %(default)s)")
    parser.add_argument("--eval-prep", type=nonnegative_seconds, default=PREP_SECONDS,
                        help="evaluation preparation time in seconds (default: %(default)s)")
    parser.add_argument("--eval-mode", choices=("activity", "expression"), default="activity")
    args = parser.parse_args()

    if args.camera_url:
        camera = MJPEGCamera(args.camera_url)
    else:
        camera = Camera(camera_id=args.camera)
    detector = VisionDetector(num_poses=3)
    verifier = TargetVerifier()
    tracker = TargetPoseTracker()
    extractor = FeatureExtractor()
    computer = ComputerActivityMonitor()
    profile_path = PROFILE_PATH
    if args.camera_url:
        profile_path = PROFILE_PATH.with_name("target_calibration_xiao.json")
    classifier = ActivityClassifier(profile_path=profile_path)
    vision_baseline = ActivityClassifier(profile_path=profile_path)
    recorder = EvaluationRecorder(args.eval_mode, args.eval_duration, args.eval_prep)
    smoother = ActivitySmoother()
    publisher = StatePublisher()
    expression_detector = ExpressionDetector(hold_seconds=0.2)

    last_print = 0
    last_publish = 0
    camera_lost = False

    try:
        publisher.publish_unavailable("camera_starting")
        camera.open()

        while True:
            if args.camera_url:
                success, frame = camera.read(timeout=1.5)
            else:
                success, frame = camera.read()

            if not success:
                publisher.publish_unavailable(
                    "camera_unavailable"
                )

                if not args.camera_url:
                    break

                if not camera_lost:
                    print("Camera disconnected")

                    extractor.reset()
                    tracker.reset()
                    classifier.reset()
                    smoother.reset()
                    vision_baseline.reset()
                    expression_detector.reset()
                    recorder.cancel("camera_disconnected")

                    camera_lost = True

                import numpy as np

                offline_display = np.zeros(
                    (480, 640, 3),
                    dtype=np.uint8
                )

                cv2.putText(
                    offline_display,
                    "Camera unavailable",
                    (30, 200),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.9,
                    (0, 165, 255),
                    2,
                )

                cv2.putText(
                    offline_display,
                    "Waiting for a fresh frame... Q: Quit",
                    (30, 250),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.6,
                    (255, 255, 255),
                    1,
                )

                cv2.imshow(
                    "StudyMate Target Pose",
                    offline_display
                )

                if cv2.waitKey(1) & 0xFF == ord("q"):
                    break

                continue

            if camera_lost:
                print("Camera recovered")
                camera_lost = False
                last_print = 0
                last_publish = 0

            start = time.perf_counter()

            # Face verification.
            faces = verifier.detect_faces(frame)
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
            computer_features = computer.snapshot()
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            camera_ok = (
                10 < float(gray.mean()) < 245
                and float(gray.std()) > 5
            )
            prediction = classifier.classify(
                features=features,
                computer=computer_features,
                target_status=target_status,
                raw_pose_count=len(pose_result.pose_landmarks),
                raw_face_count=len(faces),
                camera_ok=camera_ok,
            )
            stable_prediction = smoother.update(prediction["activity"])
            latency = (time.perf_counter() - start) * 1000
            vision_prediction = vision_baseline.classify(
                features=features,
                computer={"computer_signal_valid": False, "recent_input": None},
                target_status=target_status,
                raw_pose_count=len(pose_result.pose_landmarks),
                raw_face_count=len(faces),
                camera_ok=camera_ok,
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
            recorder.finish_if_due(now)

            should_print = now - last_print >= 1
            should_publish = now - last_publish >= 0.25
            if should_print or should_publish:
                state = publisher.build_state(
                    prediction=prediction,
                    stable_prediction=stable_prediction,
                    target_status=target_status,
                    computer=computer_features,
                )
                state.update({
                    "expression_valid": expression_result["expression_valid"],
                    "facial_expression": expression_result["facial_expression"],
                    "robot_expression_hint": (
                        "standby"
                        if stable_prediction["activity"] == "away"
                        else expression_result["robot_expression_hint"]
                    ),
                })
                published_state = state
                if state["activity"] == "away":
                    published_state = {
                        **state,
                        "activity": "unknown",
                        "decision_ready": False,
                    }
                if state["raw_activity"] == "away":
                    published_state = {**published_state, "raw_activity": "unknown"}
            if should_publish:
                publisher.publish(published_state)
                last_publish = now

            if should_print:
                print(json.dumps(output))
                if verifier.enrolled:
                    recorder.record(
                        output=output,
                        state=state,
                        vision_only=vision_prediction["activity"],
                        latency_ms=latency,
                        now=now,
                    )
                last_print = now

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

            if args.camera_url:
                display = cv2.resize(display, (640, 480))

            lines = [
                f"Identity: {identity['status']}",
                f"Target: {target_status}",
                f"Raw: {'unknown' if prediction['activity'] == 'away' else prediction['activity']}",
                f"Stable: {'unknown' if stable_prediction['activity'] == 'away' else stable_prediction['activity']}",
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
                f"1-{len(recorder.scenarios)}: Evaluate {args.eval_mode}  0: Stop",
            ]

            for i, line in enumerate(lines):
                cv2.putText(
                    display,
                    line,
                    (10, 25 + i * 23),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.55,
                    (0, 255, 255),
                    1,
                )

            cv2.imshow(
                "StudyMate Target Pose",
                display,
            )

            key = cv2.waitKey(1) & 0xFF

            if key == ord("e"):
                if verifier.enroll(frame, faces):
                    extractor.reset()
                    tracker.reset()
                    classifier.reset()
                    smoother.reset()
                    vision_baseline.reset()
                    recorder.cancel("reenrolled")
                    expression_detector.reset()

            elif key == ord("r"):
                verifier.clear()
                extractor.reset()
                tracker.reset()
                classifier.reset()
                smoother.reset()
                vision_baseline.reset()
                recorder.cancel("reset")
                expression_detector.reset()

            elif chr(key) in recorder.scenarios:
                if verifier.enrolled:
                    recorder.start(chr(key))

            elif key == ord("0"):
                recorder.cancel()

            elif key == ord("q"):
                break

    finally:
        try:
            recorder.cancel("session_ended")
        finally:
            publisher.close()
            expression_detector.close()
            verifier.clear()
            detector.close()
            camera.release()
            cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
