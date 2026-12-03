import time


class ActivitySmoother:
    VALID_STATES = {
        "screen_study",
        "paper_study",
        "pause",
        "away",
        "unknown",
    }

    def __init__(self, switch_seconds=3.0, recovery_seconds=1.0):
        self.switch_seconds = switch_seconds
        self.recovery_seconds = recovery_seconds
        self.reset()

    def reset(self):
        self.stable_activity = "unknown"
        self.candidate_activity = None
        self.candidate_since = None
        self.stable_since = time.monotonic()

    def commit(self, activity, now):
        if activity != self.stable_activity:
            self.stable_activity = activity
            self.stable_since = now
        self.candidate_activity = None
        self.candidate_since = None

    def update(self, activity):
        now = time.monotonic()
        if activity not in self.VALID_STATES:
            activity = "unknown"

        if activity == self.stable_activity:
            self.commit(activity, now)
        else:
            if activity != self.candidate_activity:
                self.candidate_activity = activity
                self.candidate_since = now

            required_seconds = (
                self.recovery_seconds
                if self.stable_activity == "unknown"
                else self.switch_seconds
            )
            if now - self.candidate_since >= required_seconds:
                self.commit(activity, now)

        return {
            "activity": self.stable_activity,
            "state_duration_seconds": round(now - self.stable_since, 3),
        }
