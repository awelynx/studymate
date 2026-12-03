import json
import os
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile


STATE_PATH_ENV = "STUDYMATE_PERCEPTION_STATE_PATH"


class StatePublisher:
    def __init__(self, path=None):
        if path is None:
            path = os.environ.get(STATE_PATH_ENV) or None
        self.path = (
            Path(path)
            if path is not None
            else Path(__file__).resolve().with_name("state.json")
        )

    def build_state(self, prediction, stable_prediction, target_status, computer):
        raw_activity = prediction["activity"]
        activity = stable_prediction["activity"]
        pending = raw_activity != activity
        decision_ready = activity != "unknown" and not pending

        return {
            "schema_version": 1,
            "source": "studymate_perception",
            "online": True,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "activity": activity,
            "raw_activity": raw_activity,
            "target_status": target_status,
            "state_duration_seconds": stable_prediction["state_duration_seconds"],
            "transition_pending": pending,
            "decision_ready": decision_ready,
            "computer_signal_valid": computer.get("computer_signal_valid", False),
            "recent_input": computer.get("recent_input"),
            "idle_seconds": computer.get("idle_seconds"),
            "reason": prediction["reason"],
        }

    def publish(self, state):
        temp_path = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent,
                prefix=f".{self.path.name}.", suffix=".tmp", delete=False,
            ) as temp:
                temp_path = Path(temp.name)
                temp.write(json.dumps(state, indent=2))
            os.replace(temp_path, self.path)
            return True
        except OSError as error:
            print("State publishing failed:", error)
            return False
        finally:
            if temp_path is not None:
                with suppress(OSError):
                    temp_path.unlink(missing_ok=True)

    def publish_offline(self, reason, **source_fields):
        return self.publish({
            "schema_version": 1,
            "source": "studymate_perception",
            "online": False,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "activity": "unknown",
            "raw_activity": "unknown",
            "target_status": "unknown",
            "state_duration_seconds": 0,
            "transition_pending": False,
            "decision_ready": False,
            "computer_signal_valid": False,
            "recent_input": None,
            "idle_seconds": None,
            "reason": reason,
            "expression_valid": False,
            "facial_expression": "unknown",
            "robot_expression_hint": "standby",
            **source_fields,
        })

    def close(self, **source_fields):
        self.publish_offline("session_ended", **source_fields)
