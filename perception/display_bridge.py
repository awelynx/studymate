
import argparse
import json
import time

from pathlib import Path
from datetime import datetime, timezone

import serial


STATE_PATH = (
    Path(__file__).resolve().parent
    / "state.json"
)

EXPRESSIONS = (
    "neutral",
    "happy",
    "supportive",
    "surprised",
    "listening",
    "thinking",
    "speaking",
    "reminder",
    "standby",
)


def get_expression():

    try:

        state = json.loads(
            STATE_PATH.read_text(
                encoding="utf-8"
            )
        )

        timestamp = datetime.fromisoformat(
            state["timestamp"]
        )

        age = (
            datetime.now(timezone.utc)
            - timestamp
        ).total_seconds()

        # Offline or outdated state.
        if not state.get("online") or age > 3:
            return "standby"

        if state.get("activity") == "away":
            return "standby"

        if not state.get("expression_valid"):
            return "neutral"

        expression = state.get(
            "robot_expression_hint",
            "neutral"
        )

        if expression in EXPRESSIONS:
            return expression

        return "neutral"

    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
    ):

        return "standby"


def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--port",
        default="COM8"
    )

    parser.add_argument(
        "--test",
        action="store_true"
    )

    args = parser.parse_args()

    connection = serial.Serial(
        args.port,
        baudrate=115200,
        timeout=0.3,
        write_timeout=1
    )

    print("Connected:", args.port)

    last_expression = None
    missed_ack = 0

    start = time.monotonic()

    try:

        time.sleep(0.5)

        connection.reset_input_buffer()

        while True:

            if args.test:

                index = int(
                    (time.monotonic() - start) / 5
                ) % len(EXPRESSIONS)

                expression = EXPRESSIONS[index]

            else:

                expression = get_expression()

            command = f"FACE {expression}\n"

            connection.write(
                command.encode("ascii")
            )

            response = connection.readline().decode(
                "utf-8", errors="replace"
            ).strip()

            if response == f"OK {expression}":

                missed_ack = 0

                if expression != last_expression:

                    print(
                        "OLED confirmed:",
                        expression
                    )

                    last_expression = expression

            else:

                missed_ack += 1

                if missed_ack == 5:

                    print(
                        "Warning: no OLED acknowledgement."
                    )

            # Send periodic heartbeat messages.
            time.sleep(0.3)

    except KeyboardInterrupt:

        print("Display bridge stopped.")

    finally:

        try:

            connection.write(
                b"FACE standby\n"
            )

        except serial.SerialException:

            pass

        connection.close()


if __name__ == "__main__":
    main()
