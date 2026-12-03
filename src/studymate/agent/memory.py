from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

from .config import Config, STATES, milliseconds
from .events import AUTO_AWAY, ENV, FEEDBACK, MAX_TS_MS, PERCEPTION, PERSON, PROBE, SESSION, SUGGESTION, next_phase, number
from .exploration import EXPLORATION

LabelCalibrator = Callable[[str, dict[str, float]], str]
CONFIRMED_AT_DESK = ("engaged", "pause")
ENGAGEMENT_WINDOW_MS = 10 * 60_000


@dataclass
class Session:
    id: str
    started_ms: int
    goal_ms: int | None
    phase: str = "active"
    active_since: int | None = None
    accrued_ms: int = 0
    last_rest_ms: int | None = None
    away_since_ms: int | None = None
    break_source: str | None = None
    goal_seen: bool = False
    pending_suggestion: bool = False
    pause_seen: bool = False
    pause_suggested: bool = False
    last_pause_conclusion: tuple[str, str | None, str | None, str, str | None, str | None] | None = None
    deferred_states: set[str] = field(default_factory=set)
    next_model_check_ms: int | None = None
    live_selfcheck: bool = False
    shadow_selfcheck: bool = False
    emitted: int = 0
    shadow_suggestions: int = 0
    last_live_ms: int | None = None
    last_shadow_ms: int | None = None
    rejected: int = 0
    last_rejected_ms: int | None = None
    exploration_count: int = 0

    def duration(self, at_ms: int) -> int:
        elapsed = 0 if self.active_since is None else at_ms - self.active_since
        return self.accrued_ms + elapsed


