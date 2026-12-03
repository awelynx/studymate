"""Relay state JSON between two computers; Python standard library only.

init/receive run on the feedback Mac. Send runs next to the teammate's
perception program. The receiver exposes no actuator or session endpoints.
"""

import argparse
from datetime import datetime, timezone
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import secrets
import tempfile
import threading
import time
from urllib.parse import urlsplit
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, Request

MAX_BYTES = 16_384
MAX_AGE_SECONDS = 20
ACTIVITIES = {"screen_study", "paper_study", "pause", "away", "unknown"}
FIELDS = {
    "schema_version", "source", "online", "timestamp", "activity", "raw_activity",
    "target_status", "state_duration_seconds", "transition_pending", "decision_ready",
    "computer_signal_valid", "recent_input", "idle_seconds", "reason",
    "expression_valid", "facial_expression", "robot_expression_hint", "data_origin",
    "source_id", "source_kind", "calibration", "calibration_source_mismatch",
}


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix="." + path.name, delete=False) as out:
            name = out.name
            json.dump(value, out, ensure_ascii=False, allow_nan=False)
            out.write("\n")
        os.replace(name, path)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


def validate_snapshot(value, now=None):
    if not isinstance(value, dict):
        raise ValueError("expected a state JSON object")
    if type(value.get("schema_version")) is not int or value["schema_version"] != 1:
        raise ValueError("unsupported schema_version")
    if value.get("source") != "studymate_perception":
        raise ValueError("unexpected perception source")
    if not isinstance(value.get("activity"), str) or value["activity"] not in ACTIVITIES:
        raise ValueError("unknown activity label")
    for field in ("online", "decision_ready", "transition_pending"):
        if type(value.get(field)) is not bool:
            raise ValueError(f"{field} must be boolean")
    if value["decision_ready"] and (
        not value["online"] or value["transition_pending"] or value["activity"] == "unknown"
    ):
        raise ValueError("inconsistent decision readiness")
    try:
        timestamp = datetime.fromisoformat(value["timestamp"])
        if timestamp.utcoffset() is None:
            raise ValueError()
        observed = timestamp.timestamp()
    except (KeyError, TypeError, ValueError, OverflowError):
        raise ValueError("timestamp must be ISO 8601 with a timezone") from None
    age = (time.time() if now is None else now) - observed
    if not -5 <= age <= MAX_AGE_SECONDS:
        raise ValueError("stale snapshot or clock mismatch; check both computer clocks")
    duration = value.get("state_duration_seconds", 0)
    if type(duration) not in (int, float) or not math.isfinite(duration) or duration < 0:
        raise ValueError("invalid state duration")
    origin = value.get("data_origin", "real")
    if origin not in ("real", "simulated"):
        raise ValueError("invalid data_origin")
    # Only state-level fields are transferred; arbitrary image/audio fields
    # are never written to the receiver's state file.
    snapshot = {key: item for key, item in value.items() if key in FIELDS}
    snapshot["data_origin"] = origin
    for key in ("raw_activity", "target_status", "reason", "facial_expression", "robot_expression_hint",
                "source_id", "source_kind", "calibration"):
        if key in snapshot and (not isinstance(snapshot[key], str) or len(snapshot[key]) > 512):
            raise ValueError("invalid state text field")
    for key in ("expression_valid", "computer_signal_valid", "recent_input", "calibration_source_mismatch"):
        if key in snapshot and snapshot[key] is not None and type(snapshot[key]) is not bool:
            raise ValueError("invalid state boolean field")
    if snapshot.get("idle_seconds") is not None:
        idle = snapshot["idle_seconds"]
        if type(idle) not in (int, float) or not math.isfinite(idle) or idle < 0:
            raise ValueError("invalid idle duration")
    if len(json.dumps(snapshot, ensure_ascii=False, allow_nan=False).encode()) > MAX_BYTES:
        raise ValueError("snapshot is too large")
    return snapshot, observed


class SnapshotStore:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.last_observed = float("-inf")
        self.last_snapshot = None
        if self.path.exists():
            try:
                self.last_snapshot, self.last_observed = validate_snapshot(json.loads(self.path.read_text()))
            except (ValueError, OSError):
                pass

    def save(self, raw):
        snapshot, observed = validate_snapshot(raw)
        with self.lock:
            if observed < self.last_observed:
                raise ValueError("out-of-order snapshot")
            if observed == self.last_observed:
                if snapshot != self.last_snapshot:
                    raise ValueError("conflicting snapshot timestamp")
                return "duplicate"
            atomic_json(self.path, snapshot)
            self.last_snapshot, self.last_observed = snapshot, observed
        return "accepted"


class RelayServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, token, path):
        self.token = token
        self.snapshots = SnapshotStore(path)
        super().__init__(address, RelayHandler)


class RelayHandler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(5)

    def log_message(self, *_):
        pass

    def reply(self, status, value):
        data = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        if self.path != "/perception":
            self.reply(404, {"error": "not_found"})
            return
        supplied = self.headers.get("X-StudyMate-Perception-Key", "")
        if not hmac.compare_digest(self.server.token.encode(), supplied.encode()):
            self.reply(401, {"error": "unauthorized"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BYTES:
                self.reply(413, {"error": "invalid_body_size"})
                return
            status = self.server.snapshots.save(json.loads(self.rfile.read(length)))
        except (ValueError, TypeError, UnicodeError, RecursionError):
            self.reply(422, {"error": "invalid_or_stale_snapshot"})
            return
        except OSError:
            self.reply(503, {"error": "state_file_unavailable"})
            return
        self.reply(200, {"status": status})


def read_config(path):
    config = json.loads(Path(path).read_text(encoding="utf-8"))
    url = urlsplit(config["url"])
    if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password:
        raise ValueError("invalid receiver URL")
    if url.path != "/perception" or url.query or url.fragment:
        raise ValueError("receiver URL must end in /perception")
    if not isinstance(config.get("token"), str) or len(config["token"]) < 24:
        raise ValueError("invalid relay key")
    return config


def initialize(args):
    path = Path(args.config)
    if path.exists():
        config = read_config(path)
        config["url"] = args.url
    else:
        config = {"url": args.url, "token": secrets.token_urlsafe(32)}
    # Validate before replacing an existing pairing file.
    parsed = urlsplit(args.url)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.path != "/perception"
            or parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise ValueError("supply the receiver URL ending in /perception")
    atomic_json(path, config)
    print("Private relay pairing file:", path)
    print("Receiver URL:", args.url)
    print("Share this pairing file privately with the teammate; no Feather action token is needed.")


def receive(args):
    config = read_config(args.config)
    with RelayServer((args.host, args.port), config["token"], args.state_path) as server:
        print(f"State receiver listening on {args.host}:{args.port}; output: {args.state_path}", flush=True)
        print("Only authenticated POST /perception is enabled; no board controls are exposed.", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


def send(args):
    config = read_config(args.config)
    opener = build_opener(ProxyHandler({}))
    last_timestamp, last_message = None, None
    while True:
        try:
            raw = json.loads(Path(args.state_path).read_text(encoding="utf-8"))
            snapshot, _ = validate_snapshot(raw)
            if snapshot["timestamp"] != last_timestamp:
                req = Request(config["url"], data=json.dumps(snapshot).encode(), headers={
                    "Content-Type": "application/json", "X-StudyMate-Perception-Key": config["token"],
                })
                with opener.open(req, timeout=5) as response:
                    result = json.load(response)
                if result.get("status") not in ("accepted", "duplicate"):
                    raise ValueError("receiver rejected snapshot")
                last_timestamp = snapshot["timestamp"]
                message = f"Connected: {snapshot['activity']} ({snapshot['data_origin']})"
            else:
                message = last_message
        except (OSError, ValueError, KeyError, TypeError) as error:
            detail = f"HTTP {error.code}" if isinstance(error, HTTPError) else type(error).__name__
            message = f"Waiting for fresh state / receiver: {detail}"
            if args.once:
                print(message)
                return 1
        if message != last_message:
            print(message, flush=True)
            last_message = message
        if args.once:
            return 0
        time.sleep(.5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init")
    init.add_argument("--url", required=True)
    init.add_argument("--config", default="data/local/perception-relay-client.json")
    receiver = sub.add_parser("receive")
    receiver.add_argument("--host", default="0.0.0.0")
    receiver.add_argument("--port", type=int, default=8712)
    receiver.add_argument("--config", default="data/local/perception-relay-client.json")
    receiver.add_argument("--state-path", default="data/local/perception-from-teammate.json")
    sender = sub.add_parser("send")
    sender.add_argument("--config", default="perception-relay-client.json")
    sender.add_argument("--state-path", required=True)
    sender.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if args.command == "init":
        initialize(args)
    elif args.command == "receive":
        receive(args)
    else:
        try:
            return send(args)
        except KeyboardInterrupt:
            return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
