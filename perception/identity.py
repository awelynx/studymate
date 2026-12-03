
import argparse
from pathlib import Path

import cv2
import numpy as np

from perception.camera import Camera


MODEL_DIR = Path(__file__).resolve().parent / "models"

YUNET_PATH = (
    MODEL_DIR / "face_detection_yunet_2023mar.onnx"
)

SFACE_MODEL_NAME = "sface"
SFACE_MODEL_VERSION = "2021dec"
SFACE_PATH = MODEL_DIR / f"face_recognition_{SFACE_MODEL_NAME}_{SFACE_MODEL_VERSION}.onnx"


class TargetVerifier:
    """Session-local verification of an enrolled user."""

    def __init__(self, threshold=0.5):
        self.threshold = threshold

        self.detector = cv2.FaceDetectorYN.create(
            str(YUNET_PATH),
            "",
            (320, 320),
            0.9,
            0.3,
            5000,
        )

        self.recognizer = cv2.FaceRecognizerSF.create(
            str(SFACE_PATH),
            "",
        )

        self.references = []
        self.target_embedding = None

    @property
    def enrolled(self):
        return self.target_embedding is not None

    def detect_faces(self, frame):
        height, width = frame.shape[:2]

        self.detector.setInputSize((width, height))

        _, faces = self.detector.detect(frame)

        if faces is None:
            return []

        return list(faces)

    def extract_embedding(self, frame, face):
        aligned_face = self.recognizer.alignCrop(
            frame, face
        )

        embedding = self.recognizer.feature(
            aligned_face
        ).flatten()

        norm = np.linalg.norm(embedding)

        if not np.isfinite(norm) or norm < 1e-8:
            return None

        return embedding / norm

    def enrollment_embedding(self, frame, faces):
        # Enrollment requires exactly one visible face.
        if len(faces) != 1:
            print("Enrollment requires one visible face.")
            return None

        face = faces[0]

        if min(face[2], face[3]) < 80:
            print("Move closer for enrollment.")
            return None

        return self.extract_embedding(frame, face)

    def enroll(self, frame, faces):
        embedding = self.enrollment_embedding(frame, faces)
        if embedding is None:
            return False

        self.references.append(embedding)

        reference = np.mean(
            self.references, axis=0
        )

        norm = np.linalg.norm(reference)

        if norm < 1e-8:
            self.clear()
            return False

        self.target_embedding = reference / norm

        print(
            f"Enrollment samples: "
            f"{len(self.references)}"
        )

        return True

    def verify(self, frame, faces):
        target = self.target_embedding
        if target is None:
            return {
                "status": "not_enrolled",
                "target_bbox": None,
                "similarity": None,
            }

        matches = []

        for face in faces:
            embedding = self.extract_embedding(
                frame, face
            )

            if embedding is None:
                continue

            similarity = float(
                np.dot(
                    target,
                    embedding,
                )
            )

            if similarity >= self.threshold:
                matches.append(
                    (similarity, face)
                )

        if len(matches) != 1:
            return {
                "status": (
                    "ambiguous"
                    if len(matches) > 1
                    else "unknown"
                ),
                "target_bbox": None,
                "similarity": None,
            }

        similarity, face = matches[0]

        return {
            "status": "matched",
            "target_bbox": [
                int(v) for v in face[:4]
            ],
            "similarity": round(similarity, 4),
        }

    def load_embedding(self, vector):
        self.references.clear()
        self.target_embedding = np.asarray(vector, dtype=np.float32)

    def clear(self):
        self.references.clear()
        self.target_embedding = None


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--camera", type=int, default=0
    )

    parser.add_argument(
        "--threshold", type=float, default=0.5
    )

    args = parser.parse_args()

    camera = Camera(camera_id=args.camera)

    verifier = TargetVerifier(
        threshold=args.threshold
    )

    try:
        camera.open()

        while True:
            success, frame = camera.read()

            if not success:
                break

            faces = verifier.detect_faces(frame)

            result = verifier.verify(frame, faces)

            # Draw only the matched session target.
            bbox = result["target_bbox"]

            display = frame.copy()

            if bbox is not None:
                x, y, w, h = bbox

                cv2.rectangle(
                    display,
                    (x, y),
                    (x + w, y + h),
                    (0, 255, 0),
                    2,
                )

                cv2.putText(
                    display,
                    "Session Target",
                    (x, max(y - 10, 15)),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.6,
                    (0, 255, 0),
                    2,
                )

            lines = [
                f"Faces: {len(faces)}",
                f"Status: {result['status']}",
                f"Samples: {len(verifier.references)}",
                f"Similarity: {result['similarity']}",
                "E: Enroll   R: Reset   Q: Quit",
            ]

            for i, line in enumerate(lines):
                cv2.putText(
                    display,
                    line,
                    (10, 25 + i * 25),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.55,
                    (0, 255, 255),
                    1,
                )

            cv2.imshow(
                "StudyMate Target Verification",
                display,
            )

            key = cv2.waitKey(1) & 0xFF

            if key == ord("e"):
                verifier.enroll(frame, faces)

            elif key == ord("r"):
                verifier.clear()
                print("Enrollment cleared.")

            elif key == ord("q"):
                break

    finally:
        verifier.clear()
        camera.release()
        cv2.destroyAllWindows()

        print("Session ended.")


if __name__ == "__main__":
    main()
