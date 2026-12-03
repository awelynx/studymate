
import argparse
import time

import cv2

from perception.mjpeg_camera import MJPEGCamera


class Camera:
    """Local camera input module for StudyMate."""

    def __init__(self, camera_id=0, width=640, height=480):
        self.camera_id = camera_id
        self.width = width
        self.height = height
        self.cap = None

    def open(self):
        self.cap = cv2.VideoCapture(self.camera_id)

        if not self.cap.isOpened():
            self.release()
            raise RuntimeError("Cannot open camera")

        self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
        self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)

        print("Camera opened successfully")

    def read(self):
        if self.cap is None:
            return False, None

        return self.cap.read()

    def release(self):
        if self.cap is not None:
            self.cap.release()
            self.cap = None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--camera", type=int, default=0)

    parser.add_argument("--camera-url", type=str, default=None)

    args = parser.parse_args()

    if args.camera_url:
        camera = MJPEGCamera(args.camera_url)
    else:
        camera = Camera(camera_id=args.camera)
    previous_time = time.perf_counter()

    try:
        camera.open()

        while True:
            success, frame = camera.read()

            if not success:
                print("Failed to read camera frame")
                break

            current_time = time.perf_counter()
            fps = 1 / max(current_time - previous_time, 1e-6)
            previous_time = current_time

            height, width = frame.shape[:2]

            cv2.putText(
                frame,
                "StudyMate - Camera Test",
                (10, 30),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.7,
                (0, 255, 0),
                2,
            )

            cv2.putText(
                frame,
                f"FPS: {fps:.1f}",
                (10, 60),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.6,
                (0, 255, 0),
                2,
            )

            cv2.putText(
                frame,
                f"Resolution: {width}x{height}",
                (10, 90),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.6,
                (0, 255, 0),
                2,
            )

            cv2.imshow("StudyMate Camera", frame)

            if cv2.waitKey(1) & 0xFF == ord("q"):
                break

    finally:
        camera.release()
        cv2.destroyAllWindows()
        print("Camera released")


if __name__ == "__main__":
    main()