@dataclass
class Memory:
    config: Config
    calibrate: LabelCalibrator | None = None
    session: Session | None = None
    person: dict | None = None
    reading: dict | None = None
    latest_reading: dict | None = None
    co2: deque = field(default_factory=deque)
    transitions: deque = field(default_factory=deque)
    state: str = "unknown"
    state_since: int | None = None
    raw_state: str = "unknown"
    raw_since: int | None = None
    raw_signals: int = 0
    bypass_stabilization: bool = False
    recent_energy: str | None = None
    energy_answered_ms: int | None = None

    def apply(self, event: dict, at_ms: int) -> None:
        kind = event["type"]
        if kind in (PERSON, PERCEPTION):
            self.apply_person(event, at_ms)
        elif kind == ENV:
            if self.latest_reading is None or event["ts_ms"] >= self.latest_reading["ts_ms"]:
                self.latest_reading = event
            if event["status"] == "valid" and (
                self.reading is None or event["ts_ms"] >= self.reading["ts_ms"]
            ):
                self.reading = event
                self.co2.append((event["ts_ms"], event["co2_ppm"]))
        elif kind == SESSION:
            self.apply_session(event, at_ms)
        elif kind == PROBE:
            if event.get("energy") is not None and (
                self.energy_answered_ms is None or event["ts_ms"] >= self.energy_answered_ms
            ):
                self.recent_energy = event["energy"]
                self.energy_answered_ms = event["ts_ms"]
        elif self.session is not None and event["session_id"] == self.session.id:
            session = self.session
            if kind == SUGGESTION:
                if self.state == "pause":
                    session.pause_suggested = True
                if event["mode"] == "live":
                    session.emitted += 1
                    session.exploration_count += event.get("action") == EXPLORATION
                    session.last_live_ms = at_ms
                    session.live_selfcheck |= event.get("action") == "selfcheck"
                else:
                    session.shadow_suggestions += 1
                    session.last_shadow_ms = at_ms
                    session.shadow_selfcheck |= event.get("action") == "selfcheck"
            elif kind == FEEDBACK and event["response"] == "wait":
                session.rejected += 1
                session.last_rejected_ms = at_ms

    def apply_person(self, event: dict, at_ms: int) -> None:
        previous = self.person
        if previous is not None and event["ts_ms"] < previous["ts_ms"]:
            return
        if previous is not None and self.expiry() < at_ms:
            self.raw_state = "unknown"

        labels = self.config.labels
        self.bypass_stabilization = False
        if event["type"] == PERCEPTION:
            settings = self.config.perception_sources[event["source"]]
            labels = settings.labels
            self.bypass_stabilization = settings.bypass_stabilization
            event = self.perception_signal(event)
        if previous is not None and previous["type"] != event["type"]:
            self.raw_state = "unknown"

        self.person = event
        state = "unknown"
        valid_quality = event["quality"] >= self.config.state.min_quality
        if event["type"] == PERCEPTION:
            valid_quality = event["quality"] == 1
        if valid_quality and at_ms < self.expiry():
            label = event["label"]
            if self.calibrate is not None and event.get("probs"):
                label = self.calibrate(label, event["probs"])
            state = labels.get(label, "unknown")
            if self.bypass_stabilization and event["transition_pending"]:
                state = "unknown"
        if state != self.raw_state:
            self.raw_state = state
            self.raw_since = at_ms
            self.raw_signals = int(state != "unknown")
        elif state in CONFIRMED_AT_DESK and previous is not None and event["ts_ms"] > previous["ts_ms"]:
            if not self.raw_confirmed() and at_ms > self.stable_at():
                self.raw_since = at_ms
                self.raw_signals = 1
            else:
                self.raw_signals += 1

    @staticmethod
    def perception_signal(event: dict) -> dict:
        raw = event["snapshot"]
        ready = raw.get("online") is True and raw.get("decision_ready") is True
        duration = raw.get("state_duration_seconds")
        try:
            duration = number(duration, "state_duration_seconds", 0, MAX_TS_MS / 1000)
        except ValueError:
            duration = None
        return {
            "type": PERCEPTION, "event_id": event["event_id"], "ts_ms": event["ts_ms"],
            "data_origin": event["data_origin"],
            "snapshot": raw,
            "label": raw["activity"], "quality": float(ready), "probs": {},
            "transition_pending": raw.get("transition_pending") is not False,
            "state_duration_seconds": duration,
        }

    def apply_session(self, event: dict, at_ms: int) -> None:
        session = self.session
        action = event["action"]
        phase = session.phase if session else None
        upcoming = next_phase(phase, action)
        if phase == upcoming:
            return
        if upcoming is None:
            self.session = None
            self.transitions.clear()
        elif session is None:
            goal = event.get("goal_minutes")
            self.session = Session(event["event_id"], at_ms, round(goal * 60_000) if goal else None, active_since=at_ms)
            self.transitions.clear()
            self.transitions.append((at_ms, self.state))
        else:
            automatic = event.get("session_id") == session.id and event["source"] == AUTO_AWAY
            # A confirmed absence removes the time since the stable away transition.
            ended_active_ms = event["ts_ms"] if automatic and action == "break_start" else at_ms
            session.accrued_ms = session.duration(ended_active_ms)
            session.active_since = at_ms if upcoming == "active" else None
            session.phase = upcoming
            session.away_since_ms = None
            session.break_source = AUTO_AWAY if automatic and upcoming == "break" else None
            if action == "break_end":
                session.accrued_ms = 0
                session.last_rest_ms = at_ms
                session.goal_seen = False
                session.pending_suggestion = False

    def expiry(self) -> int:
        return self.person["ts_ms"] + milliseconds(self.config.state.signal_seconds)

    def stable_at(self) -> int:
        if self.bypass_stabilization:
            return self.raw_since
        seconds = getattr(self.config.state, f"{self.raw_state}_seconds")
        return self.raw_since + milliseconds(seconds)

    def raw_confirmed(self) -> bool:
        return (
            self.bypass_stabilization or self.raw_state not in CONFIRMED_AT_DESK
            or self.raw_signals >= self.config.state.min_confirming_signals
        )

    def reported_duration(self) -> float | None:
        if self.bypass_stabilization and self.state != "unknown":
            return self.person["state_duration_seconds"]
        return None

    def rest_deadline(self) -> int | None:
        session = self.session
        if session is None or session.away_since_ms is None:
            return None
        return session.away_since_ms + milliseconds(self.config.state.auto_away_rest_seconds)

    def next_deadline(self, after_ms: int) -> int | None:
        deadlines = []
        if self.person is not None and self.raw_state != "unknown":
            deadlines.append(self.expiry())
            if self.raw_state != self.state and self.raw_confirmed():
                deadlines.append(self.stable_at())
        session = self.session
        if session is not None and session.active_since is not None and session.goal_ms is not None and not session.goal_seen:
            deadlines.append(session.active_since + session.goal_ms - session.accrued_ms)
        rest_at = self.rest_deadline()
        if rest_at is not None:
            deadlines.append(rest_at)
        return min((at for at in deadlines if at > after_ms), default=None)

    def settle_state(self, at_ms: int) -> bool:
        upcoming = self.state
        if self.person is None or at_ms >= self.expiry():
            self.raw_state = "unknown"
        if self.raw_state == "unknown":
            upcoming = "unknown"
        elif self.raw_confirmed() and at_ms >= self.stable_at():
            upcoming = self.raw_state
        changed = upcoming != self.state
        self.prune(at_ms)
        session = self.session
        if changed:
            self.state = upcoming
            self.state_since = at_ms
            if session is not None:
                self.transitions.append((at_ms, upcoming))
                session.pause_seen = False
                session.pause_suggested = False
                session.last_pause_conclusion = None
                session.next_model_check_ms = None
        duration = self.reported_duration()
        if duration is not None:
            self.state_since = max(0, self.person["ts_ms"] - milliseconds(duration))
        return changed

    def automatic_break_events(self, at_ms: int) -> list[tuple[str, int]]:
        session = self.session
        if session is None:
            return []
        at_desk = self.state in CONFIRMED_AT_DESK
        if session.phase == "active":
            if self.state == "away":
                if self.reported_duration() is not None:
                    session.away_since_ms = max(session.active_since, self.state_since)
                elif session.away_since_ms is None:
                    session.away_since_ms = at_ms
            rest_at = self.rest_deadline()
            if rest_at is not None and at_ms >= rest_at:
                events = [("break_start", session.away_since_ms)]
                if at_desk:
                    events.append(("break_end", at_ms))
                return events
            if self.state != "away":
                session.away_since_ms = None
        elif session.phase == "break" and session.break_source == AUTO_AWAY and at_desk:
            return [("break_end", at_ms)]
        return []

    def candidate(self, at_ms: int, changed: bool) -> str | None:
        session = self.session
        if session is None or session.phase != "active":
            return None

        reached_goal = session.goal_ms is not None and not session.goal_seen and session.duration(at_ms) >= session.goal_ms
        if reached_goal:
            session.goal_seen = True
            if self.state != "pause":
                session.pending_suggestion = True
                return "goal_reached_without_pause"
        if self.state != "pause" or session.pause_seen:
            return None
        if not (changed or reached_goal):
            return None
        session.pause_seen = True
        if session.pending_suggestion:
            session.pending_suggestion = False
            return "pending_goal_at_pause"
        return "goal_reached_at_pause" if reached_goal else "entered_pause"

    def prune(self, at_ms: int) -> None:
        trend_start = at_ms - milliseconds(self.config.environment.trend_seconds)
        while self.co2 and self.co2[0][0] < trend_start:
            self.co2.popleft()
        if self.session is not None:
            history_start = at_ms - max(milliseconds(self.config.state.history_seconds), ENGAGEMENT_WINDOW_MS)
            while len(self.transitions) > 1 and self.transitions[1][0] <= history_start:
                self.transitions.popleft()

    def proportions(self, start_ms: int, at_ms: int, window_ms: int) -> dict[str, float]:
        start_ms = max(start_ms, at_ms - window_ms)
        totals = dict.fromkeys(STATES, 0)
        state = self.transitions[0][1]
        cursor = start_ms
        for transition_ms, upcoming in self.transitions:
            if transition_ms > cursor:
                totals[state] += transition_ms - cursor
                cursor = transition_ms
            state = upcoming
        totals[state] += at_ms - cursor
        span_ms = at_ms - start_ms
        return {key: value / span_ms if span_ms else 0.0 for key, value in totals.items()}

    def snapshot(self, at_ms: int, mode: str) -> dict:
        session = self.session
        assert session is not None
        duration_ms = session.duration(at_ms)
        habitual_ms = session.goal_ms
        return {
            **self.current_state(at_ms),
            "state_proportions": self.proportions(
                session.started_ms, at_ms, milliseconds(self.config.state.history_seconds),
            ),
            "engaged_ratio_10m": self.proportions(session.started_ms, at_ms, ENGAGEMENT_WINDOW_MS)["engaged"],
            "goal_ms": session.goal_ms,
            "habitual_ms": habitual_ms,
            "continuous_ms": duration_ms,
            "since_rest_ms": at_ms - (session.last_rest_ms or session.started_ms),
            "last_rest_ms": session.last_rest_ms,
            "load": "high" if habitual_ms is not None and duration_ms > habitual_ms else "normal",
            "suggestions_emitted": session.emitted,
            "shadow_suggestions": session.shadow_suggestions,
            "suggestions_for_mode": session.emitted if mode == "live" else session.shadow_suggestions,
            "last_suggestion_ms": session.last_live_ms if mode == "live" else session.last_shadow_ms,
            "rejections": session.rejected,
            "last_rejected_ms": session.last_rejected_ms,
        }

    def current_state(self, at_ms: int) -> dict:
        environment = self.config.environment
        reading = self.reading
        available = (
            reading is not None
            and at_ms - reading["ts_ms"] <= milliseconds(environment.valid_seconds)
        )
        latest = self.latest_reading
        co2_ppm = reading["co2_ppm"] if available else None
        trend = self.co2[-1][1] - self.co2[0][1] if available and len(self.co2) >= 2 else None
        return {
            "state": self.state,
            "state_since_ms": self.state_since,
            **({"person_state_duration_seconds": self.reported_duration()}
               if self.person is not None and self.person["type"] == PERCEPTION else {}),
            "person_event_id": self.person["event_id"] if self.person is not None else None,
            "person_ts_ms": self.person["ts_ms"] if self.person is not None else None,
            "person_quality": self.person["quality"] if self.person is not None else None,
            "environment_available": available,
            "environment_event_id": reading["event_id"] if reading is not None else None,
            "environment_status": reading["status"] if reading is not None else None,
            "environment_ts_ms": reading["ts_ms"] if reading is not None else None,
            "environment_latest_status": latest["status"] if latest is not None else None,
            "environment_latest_ts_ms": latest["ts_ms"] if latest is not None else None,
            "co2_ppm": co2_ppm,
            "temperature_c": reading["temperature_c"] if available else None,
            "humidity_pct": reading["humidity_pct"] if available else None,
            "co2_change_ppm": trend,
            "co2_readings": len(self.co2),
            "co2_high": available and co2_ppm >= environment.high_ppm,
            "co2_rising": (
                trend is not None and len(self.co2) >= environment.trend_min_readings
                and trend >= environment.trend_rise_ppm
            ),
        }
