"""Local storage and controls for the managed target verifier."""

from collections import deque
import json
import math
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile
from threading import Lock
from time import monotonic, time_ns
from uuid import uuid4


DEFAULT_ENROLLMENT_PATH = Path("data/local/perception-enrollment.json")
EMBEDDING_SIZE = 128
ENROLLMENT_WINDOW_S = 10
ENROLLMENT_ID_HEADER = "X-StudyMate-Enrollment-Id"
ENROLLMENT_FIELDS = {"embedding", "enrolled_ms", "sample_count", "model_name", "model_version"}


class EnrollmentStore:
    def __init__(self, path, *, model_name, model_version):
        self.path = Path(path)
        self.model_name = model_name
        self.model_version = model_version

    def load(self):
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, encoding="utf-8") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 8192:
                    raise ValueError("invalid enrollment file")
                value = json.load(stream)
            if not isinstance(value, dict) or value.keys() != ENROLLMENT_FIELDS:
                raise ValueError("invalid enrollment fields")
            if value["model_name"] != self.model_name or value["model_version"] != self.model_version:
                return None, "enrollment_model_mismatch"
            vector = value["embedding"]
            if (
                type(value["enrolled_ms"]) is not int or value["enrolled_ms"] <= 0
                or type(value["sample_count"]) is not int or value["sample_count"] <= 0
                or not isinstance(vector, list) or len(vector) != EMBEDDING_SIZE
                or any(type(item) not in (int, float) or not math.isfinite(item) for item in vector)
                or not math.isclose(math.hypot(*vector), 1, abs_tol=1e-5)
            ):
                raise ValueError("invalid enrollment data")
            return value, None
        except FileNotFoundError:
            return None, "not_enrolled"
        except (OSError, ValueError, OverflowError, RecursionError):
            return None, "enrollment_load_failed"

    def save(self, vector, *, sample_count):
        value = {
            "embedding": vector, "enrolled_ms": time_ns() // 1_000_000, "sample_count": sample_count,
            "model_name": self.model_name, "model_version": self.model_version,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(value, stream, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(temporary, self.path)
            finally:
                temporary.unlink(missing_ok=True)
        return value

    def clear(self):
        self.path.unlink(missing_ok=True)


class EnrollmentControl:
    def __init__(self, verifier, store):
        self.verifier = verifier
        self.store = store
        self.lock = Lock()
        self.pending = None
        self.deadline = 0.0
        self.results = deque(maxlen=16)
        self.changed = False
        self.metadata = None
        record, self.reason = store.load()
        if record is not None:
            self.load_record(record)

    def load_record(self, record):
        self.verifier.load_embedding(record["embedding"])
        self.metadata = {"enrolled_ms": record["enrolled_ms"], "sample_count": record["sample_count"]}

    def request(self, enrollment_id=None):
        with self.lock:
            self.expire()
            if self.pending is not None:
                return False, self.pending
            self.pending = enrollment_id or uuid4().hex
            self.deadline = monotonic() + ENROLLMENT_WINDOW_S
            return True, self.pending

    def finish(self, outcome):
        result = {"enrollment_id": self.pending, "outcome": outcome, "at_ms": time_ns() // 1_000_000}
        if outcome == "saved":
            result.update(self.metadata)
        self.results.append(result)
        self.pending = None

    def expire(self):
        if self.pending is not None and monotonic() >= self.deadline:
            self.finish("no_qualified_frames")

    def result(self, enrollment_id, *, cancel=False):
        with self.lock:
            self.expire()
            if cancel and self.pending == enrollment_id:
                self.finish("cancelled")
            attempt = next((item for item in reversed(self.results) if item["enrollment_id"] == enrollment_id), None)
            if attempt is None:
                return None
            return {"attempt": attempt, "observed_ms": time_ns() // 1_000_000, **self.fields()}

    def process(self, frame, faces):
        with self.lock:
            changed, self.changed = self.changed, False
            self.expire()
            if self.pending is None:
                return changed
            vector = self.verifier.enrollment_embedding(frame, faces)
            self.expire()
            if vector is None or self.pending is None:
                return changed
            try:
                record = self.store.save(vector.tolist(), sample_count=1)
            except OSError:
                self.reason = "enrollment_save_failed"
                self.finish("save_failed")
                return changed
            self.load_record(record)
            self.reason = None
            self.finish("saved")
            return True

    def clear(self):
        with self.lock:
            self.expire()
            self.store.clear()
            self.verifier.clear()
            self.metadata = None
            if self.pending is not None:
                self.finish("cancelled")
            self.changed = True
            self.reason = "not_enrolled"

    def snapshot_fields(self):
        with self.lock:
            return self.fields()

    def fields(self):
        return {"enrolled": self.verifier.enrolled, "enrollment_reason": self.reason, "enrollment": self.metadata}
