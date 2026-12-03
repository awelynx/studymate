
import argparse
import time
from pathlib import Path

import cv2
import mediapipe as mp
from mediapipe.tasks import python
from mediapipe.tasks.python import vision

from perception.camera import Camera


MODEL_PATH = (
    Path(__file__).resolve().parent
    / "models"
    / "pose_landmarker_lite.task"
)

# Upper-body skeleton connections
CONNECTIONS = [
    (0, 2), (0, 5),
    (2, 7), (5, 8),
    (11, 12),
    (11, 13), (13, 15),
    (12, 14), (14, 16),
    (11, 23), (12, 24),
    (23, 24),
    (15, 17), (15, 19), (15, 21),
    (16, 18), (16, 20), (16, 22),
]


class VisionDetector:
    """Local body pose detection for StudyMate."""

    def __init__(self, num_poses=1):
        options = vision.PoseLandmarkerOptions(
            base_options=python.BaseOptions(
                model_asset_path=str(MODEL_PATH)
            ),
            running_mode=vision.RunningMode.VIDEO,
            num_poses=num_poses,
            min_pose_detection_confidence=0.5,
            min_pose_presence_confidence=0.5,
            min_tracking_confidence=0.5,
        )

        self.detector = (
            vision.PoseLandmarker.create_from_options(options)
        )

        self.last_timestamp = -1

    def detect(self, frame, *, timestamp_ms=None):
        rgb_frame = cv2.cvtColor(
            frame, cv2.COLOR_BGR2RGB
        )

        mp_image = mp.Image(
            image_format=mp.ImageFormat.SRGB,
            data=rgb_frame,
        )

        if timestamp_ms is None:
            timestamp_ms = time.monotonic_ns() // 1_000_000
        timestamp = max(timestamp_ms, self.last_timestamp + 1)

        self.last_timestamp = timestamp

        return self.detector.detect_for_video(
            mp_image, timestamp
        )

    def draw(self, frame, result):
        height, width = frame.shape[:2]

        if not result.pose_landmarks:
            return frame

        landmarks = result.pose_landmarks[0]

        def point(index):
            lm = landmarks[index]
            if (
                lm.visibility is not None
                and lm.visibility >= 0.5
                and 0 <= lm.x <= 1
                and 0 <= lm.y <= 1
            ):
                return (
                    int(lm.x * width),
                    int(lm.y * height),
                )
            return None

        for start, end in CONNECTIONS:
            p1 = point(start)
            p2 = point(end)

            if p1 is not None and p2 is not None:
                cv2.line(
                    frame, p1, p2,
                    (0, 255, 0), 2
                )

        for index in range(len(landmarks)):
            p = point(index)

            if p is not None:
                cv2.circle(
                    frame, p, 3,
                    (0, 255, 255), -1
                )

        return frame

    def close(self):
        self.detector.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--camera", type=int, default=0)
    args = parser.parse_args()

    detector = VisionDetector()
    camera = Camera(camera_id=args.camera)

    try:
        camera.open()

        while True:
            success, frame = camera.read()

            if not success:
                print("Camera frame unavailable")
                break

            start = time.perf_counter()

            result = detector.detect(frame)

            latency = (
                time.perf_counter() - start
            ) * 1000

            pose_detected = bool(result.pose_landmarks)

            frame = detector.draw(frame, result)

            color = (
                (0, 255, 0) if pose_detected
                else (0, 0, 255)
            )

            cv2.putText(
                frame,
                f"Pose detected: {pose_detected}",
                (10, 30),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.7, color, 2
            )

            cv2.putText(
                frame,
                f"Inference: {latency:.1f} ms",
                (10, 60),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.6, color, 2
            )

            cv2.imshow("StudyMate Vision", frame)

            if cv2.waitKey(1) & 0xFF == ord("q"):
                break

    finally:
        detector.close()
        camera.release()
        cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
