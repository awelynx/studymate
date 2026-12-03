from dataclasses import dataclass
import json
import os
from pathlib import Path

from .events import PERCEPTION, validate_event


def parse_line(line: bytes) -> dict:
    try:
        event = json.loads(line.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError, RecursionError) as error:
        raise ValueError("invalid UTF-8 JSON") from error
    return validate_event(event)


def read_events(path: Path):
    with path.open("rb") as source:
        for ordinal, line in enumerate(source, start=1):
            if line.strip():
                try:
                    yield parse_line(line)
                except ValueError as error:
                    raise ValueError(f"{path}:{ordinal}: {error}") from error


@dataclass
class Follower:
    path: Path
    offset: int = 0
    ordinal: int = 0
    identity: tuple[int, int] | None = None

    def poll(self, store, warn) -> None:
        try:
            source = self.path.open("rb")
        except FileNotFoundError:
            return
        with source:
            info = os.fstat(source.fileno())
            identity = (info.st_dev, info.st_ino)
            if identity != self.identity or info.st_size < self.offset:
                self.offset = self.ordinal = 0
                self.identity = identity
            source.seek(self.offset)
            offset = self.offset
            ordinal = self.ordinal
            events = []
            for line in source:
                if not line.endswith(b"\n"):
                    break
                offset += len(line)
                ordinal += 1
                if line.strip():
                    try:
                        events.append(parse_line(line))
                    except ValueError as error:
                        warn(f"{self.path}:{ordinal}: {error}")
            if events:
                store.ingest_many(events, warn=warn)
            self.offset = offset
            self.ordinal = ordinal


@dataclass
class PerceptionFile:
    path: Path
    last_event_id: str | None = None
    bad_reads: int = 0

    def poll(self, store, warn) -> None:
        try:
            event = parse_line(self.path.read_bytes())
            if event["type"] != PERCEPTION:
                raise ValueError("expected a perception snapshot")
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            self.bad_reads += 1
            return

        if event["event_id"] != self.last_event_id:
            store.ingest(event, warn=warn)
            self.last_event_id = event["event_id"]
