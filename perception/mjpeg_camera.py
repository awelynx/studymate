
import threading
import time

import cv2
import numpy as np
import requests

from urllib3.exceptions import HTTPError


class MJPEGCamera:
    """Network camera with a latest-frame buffer."""

    def __init__(self, url):
        self.url = url

        self._frame = None
        self._frame_time = 0.0

        self._sequence = 0
        self._last_read = 0

        self._condition = threading.Condition()
        self._stop = threading.Event()
        self._thread = None

        self.connected = False
        self.fps = 0.0

    def open(self):
        if self._thread is not None:
            raise RuntimeError("Camera already opened")

        self._stop.clear()

        self._thread = threading.Thread(
            target=self._receive_loop,
            daemon=True
        )

        self._thread.start()

        deadline = time.monotonic() + 15

        with self._condition:
            while self._frame is None:

                remaining = deadline - time.monotonic()

                if remaining <= 0:
                    break

                self._condition.wait(remaining)

            ready = self._frame is not None

        if not ready:
            self.release()
            raise RuntimeError("Cannot open MJPEG camera")

        print("MJPEG camera opened successfully")

    def _receive_loop(self):

        session = requests.Session()
        session.trust_env = False

        try:
            while not self._stop.is_set():

                try:
                    print("Connecting to:", self.url)

                    with session.get(
                        self.url,
                        stream=True,
                        timeout=(5, 8)
                    ) as response:

                        response.raise_for_status()

                        self.connected = True
                        print("MJPEG stream connected")

                        raw = response.raw

                        count = 0
                        started = time.monotonic()

                        while not self._stop.is_set():

                            line = raw.readline(4096)

                            if not line:
                                raise ConnectionError(
                                    "Stream closed"
                                )

                            if line.strip() != b"--frame":
                                continue

                            length = None

                            while True:
                                line = raw.readline(4096)

                                if not line:
                                    raise ConnectionError(
                                        "Incomplete header"
                                    )

                                if line == b"\r\n":
                                    break

                                if line.lower().startswith(
                                    b"content-length:"
                                ):
                                    length = int(
                                        line.split(b":", 1)[1]
                                    )

                            if length is None or not (
                                0 < length <= 200000
                            ):
                                raise ValueError(
                                    "Invalid JPEG length"
                                )

                            data = raw.read(length)

                            if len(data) != length:
                                raise ConnectionError(
                                    "Incomplete JPEG"
                                )

                            frame = cv2.imdecode(
                                np.frombuffer(
                                    data,
                                    dtype=np.uint8
                                ),
                                cv2.IMREAD_COLOR
                            )

                            if frame is None:
                                continue

                            now = time.monotonic()

                            # Replace the old frame.
                            with self._condition:
                                self._frame = frame
                                self._frame_time = now
                                self._sequence += 1

                                self._condition.notify_all()

                            count += 1

                            elapsed = now - started

                            if elapsed >= 1:
                                self.fps = count / elapsed
                                count = 0
                                started = now

                except (
                    requests.RequestException,
                    HTTPError,
                    OSError,
                    ValueError
                ) as e:

                    print("MJPEG error:", e)

                finally:
                    self.connected = False
                    self.fps = 0.0

                    with self._condition:
                        self._frame = None
                        self._condition.notify_all()

                # Reconnect without a busy loop.
                self._stop.wait(1)

        finally:
            session.close()

    def read(self, timeout=10):

        deadline = time.monotonic() + timeout

        with self._condition:

            while not self._stop.is_set():

                fresh = (
                    self._frame is not None
                    and self._sequence > self._last_read
                    and time.monotonic() - self._frame_time < 2
                )

                if fresh:
                    self._last_read = self._sequence

                    return True, self._frame.copy()

                remaining = deadline - time.monotonic()

                if remaining <= 0:
                    break

                self._condition.wait(remaining)

        return False, None

    def release(self):

        self._stop.set()

        with self._condition:
            self._condition.notify_all()

        if self._thread is not None:
            self._thread.join(timeout=10)

            if not self._thread.is_alive():
                self._thread = None

        self.connected = False
        self.fps = 0.0

        with self._condition:
            self._frame = None

        print("MJPEG camera released")
