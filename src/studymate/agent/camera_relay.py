"""Share one XIAO video connection between the dashboard and local perception."""

import asyncio
from contextlib import contextmanager, suppress
from email.message import Message
import logging
from math import ceil
from typing import Literal

import httpx
from anyio import create_task_group
from fastapi.responses import StreamingResponse

from .clock import unix_ms
from .service_types import Payload


IDLE_SECONDS = 10
STALL_SECONDS = 8
MAX_CONNECTION_SECONDS = 300
RETRY_SECONDS = (1, 2, 5, 10)
THERMAL_PROBE_SECONDS = 10
HEADER_LIMIT = 1024
FRAME_LIMIT = 1024 * 1024
LOCAL_CAMERA_PATH = "/internal/camera-preview.mjpg"
CAMERA_ERRORS = {"stream_busy", "temperature_unavailable", "camera_start_failed", "camera_frame_failed"}
PROTECTED_STATES = {"cooling", "thermal_hold"}
RETRYING_STATES = PROTECTED_STATES | {"camera_unavailable"}
LOG = logging.getLogger(__name__)


CameraState = Literal["idle", "connecting", "streaming", "cooling", "thermal_hold", "camera_unavailable"]


class CameraPreviewStatus(Payload):
    status: CameraState
    remaining_seconds: int | None = None
    error: str | None = None
    reason: str | None = None
    retrying: bool
    since_ms: int
    next_retry_ms: int | None
    server_now_ms: int


def local_camera_url(port: int) -> str:
    return f"http://127.0.0.1:{port}{LOCAL_CAMERA_PATH}"


def multipart_boundary(content_type):
    headers = Message()
    headers["Content-Type"] = content_type
    boundary = headers.get_boundary()
    if headers.get_content_type() != "multipart/x-mixed-replace" or not boundary or len(boundary) > 70:
        raise ValueError("invalid multipart boundary")
    return b"--" + boundary.encode("ascii")


async def jpeg_frames(response):
    boundary = multipart_boundary(response.headers.get("content-type", ""))
    pending = bytearray()
    size = None
    async for chunk in response.aiter_raw():
        pending.extend(chunk)
        while pending:
            if size is None:
                if pending.startswith(b"\r\n"):
                    del pending[:2]
                if pending.startswith(boundary + b"--\r\n"):
                    return
                end = pending.find(b"\r\n\r\n")
                if end < 0 and len(pending) <= HEADER_LIMIT:
                    break
                if end < 0 or end > HEADER_LIMIT:
                    raise ValueError("invalid multipart headers")
                marker, *headers = pending[:end].split(b"\r\n")
                if marker != boundary:
                    raise ValueError("unexpected multipart boundary")
                lengths = [line.partition(b":")[2] for line in headers if line.lower().startswith(b"content-length:")]
                if len(lengths) != 1 or not 0 < (size := int(lengths[0])) <= FRAME_LIMIT:
                    raise ValueError("invalid JPEG length")
                del pending[:end + 4]
            if len(pending) < size:
                break
            yield bytes(pending[:size])
            del pending[:size]
            size = None


