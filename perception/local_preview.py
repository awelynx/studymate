"""Loopback-only streaming and headless controls for the tracker."""

from contextlib import suppress
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from queue import Full
import re
from select import select
from threading import Condition, Thread
from time import time_ns

import cv2

from perception.enrollment import ENROLLMENT_ID_HEADER
from perception.evaluate import SCENARIOS


CONTROL_KEYS = {
    "/control/enroll": ord("e"),
    "/control/reset": ord("r"),
    "/control/evaluation/stop": ord("0"),
    **{f"/control/evaluation/{key}": ord(key) for key in SCENARIOS},
}
BOUNDARY = "frame"
LOOPBACK = "127.0.0.1"
ENROLLMENT_ID = re.compile(r"[0-9a-f]{32}")


class LocalPerceptionServer(ThreadingHTTPServer):
    def __init__(self, port, *, preview, commands=None, sources=None, enrollment=None):
        super().__init__((LOOPBACK, port), _Handler)
        self.preview = preview
        self.commands = commands
        self.sources = sources
        self.enrollment = enrollment
        self.authority = f"{LOOPBACK}:{self.server_port}"
        self._condition = Condition()
        self._viewers = 0
        self._frame_id = 0
        self._last_frame_ms = None
        self._jpeg = None
        self._closed = False
        self._thread = Thread(target=self.serve_forever, daemon=True)

    def start(self):
        self._thread.start()

    @property
    def has_viewers(self):
        with self._condition:
            return self._viewers > 0 and not self._closed

    def publish_frame(self, frame):
        self._last_frame_ms = time_ns() // 1_000_000
        if frame is None or not self.has_viewers:
            return
        success, encoded = cv2.imencode(".jpg", frame)
        if success:
            with self._condition:
                if self._viewers and not self._closed:
                    self._jpeg = encoded.tobytes()
                    self._frame_id += 1
                    self._condition.notify_all()

    def preview_status(self):
        with self._condition:
            return {
                "running": not self._closed and self._thread.is_alive(),
                "last_frame_ms": self._last_frame_ms,
                "clients": self._viewers,
            }

    def stream(self, handler):
        with self._condition:
            self._viewers += 1
        try:
            handler.send_response(HTTPStatus.OK)
            handler.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={BOUNDARY}")
            handler.send_header("Cache-Control", "no-store")
            handler.end_headers()

            frame_id = 0
            while not select([handler.connection], [], [], 0)[0]:
                with self._condition:
                    self._condition.wait_for(
                        lambda: self._closed or self._frame_id != frame_id, timeout=0.25,
                    )
                    if self._closed:
                        return
                    if self._frame_id == frame_id:
                        continue
                    frame_id = self._frame_id
                    jpeg = self._jpeg
                if jpeg is not None:
                    headers = (
                        f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\n"
                        f"Content-Length: {len(jpeg)}\r\n\r\n"
                    ).encode("ascii")
                    handler.wfile.write(headers)
                    handler.wfile.write(jpeg)
                    handler.wfile.write(b"\r\n")
        except OSError:
            pass  # A viewer can disconnect while a frame is being sent.
        finally:
            with self._condition:
                self._viewers -= 1
                if not self._viewers:
                    self._jpeg = None

    def close(self):
        with self._condition:
            self._closed = True
            self._jpeg = None
            self._condition.notify_all()
        if self._thread.is_alive():
            self.shutdown()
            self._thread.join()
        self.server_close()


