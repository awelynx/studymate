"""Identity and input based activity estimates while personal calibration is missing."""

DEFAULT_IDLE_SECONDS = 20.0
AWAY_SECONDS = 5.0


class UncalibratedFallback:
    def __init__(self, idle_seconds=DEFAULT_IDLE_SECONDS):
        self.idle_seconds = idle_seconds
        self.reset()

    def reset(self):
        self.confirmed_target = False
        self.empty_since = None

    def classify(self, *, now, identity, computer, raw_face_count, raw_pose_count, camera_ok):
        if identity == "not_enrolled":
            self.reset()
            return {"activity": "unknown", "reason": "target_not_verified"}
        if not camera_ok:
            self.empty_since = None
            return {"activity": "unknown", "reason": "camera_quality_insufficient"}

        matched = identity == "matched"
        if matched:
            self.confirmed_target = True
        idle = computer.get("idle_seconds")
        if computer.get("computer_signal_valid") is not True or idle is None:
            self.empty_since = None
            return {"activity": "unknown", "reason": "computer_signal_invalid"}
        if matched:
            self.empty_since = None
            return {
                "activity": "screen_study" if idle < self.idle_seconds else "pause",
                "reason": "uncalibrated_fallback",
            }

        if self.confirmed_target and raw_face_count == raw_pose_count == 0 and computer.get("recent_input") is False:
            if self.empty_since is None:
                self.empty_since = now
            if now - self.empty_since >= AWAY_SECONDS:
                return {"activity": "away", "reason": "uncalibrated_fallback"}
        else:
            self.empty_since = None
        return {"activity": "unknown", "reason": "target_not_verified"}
