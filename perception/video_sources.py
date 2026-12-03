"""Video source registry and capture lifecycle for the perception frame thread."""

from concurrent.futures import Future, TimeoutError
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
import json
import math
import os
from pathlib import Path
from queue import Empty, Full, Queue
import re
import subprocess
import sys
from threading import Lock, TIMEOUT_MAX
from time import monotonic
import tomllib
from urllib.parse import urlsplit

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from perception.camera import Camera

SOURCE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_:-]{0,63}")
RETRY_SECONDS = (1, 2, 5)
READ_FAILURE_GRACE_SECONDS = 1


def public_http_value(url):
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not host:
        return None
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority += f":{port}"
    return authority + parts.path


@dataclass(frozen=True, repr=False)
class VideoSource:
    id: str
    kind: str
    value: int | str
    label: str

    def public(self):
        value = public_http_value(self.value) if self.kind == "http" else self.value
        label = self.label.replace(self.value, value) if self.kind == "http" else self.label
        return {"id": self.id, "kind": self.kind, "value": value, "label": label}

    def snapshot_fields(self, profile):
        camera = profile.get("camera_id")
        calibrated = profile.get("source_id")
        mismatch = None
        if isinstance(calibrated, str) and calibrated:
            mismatch = self.id != calibrated
        elif type(camera) is int:
            mismatch = self.kind != "camera" or self.value != camera
        return {
            "source_id": self.id, "source_kind": self.kind, "calibration_source_mismatch": mismatch,
            **({"replay": True} if self.kind == "file" else {}),
        }


@lru_cache(maxsize=1)
def overlay_font():
    # Pillow searches the platform font directories for these names.
    for name in ("Hiragino Sans GB.ttc", "Arial Unicode.ttf", "msyh.ttc", "NotoSansCJK-Regular.ttc"):
        with suppress(OSError):
            return ImageFont.truetype(name, 16)
    return None


@lru_cache(maxsize=32)
def label_mask(label):
    font = overlay_font()
    if font is None:
        return None
    left, top, right, bottom = font.getbbox(label)
    image = Image.new("1", (right - left, bottom - top))
    ImageDraw.Draw(image).text((-left, -top), label, font=font, fill=1)
    return np.asarray(image)


def draw_source_label(frame, source):
    label = f"Source: {source.public()['label']}"
    if not label.isascii():
        mask = label_mask(label)
        if mask is not None:
            height = min(mask.shape[0], max(0, frame.shape[0] - 8))
            width = min(mask.shape[1], max(0, frame.shape[1] - 10))
            frame[8:8 + height, 10:10 + width][mask[:height, :width]] = (0, 255, 255)
            return
        label = f"Source: {source.id}"
    cv2.putText(frame, label, (10, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 255, 255), 1)


def camera_source(index, name=None):
    label = f"{name}（摄像头 {index}）" if name else f"摄像头 {index}"
    return VideoSource(f"camera:{index}", "camera", index, label)


def camera_sources():
    if sys.platform == "darwin":
        try:
            data = subprocess.run(
                ["system_profiler", "SPCameraDataType", "-json"], capture_output=True, check=True, timeout=2,
            )
            names = json.loads(data.stdout)["SPCameraDataType"]
            cameras = [
                camera_source(index, item.get("_name"))
                for index, item in enumerate(names) if isinstance(item, dict)
            ]
            if cameras:
                return cameras
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            pass
    return [camera_source(0)]


def configured_source(row, directory):
    if not isinstance(row, dict) or set(row) != {"id", "kind", "value", "label"}:
        raise ValueError("each source needs id, kind, value and label")
    key, kind, value, label = (row[k] for k in ("id", "kind", "value", "label"))
    if not isinstance(key, str) or not SOURCE_ID.fullmatch(key):
        raise ValueError("invalid video source id")
    if not isinstance(label, str) or not label.strip() or label.splitlines() != [label]:
        raise ValueError("video source label must be a single nonempty line")
    if kind == "camera" and type(value) is int and value >= 0:
        return VideoSource(key, kind, value, label)
    if kind == "file" and isinstance(value, str) and value.strip() and "\x00" not in value:
        return VideoSource(key, kind, str((directory / Path(value).expanduser()).resolve()), label)
    if kind == "http" and isinstance(value, str) and public_http_value(value) is not None:
        return VideoSource(key, kind, value, label)
    raise ValueError("invalid video source kind or value")


