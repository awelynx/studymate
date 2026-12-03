from collections.abc import Mapping
from datetime import datetime, UTC
import json
import math
import re

PERSON = "PersonSignal"
PERCEPTION = "PerceptionSnapshot"
PERCEPTION_SOURCE = "studymate_perception"
ENV = "EnvReading"
SESSION = "SessionEvent"
SUGGESTION = "SuggestionRecorded"
FEEDBACK = "FeedbackRecorded"
PROBE = "ProbeAnswered"
AUTO_AWAY = "auto_away"

COMMON_FIELDS = {"type", "event_id", "source", "ts_ms", "data_origin"}
FIELDS = {
    PERSON: {"label", "probs", "quality"},
    ENV: {"co2_ppm", "temperature_c", "humidity_pct", "status"},
    SESSION: {"action", "goal_minutes", "goal_category", "goal_source", "note"},
}
SESSION_ACTIONS = {"start", "pause", "resume", "break_start", "break_end", "stop"}
IDENTIFIER = re.compile(r"[\w][\w.:-]{0,127}")
MAX_TS_MS = 253402300799999


def is_replay_signal(event: dict | None) -> bool:
    return bool(event and event["type"] == PERCEPTION and event["snapshot"].get("source_kind") == "file")


def identifier(value: object, name: str) -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError(f"{name} must be an identifier of up to 128 characters")
    return value


def name(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a nonempty string")
    return value


def number(value: object, name: str, minimum: float = -math.inf, maximum: float = math.inf):
    if type(value) not in (int, float) or not minimum <= value <= maximum:
        raise ValueError(f"invalid {name}")
    try:
        if math.isfinite(value):
            return value
    except OverflowError:
        pass
    raise ValueError(f"invalid {name}")


def perception_event(snapshot: Mapping, data_origin: str = "real") -> dict:
    if not isinstance(snapshot, Mapping) or snapshot.get("source") != PERCEPTION_SOURCE:
        raise ValueError("invalid perception snapshot source")
    snapshot = dict(snapshot)
    name(snapshot.get("activity"), "activity")
    timestamp = name(snapshot.get("timestamp"), "timestamp")
    try:
        observed = datetime.fromisoformat(timestamp)
        if observed.utcoffset() is None:
            raise ValueError("timestamp has no time zone")
        elapsed = observed - datetime(1970, 1, 1, tzinfo=UTC)
        ts_ms = (elapsed.days * 86400 + elapsed.seconds) * 1000 + elapsed.microseconds // 1000
    except (ValueError, OverflowError) as error:
        raise ValueError("perception timestamp must be ISO 8601 with a time zone") from error
    if not 0 <= ts_ms <= MAX_TS_MS:
        raise ValueError("perception timestamp is outside the supported range")
    if data_origin not in ("real", "simulated"):
        raise ValueError("data_origin must be real or simulated")
    try:
        json.dumps(snapshot, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError) as error:
        raise ValueError("invalid perception snapshot JSON") from error
    return {
        "type": PERCEPTION, "event_id": f"{PERCEPTION_SOURCE}:{timestamp}", "source": PERCEPTION_SOURCE,
        "ts_ms": ts_ms, "data_origin": data_origin, "snapshot": snapshot,
    }


def validate_event(event: Mapping, *, allow_goalless: bool = False) -> dict:
    if not isinstance(event, Mapping):
        raise ValueError("event must be an object")
    event = dict(event)
    kind = event.get("type")
    if event.get("source") == PERCEPTION_SOURCE and "activity" in event:
        return perception_event(event, event.get("data_origin", "real"))
    if kind == PERCEPTION:
        return perception_event(event.get("snapshot"), event.get("data_origin", "real"))
    if not isinstance(kind, str) or kind not in FIELDS:
        raise ValueError("unknown event type")
    if event.keys() - (COMMON_FIELDS | FIELDS[kind]):
        raise ValueError(f"unexpected fields for {kind}")

    name(event.get("event_id"), "event_id")
    name(event.get("source"), "source")
    ts_ms = event.get("ts_ms")
    if type(ts_ms) is not int or not 0 <= ts_ms <= MAX_TS_MS:
        raise ValueError("ts_ms must be an integer Unix timestamp in milliseconds")
    if event.get("data_origin") not in ("real", "simulated"):
        raise ValueError("data_origin must be real or simulated")

    if kind == PERSON:
        name(event.get("label"), "label")
        number(event.get("quality"), "quality", 0, 1)
        probs = event.get("probs")
        if probs is None:
            return event
        if not isinstance(probs, dict):
            raise ValueError("probs must be an object")
        for label, probability in probs.items():
            name(label, "probability label")
            number(probability, "probability", 0, 1)
    elif kind == ENV:
        status = event.get("status")
        if status not in ("valid", "warming_up", "unavailable", "crc_error", "sensor_missing"):
            raise ValueError("invalid environment status")
        for field, minimum, maximum in (
            ("co2_ppm", 0, math.inf),
            ("temperature_c", -math.inf, math.inf),
            ("humidity_pct", 0, 100),
        ):
            value = event.get(field)
            if status == "valid" or value is not None:
                number(value, field, minimum, maximum)
    else:
        action = event.get("action")
        if not isinstance(action, str) or action not in SESSION_ACTIONS:
            raise ValueError("invalid session action")
        if action == "start":
            # Require a duration representable with the event clock.
            goal = event.get("goal_minutes")
            if goal is not None or not allow_goalless:
                goal = number(goal, "goal_minutes", 1 / 60_000, MAX_TS_MS / 60_000)
                if ts_ms + round(goal * 60_000) > MAX_TS_MS:
                    raise ValueError("session goal is outside the timestamp range")
            if "goal_category" in event:
                identifier(event["goal_category"], "goal_category")
            if "goal_source" in event and event["goal_source"] not in ("default", "explicit"):
                raise ValueError("invalid session goal source")
            if "note" in event:
                note = name(event["note"], "note")
                if note.splitlines() != [note]:
                    raise ValueError("note must fit on one line")
        elif {"goal_minutes", "goal_category", "goal_source", "note"} & event.keys():
            raise ValueError("only session start can include a goal or note")
    return event


def next_phase(phase: str | None, action: str) -> str | None:
    transitions = {
        (None, "start"): "active",
        ("active", "pause"): "paused",
        ("active", "break_start"): "break",
        ("paused", "break_start"): "break",
        ("paused", "resume"): "active",
        ("break", "break_end"): "active",
    }
    if phase is not None and action == "stop":
        return None
    return transitions.get((phase, action), phase)