class CameraRelay:
    def __init__(self, url: str | None, *, clock=unix_ms):
        self.url = url
        self._clock = clock
        self._state: CameraState = "idle" if url else "camera_unavailable"
        self._since_ms = clock()
        self._reason = None if url else "camera_unconfigured"
        self._retry_at: float | None = None
        self._cooling_until: float | None = None
        self._latest: bytes | None = None
        self._subscribers: set[asyncio.Queue[bytes | None]] = set()
        self._task: asyncio.Task | None = None
        self._idle: asyncio.TimerHandle | None = None
        self._closed = False

    def status(self) -> CameraPreviewStatus:
        now = self._clock()
        monotonic_now = asyncio.get_running_loop().time()
        retrying = bool(self._subscribers) and self._state in RETRYING_STATES
        return CameraPreviewStatus(
            status=self._state, reason=self._reason, error=self._reason, retrying=retrying,
            since_ms=self._since_ms, server_now_ms=now,
            next_retry_ms=(now + max(0, ceil((self._retry_at - monotonic_now) * 1000))
                           if retrying and self._retry_at is not None else None),
            remaining_seconds=(max(0, ceil(self._cooling_until - monotonic_now))
                               if self._cooling_until is not None else None),
        )

    def _set_state(self, state: CameraState, reason=None):
        if state != self._state:
            self._since_ms = self._clock()
        self._state = state
        self._reason = reason

    def _start(self):
        if self._task is None and not self._closed and self._subscribers:
            if self._state not in PROTECTED_STATES:
                self._set_state("connecting")
            self._task = asyncio.create_task(self._run())
            self._task.add_done_callback(self._finished)

    def _finished(self, task):
        self._task = None
        if not task.cancelled() and (error := task.exception()) is not None:
            LOG.error("Camera relay failed", exc_info=error)
            self._terminal("camera_unavailable")
        # A viewer may arrive while an old connection is still closing.
        self._start()

    def _disconnect_idle(self):
        self._idle = None
        self._latest = None
        if self._state not in PROTECTED_STATES:
            self._set_state("idle")
        if self._task is not None:
            self._task.cancel()

    @contextmanager
    def subscribe(self):
        queue = asyncio.Queue(maxsize=1)
        if self._closed:
            queue.put_nowait(None)
        else:
            if self._idle is not None:
                self._idle.cancel()
                self._idle = None
            self._subscribers.add(queue)
            if self._latest is not None:
                queue.put_nowait(self._latest)
            self._start()
        try:
            yield self._read(queue)
        finally:
            if queue in self._subscribers:
                self._subscribers.remove(queue)
                if not self._subscribers:
                    if self._state == "streaming":
                        self._idle = asyncio.get_running_loop().call_later(IDLE_SECONDS, self._disconnect_idle)
                    else:
                        if self._state not in PROTECTED_STATES:
                            self._retry_at = None
                            self._unavailable("no_subscribers")
                        if self._task is not None:
                            self._task.cancel()

    @staticmethod
    async def _read(queue):
        while (part := await queue.get()) is not None:
            yield part

    def _publish(self, part):
        for queue in self._subscribers:
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(part)

    def _end_streams(self):
        self._latest = None
        self._publish(None)
        self._subscribers.clear()

    def _unavailable(self, error):
        self._latest = None
        self._cooling_until = None
        self._set_state("camera_unavailable", error)

    def _terminal(self, reason):
        self._retry_at = None
        self._unavailable(reason)
        self._end_streams()

    async def _board_error(self, response, clock):
        await response.aread()
        try:
            body = response.json()
        except ValueError:
            body = None
        error = body.get("error") if isinstance(body, dict) else None
        if response.status_code != 503 or error != "cooling":
            return error if isinstance(error, str) and error in CAMERA_ERRORS else "camera_unavailable"

        try:
            retry = max(1, int(response.headers["Retry-After"]))
        except (KeyError, ValueError):
            retry = RETRY_SECONDS[0]
        remaining = body.get("remaining_seconds")
        if type(remaining) is not int or remaining < 0:
            remaining = retry
        now = clock()
        thermal_hold = body.get("thermal_hold") is True
        self._latest = None
        self._retry_at = now + (THERMAL_PROBE_SECONDS if thermal_hold else retry)
        self._cooling_until = now + remaining
        self._set_state("thermal_hold" if thermal_hold else "cooling")
        return None

    async def _run(self):
        clock = asyncio.get_running_loop().time
        retry_index = 0
        async with httpx.AsyncClient(timeout=httpx.Timeout(None, connect=3), trust_env=False) as client:
            while self._subscribers:
                if self._retry_at is not None:
                    await asyncio.sleep(max(0, self._retry_at - clock()))
                    self._retry_at = None
                frame_deadline = None
                connection_deadline = None
                error = "stream_ended"
                try:
                    async with asyncio.timeout(STALL_SECONDS) as watchdog:
                        async with client.stream("GET", self.url, headers={"Accept-Encoding": "identity"}) as response:
                            if response.status_code in (401, 403):
                                self._terminal("camera_unauthorized")
                                return
                            if response.is_success:
                                now = clock()
                                connection_deadline = now + MAX_CONNECTION_SECONDS
                                frame_deadline = now + STALL_SECONDS
                                watchdog.reschedule(min(frame_deadline, connection_deadline))
                                async for frame in jpeg_frames(response):
                                    frame_deadline = clock() + STALL_SECONDS
                                    watchdog.reschedule(min(frame_deadline, connection_deadline))
                                    retry_index = 0
                                    self._cooling_until = None
                                    self._set_state("streaming")
                                    header = ("--frame\r\nContent-Type: image/jpeg\r\n"
                                              f"Content-Length: {len(frame)}\r\n\r\n").encode("ascii")
                                    self._latest = header + frame + b"\r\n"
                                    self._publish(self._latest)
                            else:
                                error = await self._board_error(response, clock)
                                if error is None:
                                    continue
                except TimeoutError:
                    if frame_deadline is not None and frame_deadline <= connection_deadline:
                        self._terminal("camera_stalled")
                        return
                    if connection_deadline is None:
                        error = "camera_unavailable"
                except httpx.InvalidURL:
                    self._terminal("camera_invalid_url")
                    return
                except httpx.HTTPError:
                    error = "camera_unavailable"
                except ValueError:
                    error = "camera_invalid_stream"
                if not self._subscribers:
                    self._unavailable("no_subscribers")
                    return
                self._unavailable(error)
                self._retry_at = clock() + RETRY_SECONDS[retry_index]
                retry_index = min(retry_index + 1, len(RETRY_SECONDS) - 1)

    async def close(self):
        self._closed = True
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None
        self._end_streams()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)


class CameraStreamResponse(StreamingResponse):
    def __init__(self, relay):
        super().__init__((), media_type="multipart/x-mixed-replace; boundary=frame",
                         headers={"Cache-Control": "no-store"})
        self.relay = relay

    async def __call__(self, scope, receive, send):
        # Watch the disconnect even while no frames are sent during cooldown.
        with self.relay.subscribe() as frames:
            self.body_iterator = frames
            async with create_task_group() as tasks:
                async def watch_disconnect():
                    await self.listen_for_disconnect(receive)
                    tasks.cancel_scope.cancel()

                tasks.start_soon(watch_disconnect)
                with suppress(OSError):
                    await self.stream_response(send)
                tasks.cancel_scope.cancel()
