import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path

import cv2
import numpy as np


STATE_PATH = Path(__file__).resolve().parent / "state.json"


class RobotPreview:
    EXPRESSIONS = {"standby", "neutral", "happy", "supportive", "surprised"}

    def __init__(self):
        self.expression = "standby"
        self.activity = "unknown"
        self.cyan = (255, 235, 170)
        self.pink = (180, 155, 245)
        self.dark = (45, 36, 28)

    def read_state(self):
        self.expression = "standby"
        self.activity = "unknown"
        try:
            state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            timestamp = datetime.fromisoformat(state["timestamp"])
            age = (datetime.now(timezone.utc) - timestamp).total_seconds()
            if state.get("online") is not True or age > 5:
                return
            hint = state.get("robot_expression_hint")
            if isinstance(hint, str) and hint in self.EXPRESSIONS:
                self.expression = hint
            activity = state.get("activity")
            if isinstance(activity, str):
                self.activity = activity
        except (OSError, ValueError, KeyError, TypeError):
            return

    def render(self, elapsed):
        frame = np.full((420, 640, 3), self.dark, dtype=np.uint8)
        center = (320, 198 + round(4 * math.sin(elapsed * math.tau / 4)))
        x, y = center
        color = self.pink if self.expression == "happy" else self.cyan
        cv2.ellipse(frame, center, (174, 128), 0, 0, 360, color, 3, cv2.LINE_AA)

        blinking = elapsed % 4.2 >= 4.04
        for eye_x in (x - 65, x + 65):
            eye_y = y - 25
            if blinking or self.expression == "standby":
                cv2.line(frame, (eye_x - 20, eye_y), (eye_x + 20, eye_y),
                         color, 5, cv2.LINE_AA)
            elif self.expression == "happy":
                cv2.ellipse(frame, (eye_x, eye_y), (25, 18), 0, 190, 350,
                            color, 6, cv2.LINE_AA)
            else:
                eye_height = 29 if self.expression == "surprised" else 20
                cv2.ellipse(frame, (eye_x, eye_y), (15, eye_height),
                            0, 0, 360, color, -1, cv2.LINE_AA)
                if self.expression == "supportive":
                    tilt = 8 if eye_x < x else -8
                    cv2.line(frame, (eye_x - 16, eye_y - 34 + tilt),
                             (eye_x + 16, eye_y - 34 - tilt), color, 4, cv2.LINE_AA)

        mouth = (x, y + 34)
        if self.expression == "surprised":
            cv2.ellipse(frame, mouth, (18, 24), 0, 0, 360, color, 5, cv2.LINE_AA)
        elif self.expression == "standby":
            cv2.line(frame, (x - 16, mouth[1]), (x + 16, mouth[1]), color, 4, cv2.LINE_AA)
        else:
            axes = (39, 23) if self.expression == "happy" else (25, 12)
            cv2.ellipse(frame, mouth, axes, 0, 15, 165, color, 5, cv2.LINE_AA)

        cv2.putText(frame, f"{self.activity}  |  {self.expression}", (24, 390),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.65, color, 1, cv2.LINE_AA)
        return frame


def main():
    preview = RobotPreview()
    window = "StudyMate Robot"
    started = time.monotonic()
    next_read = started
    cv2.namedWindow(window)
    try:
        while True:
            now = time.monotonic()
            if now >= next_read:
                preview.read_state()
                next_read = now + 0.25

            cv2.imshow(window, preview.render(now - started))
            if cv2.waitKey(33) & 0xFF in (ord("q"), 27):
                break
            if cv2.getWindowProperty(window, cv2.WND_PROP_VISIBLE) < 1:
                break
    finally:
        cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
