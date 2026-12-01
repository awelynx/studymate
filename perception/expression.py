
import json
import time
from pathlib import Path

import cv2
import mediapipe as mp

from perception.camera import Camera
from perception.identity import TargetVerifier


MODEL_PATH = (
    Path(__file__).resolve().parent
    / "models"
    / "face_landmarker.task"
)


class ExpressionDetector:

    ROBOT_MAPPING = {
        "smile": "happy",
        "brow_furrow": "supportive",
        "mouth_open": "surprised",
        "neutral": "neutral",
        "unknown": "neutral",
    }

    def __init__(self, hold_seconds=0.8):

        options = mp.tasks.vision.FaceLandmarkerOptions(
            base_options=mp.tasks.BaseOptions(
                model_asset_path=str(MODEL_PATH)
            ),
            running_mode=mp.tasks.vision.RunningMode.IMAGE,
            num_faces=2,
            output_face_blendshapes=True,
        )

        self.detector = (
            mp.tasks.vision.FaceLandmarker
            .create_from_options(options)
        )

        self.hold_seconds = hold_seconds
        self.reset()

    def reset(self):
        self.stable_expression = "unknown"
        self.candidate = None
        self.candidate_since = None

    def unknown(self):
        self.reset()

        return {
            "expression_valid": False,
            "raw_expression": "unknown",
            "facial_expression": "unknown",
            "robot_expression_hint": "neutral",
            "scores": {},
        }

    def detect(self, frame, identity):

        # Analyze only the verified session target.
        if identity["status"] != "matched":
            return self.unknown()

        bbox = identity.get("target_bbox")

        if bbox is None:
            return self.unknown()

        x, y, w, h = bbox

        if min(w, h) < 60:
            return self.unknown()

        height, width = frame.shape[:2]

        # Crop the matched target's face.
        padding = int(max(w, h) * 0.15)

        x1 = max(0, x - padding)
        y1 = max(0, y - padding)
        x2 = min(width, x + w + padding)
        y2 = min(height, y + h + padding)

        crop = frame[y1:y2, x1:x2]

        if crop.size == 0:
            return self.unknown()

        rgb = cv2.cvtColor(
            crop, cv2.COLOR_BGR2RGB
        )

        image = mp.Image(
            image_format=mp.ImageFormat.SRGB,
            data=rgb,
        )

        result = self.detector.detect(image)

        # Reject missing or ambiguous faces.
        if (
            len(result.face_landmarks) != 1
            or len(result.face_blendshapes) != 1
        ):
            return self.unknown()

        # Check that the detected face is
        # spatially consistent with the target.
        nose = result.face_landmarks[0][1]

        nose_x = x1 + nose.x * crop.shape[1]
        nose_y = y1 + nose.y * crop.shape[0]

        if not (
            x <= nose_x <= x + w
            and y <= nose_y <= y + h
        ):
            return self.unknown()

        blendshapes = {
            item.category_name: float(item.score)
            for item in result.face_blendshapes[0]
        }

        required = [
            "mouthSmileLeft",
            "mouthSmileRight",
            "browDownLeft",
            "browDownRight",
            "jawOpen",
        ]

        if not all(
            name in blendshapes for name in required
        ):
            return self.unknown()

        smile = (
            blendshapes["mouthSmileLeft"]
            + blendshapes["mouthSmileRight"]
        ) / 2

        brow = (
            blendshapes["browDownLeft"]
            + blendshapes["browDownRight"]
        ) / 2

        jaw = blendshapes["jawOpen"]

        # Initial expression rules.
        if smile >= 0.45:
            raw = "smile"

        elif jaw >= 0.35:
            raw = "mouth_open"

        elif brow >= 0.02:
            raw = "brow_furrow"

        else:
            raw = "neutral"

        stable = self.smooth(raw)

        return {
            "expression_valid": True,
            "raw_expression": raw,
            "facial_expression": stable,
            "robot_expression_hint":
                self.ROBOT_MAPPING[stable],
            "scores": {
                "smile": round(smile, 4),
                "brow_furrow": round(brow, 4),
                "mouth_open": round(jaw, 4),
            },
        }

    def smooth(self, raw):

        now = time.monotonic()

        if raw == self.stable_expression:
            self.candidate = None
            self.candidate_since = None

        elif raw != self.candidate:
            self.candidate = raw
            self.candidate_since = now

        elif (
            now - self.candidate_since
            >= self.hold_seconds
        ):
            self.stable_expression = raw
            self.candidate = None
            self.candidate_since = None

        return self.stable_expression

    def close(self):
        self.reset()
        self.detector.close()


def main():

    camera = Camera(camera_id=0)
    verifier = TargetVerifier()
    expression = ExpressionDetector()

    last_print = 0

    try:
        camera.open()

        while True:

            success, frame = camera.read()

            if not success:
                break

            faces = verifier.detect_faces(frame)

            identity = verifier.verify(
                frame, faces
            )

            output = expression.detect(
                frame, identity
            )

            now = time.monotonic()

            if now - last_print >= 0.5:

                print(json.dumps({
                    "identity_status":
                        identity["status"],
                    **output,
                }))

                last_print = now

            display = frame.copy()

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

            scores = output["scores"]

            lines = [
                f"Identity: {identity['status']}",
                f"Raw: {output['raw_expression']}",
                f"Expression: {output['facial_expression']}",
                f"Robot: {output['robot_expression_hint']}",
                f"Smile: {scores.get('smile', '-')}",
                f"Brow: {scores.get('brow_furrow', '-')}",
                f"Mouth: {scores.get('mouth_open', '-')}",
                f"Samples: {len(verifier.references)}",
                "E: Enroll  R: Reset  Q: Quit",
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
                "StudyMate Expression Recognition",
                display,
            )

            key = cv2.waitKey(1) & 0xFF

            if key == ord("e"):
                if verifier.enroll(frame, faces):
                    expression.reset()

            elif key == ord("r"):
                verifier.clear()
                expression.reset()

            elif key == ord("q"):
                break

    finally:
        verifier.clear()
        expression.close()
        camera.release()
        cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
