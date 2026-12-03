"""Nonblocking HTTP for main-board measurements and authenticated actions."""

import errno
import json
import time

from actuators import CHUNK_BYTES, valid_id

HEADER_LIMIT = 2048
ACTION_LIMIT = 1024
REQUEST_IDLE_MS = 2000
MAX_CLIENTS = 4
WOULD_BLOCK = (errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN))


def same_token(expected, supplied):
    if not expected or len(expected) != len(supplied):
        return False
    difference = 0
    for left, right in zip(expected, supplied):
        difference |= left ^ right
    return difference == 0


class Request:
    def __init__(self, socket, server):
        self.socket, self.server = socket, server
        socket.setblocking(False)
        self.received = self.last_progress = time.ticks_ms()
        self.buffer = bytearray()
        self.phase = "headers"
        self.output = None
        self.sent = 0
        self.audio_id = None
        self.remaining = 0

    def respond(self, value, status="200 OK"):
        body = json.dumps(value).encode()
        header = (
            "HTTP/1.1 %s\r\nContent-Type: application/json\r\nContent-Length: %d\r\n"
            "Cache-Control: no-store\r\nConnection: close\r\n\r\n" % (status, len(body))
        ).encode()
        self.output = memoryview(header + body)
        self.last_progress = time.ticks_ms()
        self.phase = "write"
        self.buffer = None

    def close(self):
        actions = self.server.actions
        if self.audio_id is not None and actions.active is not None and actions.active["id"] == self.audio_id:
            if self.phase == "audio":
                actions.complete("audio_disconnected")
        self.socket.close()

    def read(self, count):
        try:
            return self.socket.read(count)
        except OSError as error:
            if error.args and error.args[0] in WOULD_BLOCK:
                return None
            raise

    def handle_headers(self, headers):
        lines = headers.split(b"\r\n")
        fields = lines[0].split()
        if len(fields) != 3 or not fields[2].startswith(b"HTTP/"):
            raise ValueError("invalid_request")
        method, path, _ = fields
        path, _, query = path.partition(b"?")
        actions = self.server.actions
        if method == b"GET" and path != b"/taps":
            if path == b"/status":
                self.respond(dict(self.server.device.status(), **actions.status()))
            elif path == b"/reading":
                self.respond(self.server.readings.payload())
            elif path == b"/motion" and self.server.accelerometer is not None:
                self.respond(self.server.accelerometer.payload())
            elif path.startswith(b"/action/"):
                action_id = path[len(b"/action/"):].decode()
                result = actions.lookup(action_id) if valid_id(action_id) else None
                if result is None:
                    self.respond({"error": "unknown_action"}, "404 Not Found")
                else:
                    self.respond(result)
            else:
                self.respond({"error": "not_found"}, "404 Not Found")
            return
        polling_taps = method == b"GET" and path == b"/taps" and self.server.accelerometer is not None
        if not polling_taps and (method != b"POST" or path not in (b"/action", b"/audio")):
            self.respond({"error": "not_found"}, "404 Not Found")
            return
        values = {}
        for line in lines[1:]:
            key, separator, value = line.partition(b":")
            key = key.lower()
            if not separator or key in values:
                raise ValueError("invalid_headers")
            values[key] = value.strip()
        if not same_token(self.server.token, values.get(b"x-studymate-token", b"")):
            self.respond({"error": "unauthorized"}, "401 Unauthorized")
            return
        if polling_taps:
            after, boot_id = 0, None
            for item in query.split(b"&") if query else ():
                key, _, value = item.partition(b"=")
                if key == b"after" and value.isdigit() and len(value) <= 12:
                    after = int(value)
                elif key == b"boot_id" and len(value) == 16 and all(char in b"0123456789abcdef" for char in value):
                    boot_id = value.decode()
                else:
                    raise ValueError("invalid_tap_query")
            self.respond(self.server.accelerometer.taps(after, boot_id, self.server.device.uptime_ms))
            return
        length_header = values.get(b"content-length", b"")
        length = int(length_header) if length_header.isdigit() else None
        if path == b"/action":
            if length is None or not 0 < length <= ACTION_LIMIT:
                raise ValueError("invalid_action_length")
            self.phase, self.remaining = "action", length
            return

        action_id = values.get(b"x-action-id", b"").decode()
        if not valid_id(action_id):
            raise ValueError("invalid_id")
        expiry = values.get(b"x-expires-ms", b"")
        try:
            expiry = int(expiry)
        except ValueError:
            expiry = None
        result = actions.start_audio(action_id, length, expiry, self.received)
        if result["result"] != "accepted":
            self.respond(result)
        elif actions.active is not None and self.server.audio_owner is None:
            self.audio_id = action_id
            self.server.audio_owner = self
            self.remaining, self.phase = length, "audio"
        else:
            self.respond(result)

    def handle_action(self):
        try:
            payload = json.loads(bytes(self.buffer[:self.remaining]))
        except ValueError:
            raise ValueError("invalid_json")
        if not isinstance(payload, dict) or not valid_id(payload.get("id")):
            raise ValueError("invalid_id")
        action_id = payload["id"]
        kind = payload.get("kind")
        if kind not in ("display", "gesture", "sound"):
            kind = None
        self.respond(self.server.actions.submit(
            action_id, kind, payload.get("params"), payload.get("expires_ms"), self.received,
        ))

    def handle_audio(self):
        count = min(self.remaining, len(self.buffer), CHUNK_BYTES)
        count -= count % 4
        if not count:
            return
        data = bytes(self.buffer[:count])
        self.buffer = self.buffer[count:]
        self.remaining -= count
        result = self.server.actions.feed_audio(data, final=self.remaining == 0)
        if result is not None:
            self.respond(result)
        elif self.remaining == 0:
            self.phase = "drain"

    def step(self):
        if self.phase == "drain":
            result = self.server.actions.lookup(self.audio_id)
            if result is not None and result["result"] != "accepted":
                self.respond(result)
            return True
        if time.ticks_diff(time.ticks_ms(), self.last_progress) >= REQUEST_IDLE_MS:
            if self.phase != "audio":
                return False
            self.respond(self.server.actions.complete("audio_timeout"))
        if self.phase == "write":
            try:
                count = self.socket.write(self.output[self.sent:])
            except OSError as error:
                if error.args and error.args[0] in WOULD_BLOCK:
                    return True
                raise
            if count:
                self.sent += count
                self.last_progress = time.ticks_ms()
            return self.sent < len(self.output)

        if self.phase == "audio" and len(self.buffer) >= 4:
            self.handle_audio()
            return True
        data = self.read(CHUNK_BYTES if self.phase == "audio" else 512)
        if data is None:
            return True
        if not data:
            return False
        self.last_progress = time.ticks_ms()
        self.buffer.extend(data)
        if self.phase == "headers":
            end = self.buffer.find(b"\r\n\r\n")
            if end >= 0 and end <= HEADER_LIMIT:
                head = bytes(self.buffer[:end])
                self.buffer = self.buffer[end + 4:]
                self.handle_headers(head)
            elif len(self.buffer) > HEADER_LIMIT:
                raise ValueError("request_headers_too_large")
        if self.phase == "action" and len(self.buffer) >= self.remaining:
            self.handle_action()
        elif self.phase == "audio":
            self.handle_audio()
        return True


class MainHTTP:
    def __init__(self, device, readings, actions, *, accelerometer=None):
        self.device, self.readings, self.actions = device, readings, actions
        self.accelerometer = accelerometer
        self.requests = []
        self.audio_owner = None
        try:
            from action_config import TOKEN
            self.token = TOKEN.encode() if isinstance(TOKEN, str) else b""
        except ImportError:
            self.token = b""

    def step(self, connected):
        if connected and len(self.requests) < MAX_CLIENTS:
            client = None
            try:
                client = self.device.accept()
                if client is not None:
                    self.requests.append(Request(client, self))
            except (OSError, MemoryError):
                if client is not None:
                    client.close()
        for request in self.requests[:]:
            try:
                keep = request.step()
            except ValueError as error:
                request.respond({"error": str(error)}, "400 Bad Request")
                keep = True
            except (OSError, MemoryError):
                keep = False
            if not keep:
                try:
                    request.close()
                except OSError:
                    pass
                finally:
                    if request is self.audio_owner:
                        self.audio_owner = None
                    self.requests.remove(request)