def load_sources(config_path, selection):
    sources = {item.id: item for item in camera_sources()}
    loop_file = True
    if config_path is not None:
        with config_path.open("rb") as stream:
            config = tomllib.load(stream)
        loop_file = config.get("loop_file", True)
        entries = config.get("sources", [])
        if set(config) - {"sources", "loop_file"} or type(loop_file) is not bool or not isinstance(entries, list):
            raise ValueError("invalid video source configuration")
        for row in entries:
            item = configured_source(row, config_path.parent)
            if item.id in sources:
                raise ValueError("duplicate video source id")
            sources[item.id] = item

    if selection in sources:
        return sources, sources[selection], loop_file
    kind, _, value = selection.partition(":")
    if kind == "camera" and value.isascii() and value.isdigit():
        item = camera_source(int(value))
    elif kind in ("file", "http"):
        label = Path(value).name if kind == "file" else public_http_value(value) or ""
        identity = str(Path(value).expanduser().resolve()) if kind == "file" and "\x00" not in value else label
        key = f"{kind}:{sha256(identity.encode()).hexdigest()[:12]}"
        item = configured_source(
            {"id": key, "kind": kind, "value": value, "label": label}, Path.cwd(),
        )
        for existing in sources.values():
            if (existing.kind, existing.value) == (item.kind, item.value):
                return sources, existing, loop_file
    else:
        raise ValueError("unknown video source")
    if item.id in sources:
        raise ValueError("duplicate video source id")
    sources[item.id] = item
    return sources, item, loop_file


@contextmanager
def quiet_native():
    """OpenCV diagnostics can include an HTTP URL with its original credentials."""
    with open(os.devnull, "wb") as sink:
        saved = [os.dup(fd) for fd in (1, 2)]
        try:
            for fd in (1, 2):
                os.dup2(sink.fileno(), fd)
            yield
        finally:
            for fd, copy in zip((1, 2), saved, strict=True):
                os.dup2(copy, fd)
                os.close(copy)


class OpenCVInput:
    def __init__(self, source):
        self.source = source
        self.cap = None

    def diagnostics(self):
        return quiet_native() if self.source.kind == "http" else nullcontext()

    def open(self):
        # Do not give URL-like file arguments to OpenCV.
        if self.source.kind == "file" and not Path(self.source.value).is_file():
            raise RuntimeError("Cannot open file")
        with self.diagnostics():
            if self.source.kind == "http":
                self.cap = cv2.VideoCapture(self.source.value, cv2.CAP_FFMPEG, [
                    cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 1000, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 1000,
                ])
            else:
                self.cap = cv2.VideoCapture(self.source.value)
        if not self.cap.isOpened():
            raise RuntimeError("Cannot open video source")

    def read(self):
        with self.diagnostics():
            return self.cap.read()

    def fps(self):
        return self.cap.get(cv2.CAP_PROP_FPS)

    def timestamp_seconds(self):
        return self.cap.get(cv2.CAP_PROP_POS_MSEC) / 1000

    def position(self):
        return self.cap.get(cv2.CAP_PROP_POS_FRAMES)

    def seek(self, frame):
        return self.cap.set(cv2.CAP_PROP_POS_FRAMES, frame)

    def release(self):
        if self.cap is not None:
            with self.diagnostics():
                self.cap.release()
            self.cap = None


def open_input(source, camera_factory=Camera):
    return camera_factory(camera_id=source.value) if source.kind == "camera" else OpenCVInput(source)


