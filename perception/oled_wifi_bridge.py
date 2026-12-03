
import argparse
import json
import os
import time
import uuid

from datetime import datetime, timezone
from pathlib import Path

import requests


STATE_PATH = Path(__file__).with_name("state.json")

EXPRESSIONS = (
    "blink",
    "happy",
    "tired",
    "listening",
    "focus",
    "buddy",
    "supportive",
    "surprised",
    "thinking",
    "relaxed",
    "reminder",
    "standby",
)

EXPRESSION_MAP = {
    "neutral": "blink",
    "happy": "happy",
    "supportive": "supportive",
    "surprised": "surprised",
}

ACTIVITY_MAP = {
    "screen_study": "focus",
    "paper_study": "thinking",
    "pause": "relaxed",
}

class OLEDController:

    def __init__(self, url, token):
        self.url = url.rstrip("/")
        self.session = requests.Session()
        self.session.trust_env = False

        self.session.headers.update({
            "X-StudyMate-Token": token,
        })

    def send(self, expression, hold_s=3, priority=False):

        if expression not in EXPRESSIONS:
            raise ValueError("Unsupported expression")

        action_id = uuid.uuid4().hex

        payload = {
            "id": action_id,
            "kind": "display",
            "params": {
                "expression": expression,
                "hold_s": hold_s,
            },
            "expires_ms": 10000,
        }

        if priority:
            payload["params"]["source"] = "perception"

        response = self.session.post(
            self.url + "/action",
            json=payload,
            timeout=5,
        )

        response.raise_for_status()

        result = response.json()

        print("Expression:", expression)
        print("Response:", result)

        return result

    def wait_done(self, action_id):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                response = self.session.get(
                    self.url + "/action/" + action_id,
                    timeout=(5, 5),
                )
                response.raise_for_status()
                result = response.json()
                if result.get("result") != "accepted":
                    print("Final result:", result)
                    return result
            except requests.Timeout:
                print("Status query timed out, retrying...")
            except requests.ConnectionError:
                print("Connection interrupted, retrying...")
            except requests.RequestException as e:
                print("Status query failed:", e)
                return None
            time.sleep(1)
        print("Action sent, but completion not confirmed")
        return None

    def close(self):
        self.session.close()


class ExpressionSelection:
    def __init__(self):
        self.reset()

    def reset(self):
        self.previous = {}
        self.source = None

    def update(self, face, activity):
        candidates = {"activity": activity, "face": face}
        changed = [
            source for source, expression in candidates.items()
            if expression is not None and expression != self.previous.get(source)
        ]
        if changed and self.source not in changed:
            self.source = changed[0]
        elif not changed and candidates.get(self.source) is None:
            self.source = next(
                (source for source, expression in candidates.items() if expression is not None),
                None,
            )
        self.previous = candidates
        return candidates.get(self.source) or "standby"


def read_expression(selection=None):
    if selection is None:
        selection = ExpressionSelection()
    state = read_online_state()
    if state is None:
        selection.reset()
        return None

    hint = state.get("robot_expression_hint")
    facial_expression = state.get("facial_expression")
    face = None
    if state.get("expression_valid") is True and facial_expression in (
        "neutral", "smile", "brow_furrow", "mouth_open",
    ) and isinstance(hint, str):
        face = EXPRESSION_MAP.get(hint)

    activity = None
    if state.get("decision_ready") is True and state.get("transition_pending") is False:
        activity = ACTIVITY_MAP.get(state["activity"])

    return selection.update(face, activity)


def read_online_state():

    try:
        state = json.loads(
            STATE_PATH.read_text(encoding="utf-8")
        )

        timestamp = datetime.fromisoformat(
            state["timestamp"]
        )

        age = (
            datetime.now(timezone.utc) - timestamp
        ).total_seconds()

        if not 0 <= age <= 3:
            return None

        if state.get("online") is not True:
            return None

        activity = state.get("activity")
        if activity == "away":
            return None
        if activity != "unknown" and activity not in ACTIVITY_MAP:
            return None

        hint = state.get("robot_expression_hint")
        if activity == "unknown" and hint == "standby":
            return None
        return state

    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
    ):
        return None


def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--url",
        required=True,
    )

    parser.add_argument(
        "--test",
        choices=EXPRESSIONS,
    )

    args = parser.parse_args()

    token = os.environ.get("STUDYMATE_TOKEN")

    if not token:
        raise RuntimeError(
            "STUDYMATE_TOKEN is not set"
        )

    oled = OLEDController(args.url, token)

    try:

        if args.test:
            result = oled.send(args.test, hold_s=5)

            if result.get("result") == "accepted":
                oled.wait_done(result["id"])

            return

        print("OLED WiFi Bridge started")
        print("Waiting for perception state...")

        last_expression = None
        last_attempted_expression = None
        last_attempt = 0.0
        last_success = 0.0
        refresh_interval = 5.0
        selection = ExpressionSelection()

        while True:

            expression = read_expression(selection)
            now = time.monotonic()

            if expression is None:
                last_expression = None
                last_attempted_expression = None

            elif (
                (
                    expression != last_expression
                    or now - last_success >= refresh_interval
                )
                and now - last_attempt >= (
                    0.15 if expression != last_attempted_expression else 1.0
                )
            ):

                last_attempt = now
                last_attempted_expression = expression

                try:
                    result = oled.send(expression, priority=True)

                    if result.get("result") in (
                        "accepted", "done"
                    ):
                        last_expression = expression
                        last_success = time.monotonic()

                except requests.RequestException as e:
                    if (
                        e.response is not None
                        and e.response.status_code == 401
                    ):
                        print("Invalid action token")
                        return

                    print("OLED connection error:", e)

            time.sleep(0.15)

    except KeyboardInterrupt:
        print("OLED bridge stopped")

    finally:
        oled.close()


if __name__ == "__main__":
    main()