class _Handler(BaseHTTPRequestHandler):
    # Limit how long a disconnected or slow peer can occupy a request thread.
    timeout = 2

    def log_message(self, format, *args):
        pass

    def do_GET(self):
        path = self.path.partition("?")[0]
        if self.headers.get("Host") != self.server.authority:
            self.reply(HTTPStatus.FORBIDDEN)
        elif path == "/preview/status" and self.server.preview:
            self.json_reply(HTTPStatus.OK, self.server.preview_status())
        elif path == "/preview.mjpg" and self.server.preview:
            self.server.stream(self)
        elif path == "/control/sources" and self.server.sources is not None:
            self.json_reply(HTTPStatus.OK, self.server.sources.listing())
        elif path.startswith("/control/enroll/"):
            self.enrollment_result(path)
        else:
            self.reply(HTTPStatus.NOT_FOUND)

    def control_allowed(self):
        origin = self.headers.get("Origin")
        return (
            self.headers.get("Host") == self.server.authority
            and origin in (None, f"http://{self.server.authority}")
            and self.headers.get("Sec-Fetch-Site") in (None, "same-origin")
        )

    def do_POST(self):
        if not self.control_allowed():
            self.reply(HTTPStatus.FORBIDDEN)
            return
        path = self.path.partition("?")[0]
        if path == "/control/source" and self.server.sources is not None:
            self.switch_source()
            return
        if self.server.enrollment is not None:
            if path == "/control/enroll":
                enrollment_id = self.headers.get(ENROLLMENT_ID_HEADER)
                if enrollment_id is not None and not ENROLLMENT_ID.fullmatch(enrollment_id):
                    self.reply(HTTPStatus.BAD_REQUEST)
                    return
                accepted, active_id = self.server.enrollment.request(enrollment_id)
                status = HTTPStatus.ACCEPTED if accepted else HTTPStatus.SERVICE_UNAVAILABLE
                self.reply(status, headers={ENROLLMENT_ID_HEADER: active_id})
                return
            if path == "/control/reset":
                self.clear_enrollment(HTTPStatus.ACCEPTED)
                return
        key = CONTROL_KEYS.get(path)
        if key is None or self.server.commands is None:
            self.reply(HTTPStatus.NOT_FOUND)
            return
        try:
            self.server.commands.put_nowait(key)
        except Full:
            self.reply(HTTPStatus.SERVICE_UNAVAILABLE)
        else:
            self.reply(HTTPStatus.ACCEPTED)

    def do_DELETE(self):
        path = self.path.partition("?")[0]
        if not self.control_allowed():
            self.reply(HTTPStatus.FORBIDDEN)
        elif path == "/control/enroll" and self.server.enrollment is not None:
            self.clear_enrollment(HTTPStatus.NO_CONTENT)
        elif path.startswith("/control/enroll/"):
            self.enrollment_result(path, cancel=True)
        else:
            self.reply(HTTPStatus.NOT_FOUND)

    def enrollment_result(self, path, *, cancel=False):
        enrollment_id = path.removeprefix("/control/enroll/")
        if not self.control_allowed():
            self.reply(HTTPStatus.FORBIDDEN)
        elif self.server.enrollment is None or not ENROLLMENT_ID.fullmatch(enrollment_id):
            self.reply(HTTPStatus.NOT_FOUND)
        elif (result := self.server.enrollment.result(enrollment_id, cancel=cancel)) is None:
            self.reply(HTTPStatus.ACCEPTED)
        else:
            self.json_reply(HTTPStatus.OK, result)

    def clear_enrollment(self, success):
        try:
            self.server.enrollment.clear()
        except OSError:
            self.reply(HTTPStatus.INTERNAL_SERVER_ERROR)
        else:
            self.reply(success)

    def switch_source(self):
        controls = self.server.sources
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4096:
                raise ValueError
            timeout = float(self.headers.get("X-StudyMate-Switch-Timeout-Seconds", "5"))
            if not math.isfinite(timeout) or timeout <= 0:
                raise ValueError
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict) or set(payload) != {"id"} or not isinstance(payload["id"], str):
                raise ValueError
        except (ValueError, OSError):
            self.json_reply(HTTPStatus.BAD_REQUEST, controls.result("invalid_source_request"))
            return
        result = controls.request(payload["id"], timeout=timeout)
        status = {
            "unknown_source": HTTPStatus.NOT_FOUND,
            "source_busy": HTTPStatus.SERVICE_UNAVAILABLE,
            "switch_timeout": HTTPStatus.GATEWAY_TIMEOUT,
        }.get(result["error"], HTTPStatus.OK if result["ok"] else HTTPStatus.CONFLICT)
        # A proxy that timed out may already have closed its connection.
        with suppress(OSError):
            self.json_reply(status, result)

    def json_reply(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def reply(self, status, *, headers=None):
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", "0")
        self.end_headers()
