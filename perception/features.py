
import argparse
import json
import time

import cv2
import numpy as np

from perception.camera import Camera
from perception.vision import VisionDetector


class FeatureExtractor:
    """Extract activity-related visual features."""

    NOSE = 0
    LEFT_SHOULDER = 11
    RIGHT_SHOULDER = 12
    LEFT_WRIST = 15
    RIGHT_WRIST = 16

    def __init__(self, visibility_threshold=0.5):
        self.threshold = visibility_threshold
        self.previous_wrists = {}
        self.previous_time = None

    def get_point(self, landmarks, index, width, height):
        lm = landmarks[index]

        if (
            lm.visibility is None
            or lm.visibility < self.threshold
            or not (0 <= lm.x <= 1)
            or not (0 <= lm.y <= 1)
        ):
            return None

        return np.array(
            [lm.x * width, lm.y * height],
            dtype=float,
        )

    def reset(self):
        self.previous_wrists = {}
        self.previous_time = None

    def extract(self, result, frame_shape, *, now=None):
        if now is None:
            now = time.monotonic()
        height, width = frame_shape[:2]

        features = {
            "person_detected": False,
            "vision_valid": False,
            "head_position": None,
            "shoulder_width": None,
            "left_wrist_visible": False,
            "right_wrist_visible": False,
            "wrist_motion": None,
        }

        if not result.pose_landmarks:
            self.reset()
            return features

        features["person_detected"] = True
        landmarks = result.pose_landmarks[0]

        def point(index):
            return self.get_point(
                landmarks, index, width, height
            )

        nose = point(self.NOSE)
        left_shoulder = point(self.LEFT_SHOULDER)
        right_shoulder = point(self.RIGHT_SHOULDER)
        left_wrist = point(self.LEFT_WRIST)
        right_wrist = point(self.RIGHT_WRIST)

        features["left_wrist_visible"] = (
            left_wrist is not None
        )

        features["right_wrist_visible"] = (
            right_wrist is not None
        )

        if left_shoulder is None or right_shoulder is None:
            self.reset()
            return features

        shoulder_center = (
            left_shoulder + right_shoulder
        ) / 2

        shoulder_width = float(
            np.linalg.norm(
                left_shoulder - right_shoulder
            )
        )

        if shoulder_width < 1:
            self.reset()
            return features

        features["shoulder_width"] = round(
            shoulder_width, 3
        )

        # Head position relative to shoulders.
        if nose is not None:
            features["head_position"] = round(
                float(
                    (nose[1] - shoulder_center[1])
                    / shoulder_width
                ),
                4,
            )

        # Normalize wrist positions relative to torso.
        current_wrists = {}

        for name, wrist in [
            ("left", left_wrist),
            ("right", right_wrist),
        ]:
            if wrist is not None:
                current_wrists[name] = (
                    (wrist - shoulder_center)
                    / shoulder_width
                )

        motions = []

        if self.previous_time is not None:
            dt = now - self.previous_time

            if 0.001 < dt < 1.0:
                for name, wrist in current_wrists.items():
                    if name in self.previous_wrists:
                        motion = (
                            np.linalg.norm(
                                wrist
                                - self.previous_wrists[name]
                            )
                            / dt
                        )
                        motions.append(float(motion))

        if motions:
            features["wrist_motion"] = round(
                float(np.mean(motions)), 4
            )

        features["vision_valid"] = (
            nose is not None
        )

        self.previous_wrists = current_wrists
        self.previous_time = now

        return features


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--camera", type=int, default=0)
    args = parser.parse_args()

    camera = Camera(camera_id=args.camera)
    detector = VisionDetector()
    extractor = FeatureExtractor()

    last_print = 0

    try:
        camera.open()

        while True:
            success, frame = camera.read()

            if not success:
                print("Camera frame unavailable")
                break

            result = detector.detect(frame)

            features = extractor.extract(
                result, frame.shape
            )

            detector.draw(frame, result)

            # Print JSON once per second.
            now = time.monotonic()

            if now - last_print >= 1:
                print(json.dumps(features))
                last_print = now

            for index, (key, value) in enumerate(
                features.items()
            ):
                cv2.putText(
                    frame,
                    f"{key}: {value}",
                    (10, 25 + index * 25),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.5,
                    (0, 255, 0),
                    1,
                )

            cv2.imshow("StudyMate Features", frame)

            if cv2.waitKey(1) & 0xFF == ord("q"):
                break

    finally:
        camera.release()
        detector.close()
        cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