class VideoCapture:
    def __init__(self, source, *, loop_file, factory=open_input, clock=monotonic):
        self.source = source
        self.loop_file = loop_file
        self.factory = factory
        self.clock = clock
        self.capture = None
        self.offline_reason = None
        self.retry_at = None
        self.retry_index = 0
        self.next_frame_at = 0
        self.frame_interval = 0
        self.read_file_frame = False
        self.read_failed_since = None
        self.needs_reset = False

    def open(self):
        if not self._open(self.source):
            self._unavailable()

    def _open(self, source, position=None):
        capture = None
        try:
            capture = self.factory(source)
            capture.open()
            fps = capture.fps() if source.kind == "file" else None
            if position is not None:
                capture.seek(position)
        except (RuntimeError, OSError, OverflowError, cv2.error):
            if capture is not None:
                with suppress(RuntimeError, OSError, cv2.error):
                    capture.release()
            return False
        self.capture = capture
        self.source = source
        self.frame_interval = (
            1 / (fps if fps and math.isfinite(fps) and fps > 0 else 30)
            if source.kind == "file" else 0
        )
        self.next_frame_at = self.clock()
        self.read_file_frame = False
        self.read_failed_since = None
        return True

    def release(self):
        if self.capture is not None:
            with suppress(RuntimeError, OSError, cv2.error):
                self.capture.release()
            self.capture = None

    def _unavailable(self):
        self.release()
        self.offline_reason = "source_unavailable"
        if self.source.kind != "file":
            delay = RETRY_SECONDS[self.retry_index]
            self.retry_at = self.clock() + delay
            self.retry_index = min(self.retry_index + 1, len(RETRY_SECONDS) - 1)

    def switch(self, destination):
        if destination.id == self.source.id and self.capture is not None:
            return None
        previous = self.source
        position = None
        if self.capture is not None and previous.kind == "file":
            with suppress(RuntimeError, OSError, cv2.error):
                position = self.capture.position()
        prior_offline = self.offline_reason
        self.release()
        if self._open(destination):
            self.offline_reason = self.retry_at = None
            self.retry_index = 0
            self.needs_reset = True
            return None
        if self._open(previous, position):
            self.offline_reason = self.retry_at = None
            if prior_offline is not None:
                self.needs_reset = True
            return "source_open_failed"
        self._unavailable()
        return "source_restore_failed"

    def read(self):
        now = self.clock()
        if self.capture is None:
            if self.retry_at is None or now < self.retry_at:
                return None
            if not self._open(self.source):
                self._unavailable()
                return None
        if now < self.next_frame_at:
            return None

        try:
            ok, frame = self.capture.read()
        except (RuntimeError, OSError, cv2.error):
            ok, frame = False, None

        if ok and frame is not None:
            if self.offline_reason is not None:
                self.needs_reset = True
            self.offline_reason = self.retry_at = None
            self.retry_index = 0
            self.read_failed_since = None
            self.next_frame_at = now + self.frame_interval
            if self.source.kind == "file":
                self.read_file_frame = True
            return frame
        if self.source.kind != "file" and self.offline_reason is None:
            if self.read_failed_since is None:
                self.read_failed_since = now
            deadline = self.read_failed_since + READ_FAILURE_GRACE_SECONDS
            failed_at = self.clock()
            if failed_at < deadline:
                self.next_frame_at = min(failed_at + 0.05, deadline)
                return None

        if self.source.kind == "file" and self.read_file_frame:
            if self.loop_file:
                try:
                    rewound = self.capture.seek(0)
                except (RuntimeError, OSError, cv2.error):
                    rewound = False
                if rewound:
                    self.read_file_frame = False
                    self.needs_reset = True
                    return None
                self.release()
                if self._open(self.source):
                    self.needs_reset = True
                    return None
            self.release()
            self.offline_reason = "source_eof" if not self.loop_file else "source_unavailable"
        else:
            self._unavailable()
        return None


class SourceControls:
    def __init__(self, sources, video):
        self.sources = sources
        self.video = video
        self.requests = Queue(maxsize=32)
        self._switches: dict[Future, str] = {}
        self._lock = Lock()

    def listing(self):
        with self._lock:
            current_id = self.video.source.id
            # The oldest outstanding switch is either running or next in the frame queue.
            target = next(iter(self._switches.values()), None)
        return {
            "sources": [source.public() for source in self.sources.values()],
            "current_id": current_id, "switching": target is not None, "switching_to": target,
        }

    def result(self, error=None):
        return {"ok": error is None, "current_id": self.video.source.id, "error": error}

    def request(self, source_id, *, timeout):
        if not isinstance(source_id, str) or source_id not in self.sources:
            return self.result("unknown_source")
        result = Future()
        with self._lock:
            try:
                self.requests.put_nowait((source_id, result))
            except Full:
                return self.result("source_busy")
            self._switches[result] = source_id
        try:
            return result.result(timeout=min(timeout, TIMEOUT_MAX))
        except TimeoutError:
            with self._lock:
                if result.cancel():
                    self._switches.pop(result)
            return self.result("switch_timeout")

    def process(self, reset):
        try:
            source_id, future = self.requests.get_nowait()
        except Empty:
            return False
        if not future.set_running_or_notify_cancel():
            return False
        try:
            error = self.video.switch(self.sources[source_id])
            if self.video.needs_reset:
                reset()
                self.video.needs_reset = False
        finally:
            with self._lock:
                del self._switches[future]
        future.set_result(self.result(error))
        return True
