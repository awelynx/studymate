"""Fake perception child for tests and local service verification. It never opens a camera."""

import argparse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import sys
from threading import Event, Thread
import time
from urllib.request import ProxyHandler, build_opener

from perception.interface import StatePublisher
from perception.managed import prepare_child


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--behavior", default=os.environ.get("STUDYMATE_FAKE_PERCEPTION", "normal"))
    parser.add_argument("--observations", type=Path, default=Path("observations.jsonl"))
    parser.add_argument("--no-window", action="store_true")
    parser.add_argument("--source")
    parser.add_argument("--preview-port", type=int)
    parser.add_argument("--state-path", type=Path)
    parser.add_argument("--uncalibrated-fallback", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--uncalibrated-idle-seconds", type=float, default=20)
    args = parser.parse_args()
    assert args.no_window
    prepare_child()
    if agent_port := os.environ.get("STUDYMATE_FAKE_AGENT_PORT"):
        with build_opener(ProxyHandler({})).open(f"http://127.0.0.1:{agent_port}/health", timeout=2) as response:
            assert response.status == 200
    with args.observations.open("a") as log:
        print(json.dumps({
            "pid": os.getpid(), "time": time.monotonic(), "source": args.source,
            "uncalibrated_fallback": args.uncalibrated_fallback, "uncalibrated_idle_seconds": args.uncalibrated_idle_seconds,
        }), file=log)
    print("fake perception stdout", flush=True)
    print("fake perception stderr", file=sys.stderr, flush=True)
    human_exit = {"missing_enrollment": 40, "camera_denied": 42}
    if args.behavior in human_exit:
        raise SystemExit(human_exit[args.behavior])
    if args.behavior == "crash":
        raise SystemExit(7)
    if args.behavior == "ignore_term":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)

    enrolled = Event()
    last_enrollment = None
    if args.behavior not in ("not_enrolled", "missing_calibration", "uncalibrated"):
        enrolled.set()

    class Control(BaseHTTPRequestHandler):
        def do_POST(self):
            nonlocal last_enrollment
            if self.path == "/control/enroll":
                now_ms = time.time_ns() // 1_000_000
                last_enrollment = {
                    "enrollment_id": self.headers.get("X-StudyMate-Enrollment-Id"), "outcome": "saved",
                    "at_ms": now_ms, "enrolled_ms": now_ms, "sample_count": 1,
                }
                enrolled.set()
            self.send_response(202 if self.path == "/control/enroll" else 404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            attempt = last_enrollment
            if attempt is not None and self.path == f"/control/enroll/{attempt['enrollment_id']}":
                data = json.dumps({
                    "attempt": attempt, "observed_ms": time.time_ns() // 1_000_000, "enrolled": True,
                    "enrollment_reason": None, "enrollment": {
                        "enrolled_ms": attempt["enrolled_ms"], "sample_count": attempt["sample_count"],
                    },
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_error(404)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", args.preview_port), Control) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        publisher = StatePublisher(args.state_path)
        count = 0
        while True:
            if args.behavior != "silence" and (args.behavior != "stale" or count == 0):
                fallback = args.behavior == "uncalibrated" and args.uncalibrated_fallback
                missing = args.behavior == "missing_calibration" or (args.behavior == "uncalibrated" and not fallback)
                activity = "unknown" if missing or (fallback and not enrolled.is_set()) else "pause"
                reason = (
                    "needs_calibration" if missing else
                    "uncalibrated_fallback" if fallback and enrolled.is_set() else
                    "target_not_verified" if fallback else "fixture"
                )
                snapshot = publisher.build_state(
                    {"activity": activity, "reason": reason},
                    {"activity": activity, "state_duration_seconds": 30},
                    "verified" if enrolled.is_set() else "unknown",
                    {},
                )
                snapshot.update(source_id=args.source, source_kind="camera", enrolled=enrolled.is_set())
                if last_enrollment is not None:
                    snapshot["enrollment"] = {key: last_enrollment[key] for key in ("enrolled_ms", "sample_count")}
                if missing:
                    snapshot["calibration"] = "missing"
                if fallback:
                    snapshot["calibration"] = "fallback"
                if args.behavior == "source_mismatch":
                    snapshot["calibration_source_mismatch"] = True
                if args.behavior == "old_timestamp":
                    snapshot["timestamp"] = datetime.fromtimestamp(1, timezone.utc).isoformat()
                publisher.publish(snapshot)
                count += 1
                if args.behavior == "block_native":
                    from ctypes import PyDLL

                    PyDLL(None).sleep(30)  # Keep the GIL while the external watchdog proves it can stop us.
            time.sleep(0.05)


if __name__ == "__main__":
    main()
