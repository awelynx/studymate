import asyncio
from collections import defaultdict
from datetime import date, datetime, tzinfo
import json
import logging
import os
from pathlib import Path
from statistics import median
import tomllib
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import SecretStr, ValidationError

from .actions import Actions
from .chat import Chat
from .clock import unix_ms
from .config import load_config, milliseconds
from .decision_model import card_encoding, load_decision_model
from .device_find import local_config, local_urls
from .devices import Devices
from .events import ENV, PERCEPTION, PERCEPTION_SOURCE, PERSON, SESSION, is_replay_signal, validate_event
from .fast_decisions import DecisionEngine, FAST_TICK_MS, MIN_PAUSE_MS
from .model import Model, ModelError
from .perception_process import PerceptionSupervisor
from .policy import Decision, defer_at_goal
from .probe_options import probe_answers
from .profile import Profile
from .runtime import Agent
from .service_store import ServiceStore
from .service_types import (
    ConsolidationOutput, ConsolidationRecord, ConsolidationStatistics, DecisionRecord, Health, IngestResult, ServiceSettings,
    SessionRecord, SessionResult, SlotHealth, Snapshot, SourceHealth, StartInput,
)
from .session_records import DECISION_QUERY, PROMPT, decision_row, persist, phase_intervals, recompute, template
from .sources import Simulator
from .storage import encode
from .voice_input import Voice
from .voice_dialogue import VoiceDialogue
from .voice_wake import VoiceWake

LOG = logging.getLogger(__name__)
INPUT_SLOTS = {PERSON: "personal", PERCEPTION: "personal", ENV: "environment"}


def load_service_settings(path=None, **overrides) -> ServiceSettings:
    raw = tomllib.loads(Path(path).read_text(encoding="utf-8")) if path is not None else {}
    if "main_action_token" in raw:
        raise ValueError("configure the main-board action token with sm devices find")
    if raw.get("environment_source") == "device" or raw.get("voice_input") == "board":
        raw = local_urls() | raw
    settings = ServiceSettings.model_validate({**raw, **{key: value for key, value in overrides.items() if value is not None}})
    if settings.environment_source == "device" or settings.voice_input == "board":
        token = local_config().get("main_action_token")
        if isinstance(token, str):
            settings = settings.model_copy(update={"main_action_token": SecretStr(token)})
    return settings


def local_zone(configured: str | None) -> tuple[str, tzinfo]:
    if configured:
        try:
            return configured, ZoneInfo(configured)
        except ZoneInfoNotFoundError:
            raise ValueError("timezone must be an IANA timezone name") from None
    candidate = os.environ.get("TZ") or str(Path("/etc/localtime").resolve()).partition("/zoneinfo/")[2]
    if candidate:
        try:
            return candidate, ZoneInfo(candidate)
        except ZoneInfoNotFoundError:
            pass
    current = datetime.now().astimezone().tzinfo
    return str(current), current


def context_key(snapshot: dict, fields: list[str]) -> str | None:
    goal = snapshot.get("goal_ms")
    values = {**snapshot, "at_goal": bool(goal and snapshot["continuous_ms"] >= goal)}
    if all(field in values for field in fields):
        return encode([values[field] for field in fields])
    return None


class ServiceAgent(Agent):
    def __init__(self, service, config, mode):
        super().__init__(service.store, config, mode=mode, clock=service.store.clock, output_channel="sse")
        self.service = service

    def apply(self, event, at_ms):
        prior = self.memory.session
        super().apply(event, at_ms)
        current = self.memory.session
        if prior is None and current is not None:
            self.service.register_session(current.id, at_ms)

    def evaluate(self, at_ms, result, stored_breaks=()):
        if result is not None and not self.service.person_available(self.memory.person):
            self.memory.person = None
            self.memory.bypass_stabilization = False
            if self.memory.session is not None:
                self.memory.session.away_since_ms = None
        if result is not None and not self.service.devices.environment_available(self.memory.reading):
            self.memory.reading = None
            self.memory.co2.clear()
        super().evaluate(at_ms, result, stored_breaks)

    def next_deadline(self):
        legacy = super().next_deadline()
        session = self.memory.session
        if session is None or session.phase != "active" or self.memory.state != "pause":
            return legacy
        check = session.next_model_check_ms
        if check is None or check <= self.at_ms:
            return legacy
        return check if legacy is None else min(legacy, check)

    def candidate(self, at_ms, changed):
        session = self.memory.session
        had_goal = session.goal_seen if session else False
        candidate = super().candidate(at_ms, changed)
        if session is None or session.phase != "active":
            return candidate
        if self.memory.state != "pause":
            if candidate == "goal_reached_without_pause":
                session.deferred_states.clear()
            if session.pending_suggestion and self.memory.state not in session.deferred_states:
                session.deferred_states.add(self.memory.state)
                return "goal_reached_without_pause"
            return None
        if session.pending_suggestion:
            session.pending_suggestion = False
            candidate = "pending_goal_at_pause"
        check = session.next_model_check_ms
        if not candidate and not had_goal and session.goal_seen:
            candidate = "goal_reached_at_pause"
        if candidate or check is None or at_ms >= check:
            ready_at = self.memory.state_since + MIN_PAUSE_MS
            next_tick = at_ms + FAST_TICK_MS
            session.next_model_check_ms = min(ready_at, next_tick) if at_ms < ready_at else next_tick
            return candidate or "pause_check"
        return None

    def choose_decision(self, snapshot, at_ms, candidate):
        decision, metadata = self.service.decision_engine.evaluate(snapshot, at_ms, candidate)
        if candidate == "goal_reached_without_pause":
            decision = defer_at_goal(snapshot)
        if (
            self.service.settings.environment_source == "device" and not snapshot["environment_available"]
            and decision.variant == "ventilate"
        ):
            decision = Decision("silent", None, None, "环境读数缺失，暂停通风建议", "environment_missing")
        return decision, metadata

    def should_record_decision(self, at_ms, snapshot, decision, metadata):
        if snapshot["state"] != "pause":
            return True
        session = self.memory.session
        previous = session.last_pause_conclusion
        if previous is None:
            # After rebuilding memory, recover the conclusion written in this stable pause.
            # The transition's effective timestamp stays fixed as upstream duration estimates change.
            since_ms, _ = self.memory.transitions[-1]
            row = self.db.execute(
                "SELECT action,variant,snapshot FROM decisions WHERE session_id=? AND ts_ms>=? AND ts_ms<? "
                "ORDER BY ts_ms DESC LIMIT 1", (session.id, since_ms, at_ms),
            ).fetchone()
            if row:
                audit = json.loads(row["snapshot"]).get("decision_diagnostics", {})
                previous = (row["action"], row["variant"], audit.get("hard_rule"), audit.get("backend", "rules"))
        current = (decision.action, decision.variant, metadata.get("hard_rule"), metadata["backend"])
        session.last_pause_conclusion = current
        return current != previous

    def link_event(self, seq, session_id):
        self.store.link_event(seq, session_id)

    def link_internal_event(self, event_id, session_id):
        seq = self.db.execute("SELECT seq FROM events WHERE internal=1 AND event_id=?", (event_id,)).fetchone()[0]
        self.link_event(seq, session_id)

    def decision_snapshot(self, at_ms):
        snapshot = super().decision_snapshot(at_ms)
        session_id = self.memory.session.id
        profile = self.service.profile.version(session_id=session_id)
        counts = (
            profile.acceptance_counts.get(context_key(snapshot, profile.history_context_fields), [0, 0])
            if profile and profile.history_context_fields else [0, 0]
        )
        session = self.memory.session
        note = self.db.execute("SELECT note FROM sessions WHERE session_id=?", (session_id,)).fetchone()[0]
        person = self.memory.person
        calibration = (
            person["snapshot"].get("calibration")
            if person is not None and person["type"] == PERCEPTION and at_ms < self.memory.expiry() else None
        )
        return {
            **snapshot,
            "calibration": calibration,
            "profile_version": profile.version if profile else None,
            "profile_entry_ids": [entry.entry_id for entry in profile.entries if entry.status == "active"] if profile else [],
            "profile_habitual_ms": profile.habitual_ms if profile else None,
            "historical_acceptance": counts,
            "recent_energy": self.memory.recent_energy,
            "energy_answered_ms": self.memory.energy_answered_ms,
            "nudged": session.live_selfcheck if self.mode == "live" else session.shadow_selfcheck,
            "pause_suggested": session.pause_suggested,
            "session_note": note,
            "contains_simulated_data": self.service.decision_is_simulated(session_id, at_ms, snapshot),
            "contains_replay_data": (
                (is_replay_signal(self.memory.person) and at_ms < self.memory.expiry())
                or self.service.store.replay_session(session_id)
            ),
        }

    def record_decision(self, session_id, at_ms, candidate, result):
        decision_id = super().record_decision(session_id, at_ms, candidate, result)
        if decision_id is not None:
            row = self.db.execute(DECISION_QUERY + " WHERE d.decision_id=?", (decision_id,)).fetchone()
            self.service.publish_decision(row)
        return decision_id

    def record_output(self, decision_id, at_ms, decision, result):
        # Mark the output only after a board receipt confirms execution.
        result.outputs.append((decision_id, decision.action, decision.variant, decision.reason))


class StudyService:
    def __init__(
        self, store: ServiceStore, settings: ServiceSettings, model: Model, *,
        config=None, mode="baseline", simulator=None, perception_command=None,
    ):
        self.store = store
        self.db = store.db
        self.settings = settings
        self.model = model
        self.devices = Devices(self)
        self.actions = Actions(self)
        self.voice = Voice(self)
        self.voice_dialogue = VoiceDialogue(self)
        self.perception = PerceptionSupervisor(
            settings, store.clock, lambda status: store.add_stream("perception_status", status.model_dump()),
            command=perception_command, camera_stream=self.devices.camera_stream,
        )
        self.config = config or load_config()
        decision_model, self.decision_fallback_reason = load_decision_model(settings.decision_model_dir)
        fallback_encoding = fallback_defaults = None
        if decision_model is None:
            try:
                fallback_encoding, fallback_defaults, _ = card_encoding(Path(settings.decision_model_dir))
            except (OSError, ValueError, KeyError, TypeError):
                pass
        self.decision_engine = DecisionEngine(
            self.config, decision_model, fallback_encoding=fallback_encoding, fallback_defaults=fallback_defaults,
        )
        self.zone_name, self.zone = local_zone(settings.timezone)
        if settings.personal_source == "file" and not settings.perception_file:
            raise ValueError("perception_file is required for the file source")
        self.simulator = simulator if simulator is not None else Simulator(
            store.clock(), settings=settings, high_co2=self.config.environment.high_ppm,
        )
        self.last_file_id = None
        self.profile = Profile(store, settings.max_profile_entries, settings.max_profile_context_chars)
        self.agent = ServiceAgent(self, self.config, mode)
        self.db.execute(
            "INSERT OR IGNORE INTO profiles(version,configuration) VALUES(?,?)",
            (self.config.version, self.config.payload),
        )
        current = self.db.execute("SELECT session_id FROM sessions WHERE ended_ms IS NULL").fetchone()
        if current:
            with self.store.transaction():
                self.register_session(current[0], self.store.clock())
            self.agent.rebuild(self.agent.stored_cursor())
        self.chat = Chat(self)
        self.wake = VoiceWake(self)
        self.last_snapshot = None
        self.tick_error = None
        self.pending_consolidation = asyncio.Event()
        self.tasks = []

    @property
    def session_id(self) -> str | None:
        session = self.agent.memory.session
        return session.id if session else None

    def register_session(self, session_id: str, cutoff_ms: int) -> None:
        if self.profile.version(session_id=session_id) is None:
            self.profile.freeze(session_id, cutoff_ms, self.decision_history(cutoff_ms))
        self.db.execute(
            "INSERT OR IGNORE INTO session_metadata VALUES(?,?,?,?)",
            (session_id, self.agent.mode, self.zone_name, self.config.version),
        )

    def decision_history(self, cutoff: int) -> dict:
        fields = self.settings.history_context_fields
        real_sessions = {
            row["session_id"]: row for row in self.db.execute(
                "SELECT session_id,started_ms,ended_ms FROM sessions WHERE ended_ms<=? AND data_origin='real'",
                (cutoff,),
            )
            if not self.store.simulated_session(row["session_id"]) and not self.store.replay_session(row["session_id"])
        }
        durations = [
            sum(end - start for start, end in phase_intervals(
                self.store.session_events(row["session_id"]), row["started_ms"], row["ended_ms"],
            )[0])
            for row in real_sessions.values()
        ]
        durations = [duration for duration in durations if duration > 0]
        counts = defaultdict(lambda: [0, 0])
        if fields:
            for row in self.db.execute(
                "SELECT f.session_id,f.response,d.snapshot FROM feedback f JOIN decisions d USING(decision_id) "
                "WHERE f.ts_ms<=? AND f.response IN ('accept','wait')", (cutoff,),
            ):
                if row["session_id"] not in real_sessions:
                    continue
                key = context_key(json.loads(row["snapshot"]), fields)
                if key is not None:
                    counts[key][0] += row["response"] == "accept"
                    counts[key][1] += 1
        return {
            "habitual_ms": float(median(durations)) if len(durations) >= 3 else None,
            "acceptance_counts": dict(counts), "history_context_fields": fields,
        }

    def decision_is_simulated(self, session_id: str, at_ms: int, snapshot: dict) -> bool:
        if self.store.simulated_session(session_id):
            return True
        memory = self.agent.memory
        if any(record and record["data_origin"] == "simulated" for record in (memory.person, memory.latest_reading)):
            return True
        if not snapshot["environment_available"]:
            return False
        return self.db.execute(
            "SELECT 1 FROM events WHERE data_origin='simulated' AND type=? AND applied_ms<=? AND "
            "(event_id=? OR (ts_ms>=? AND json_extract(payload,'$.status')='valid')) LIMIT 1",
            (ENV, at_ms, snapshot["environment_event_id"],
             at_ms - milliseconds(self.config.environment.trend_seconds)),
        ).fetchone() is not None

    def ingest(self, items, *, transport="http") -> list[IngestResult]:
        results = []
        with self.store.transaction():
            for index, raw in enumerate(items):
                source = raw.get("source") if isinstance(raw, dict) else None
                if not isinstance(source, str) or not source.strip():
                    source = "unknown"
                kind = raw.get("type") if isinstance(raw, dict) else None
                slot = INPUT_SLOTS.get(kind) if isinstance(kind, str) else None
                if source == PERCEPTION_SOURCE:
                    slot = "personal"
                origin = None
                now = self.store.clock()
                why = None
                try:
                    if isinstance(raw, dict) and raw.get("type") == SESSION and raw.get("action") == "start":
                        if raw.get("goal_minutes") is None:
                            raw = {**raw, "goal_minutes": self.settings.default_goal_minutes, "goal_source": "default"}
                    event = validate_event(raw, allow_goalless=True)
                    source = event["source"]
                    slot = INPUT_SLOTS.get(event["type"])
                    if slot is not None:
                        selected = getattr(self.settings, f"{slot}_source")
                        if selected != transport:
                            raise ValueError(f"this slot uses {selected} input")
                    if self.store.ingest(event, received_ms=now, warn=LOG.warning, allow_goalless=True):
                        status = "accepted"
                    else:
                        status = "duplicate"
                    origin = event["data_origin"]
                    if slot is not None:
                        self.db.execute(
                            "INSERT INTO input_transports SELECT seq,?,? FROM events WHERE internal=0 AND event_id=? "
                            "ON CONFLICT(seq,transport) DO UPDATE SET received_ms=MAX(received_ms,excluded.received_ms)",
                            (transport, now, event["event_id"]),
                        )
                except ValueError as error:
                    status, why = "invalid", str(error)
                    self.db.execute("INSERT INTO invalid_inputs(session_id,source,ts_ms) VALUES(?,?,?)",
                                    (self.session_id, source, now))
                self.db.execute(
                    "INSERT INTO source_health VALUES(?,?,?) ON CONFLICT(source) DO UPDATE SET "
                    "last_received_ms=MAX(last_received_ms,excluded.last_received_ms), "
                    "invalid_count=invalid_count+excluded.invalid_count", (source, now, status == "invalid"),
                )
                self.db.execute(
                    "INSERT INTO source_details VALUES(?,?,?,?) ON CONFLICT(source) DO UPDATE SET "
                    "slot=excluded.slot,source_type=excluded.source_type,data_origin=excluded.data_origin "
                    "WHERE excluded.data_origin IS NOT NULL OR source_details.data_origin IS NULL",
                    (source, slot, transport, origin),
                )
                results.append(IngestResult(index=index, status=status, reason=why))
        return results

    def poll_sources(self, now: int) -> None:
        events = list(self.simulator.due(
            now, personal=self.settings.personal_source == "simulated",
            environment=self.settings.environment_source == "simulated",
        ))
        if events:
            self.ingest(events, transport="simulated")
        if self.settings.perception_managed:
            event = self.perception.refresh(now)
            if event is not None and event["event_id"] != self.last_file_id:
                self.ingest([event], transport="file")
                self.last_file_id = event["event_id"]
        elif self.settings.personal_source == "file":
            try:
                raw = json.loads(Path(self.settings.perception_file).read_bytes())
                event = validate_event(raw)
                if event["type"] != PERCEPTION:
                    raise ValueError("expected perception snapshot")
            except FileNotFoundError:
                return
            except (OSError, ValueError, RecursionError):
                self.ingest([{"source": PERCEPTION_SOURCE}], transport="file")
                return
            if event["event_id"] != self.last_file_id:
                self.ingest([event], transport="file")
                self.last_file_id = event["event_id"]

    def person_available(self, person) -> bool:
        if not self.settings.perception_managed:
            return self.settings.personal_source != "disabled"
        status = self.perception.status
        child = self.perception.process
        return bool(
            status.status == "running" and child is not None and child.returncode is None
            and not self.perception.stop_requested.is_set()
            and self.perception.fresh(self.store.clock())
            and person is not None and person["type"] == PERCEPTION and person["ts_ms"] >= status.started_ms
        )

    def perception_status(self):
        self.perception.refresh(self.store.clock())
        return self.perception.status

    def slots(self) -> dict[str, SlotHealth]:
        values = {}
        for key, configured, kinds in (
            ("personal", self.settings.personal_source, (PERSON, PERCEPTION)),
            ("environment", self.settings.environment_source, (ENV, ENV)),
        ):
            if configured == "simulated":
                origin = "simulated"
            elif configured == "disabled":
                origin = None
            else:
                last = self.db.execute(
                    "SELECT data_origin FROM input_transports t JOIN events e USING(seq) "
                    "WHERE t.transport=? AND e.type IN (?,?) ORDER BY t.received_ms DESC,seq DESC LIMIT 1",
                    (configured, *kinds),
                ).fetchone()
                origin = last[0] if last else None
            values[key] = SlotHealth(source=configured, data_origin=origin)
        return values

    def snapshot(self, *, include_perception: bool = True) -> Snapshot:
        memory = self.agent.memory
        session = memory.session
        at_ms = self.agent.at_ms
        state = memory.snapshot(at_ms, self.agent.mode) if session else memory.current_state(at_ms)
        use_person = self.person_available(memory.person)
        if not use_person:
            state.update(state="unknown", person_event_id=None, person_ts_ms=None, person_quality=None)
            state.pop("person_state_duration_seconds", None)
        if not self.devices.environment_available(memory.reading):
            state.update(
                environment_available=False, environment_event_id=None, environment_status=None, environment_ts_ms=None,
                co2_ppm=None, temperature_c=None, humidity_pct=None, co2_change_ppm=None,
                co2_readings=0, co2_high=False, co2_rising=False,
            )
        if include_perception:
            state["perception"] = memory.person.get("snapshot") if use_person and memory.person else None
        row = self.db.execute("SELECT note FROM sessions WHERE session_id=?", (self.session_id,)).fetchone()
        version, _ = self.profile.current(self.session_id)
        return Snapshot(
            session_id=self.session_id, started_ms=session.started_ms if session else None,
            phase=session.phase if session else None, note=row[0] if row else None,
            mode=self.agent.mode, profile_version=version, state=state, slots=self.slots(),
            pending_probes=[probe[0] for probe in self.db.execute(
                "SELECT probe_id FROM probes WHERE session_id=? AND status='prompted' ORDER BY ordinal", (self.session_id,),
            )],
        )

    def health(self) -> Health:
        perception = self.perception_status()
        device_states = {device.device_id: device.status for device in self.devices.view().devices}
        sources = {}
        for row in self.db.execute(
            "SELECT counts.source,last_received_ms,invalid_count,slot,source_type,data_origin FROM ("
            "SELECT source,MAX(received_ms) AS last_received_ms,SUM(invalid_count) AS invalid_count FROM ("
            "SELECT source,MAX(COALESCE(received_ms,ts_ms)) AS received_ms,0 AS invalid_count "
            "FROM events WHERE internal=0 GROUP BY source UNION ALL "
            "SELECT source,last_received_ms,invalid_count FROM source_health) GROUP BY source"
            ") counts LEFT JOIN source_details USING(source)",
        ):
            item = dict(row)
            source = item.pop("source")
            # Databases written before source details were tracked still retain the accepted event.
            if item["data_origin"] is None:
                previous = self.db.execute(
                    "SELECT e.type,e.data_origin,t.transport FROM events e LEFT JOIN input_transports t ON t.seq=e.seq "
                    "WHERE e.source=? AND e.internal=0 ORDER BY e.seq DESC,t.received_ms DESC LIMIT 1", (source,),
                ).fetchone()
                if previous:
                    item.update(slot=INPUT_SLOTS.get(previous["type"]), data_origin=previous["data_origin"],
                                source_type=previous["transport"])
            sources[source] = SourceHealth(**item)
        return Health(
            mode=self.agent.mode, model_backend=self.model.backend, model=self.model.name,
            model_fallback_reason=self.model.fallback_reason, config_version=self.config.version,
            profile_version=self.profile.current_version().version, sources=sources, slots=self.slots(),
            tick_error=self.tick_error,
            decision_backend=self.decision_engine.backend, decision_model_version=self.decision_engine.version,
            decision_fallback_reason=self.decision_fallback_reason,
            signal_seconds=self.config.state.signal_seconds, valid_seconds=self.config.environment.valid_seconds,
            latest_event_seq=self.store.latest_event_seq(),
            perception_status=perception.status, perception_reason=perception.reason,
            devices=device_states, voice=self.voice.health(),
        )

    def step(self, now: int, *, poll_sources=True) -> None:
        if poll_sources:
            self.poll_sources(now)
        result = self.agent.tick(now)
        for decision_id, action, variant, _ in result.outputs:
            self.actions.dispatch(decision_id, action, variant)
        self.devices.flush_updates(now, self.devices.sync_local(now))
        snapshot = self.snapshot()
        if snapshot != self.last_snapshot:
            self.store.add_stream("state", snapshot.model_dump(), session_id=self.session_id)
            self.last_snapshot = snapshot
        self.pending_consolidation.set()

    def session(self, action: str, payload: StartInput | None = None) -> SessionResult:
        now = max(self.store.clock(), self.agent.stored_cursor() + 1)
        origin = "real"
        fields = {}
        if action == "start":
            payload = payload or StartInput()
            origin = payload.data_origin
            fields = payload.model_dump(exclude_none=True, exclude={"data_origin"})
            if payload.goal_minutes is None:
                fields["goal_minutes"] = self.settings.default_goal_minutes
                fields["goal_source"] = "default"
        before = self.session_id
        record_id = self.store.session_command(action, now, fields, origin, allow_goalless=True)
        self.step(now, poll_sources=False)
        return SessionResult(record_id=record_id, session_id=self.session_id or before)

    def decisions(self, session_id: str | None) -> list[DecisionRecord]:
        where = " WHERE d.session_id=?" if session_id else ""
        return [DecisionRecord.model_validate(decision_row(row)) for row in self.db.execute(
            DECISION_QUERY + where + " ORDER BY d.ts_ms,d.rowid", (session_id,) if session_id else (),
        )]

    def decision(self, decision_id: str) -> DecisionRecord | None:
        row = self.db.execute(DECISION_QUERY + " WHERE d.decision_id=?", (decision_id,)).fetchone()
        return DecisionRecord.model_validate(decision_row(row)) if row else None

    def publish_decision(self, row) -> None:
        decision = DecisionRecord.model_validate(decision_row(row))
        self.store.add_stream("decision", decision.model_dump(), session_id=decision.session_id)

    def feedback(
        self, response: str, *, decision_id: str | None, correct_state: str | None, source="panel",
        word_count=None, speech_ms=None,
    ) -> str:
        record_id = self.store.add_feedback(
            response, self.store.clock(), decision_id=decision_id, correct_state=correct_state, source=source,
            word_count=word_count, speech_ms=speech_ms,
        )
        if response in ("accept", "wait") and decision_id:
            if source == "panel":
                self.voice.cancel(decision_id)
            row = self.db.execute(DECISION_QUERY + " WHERE d.decision_id=?", (decision_id,)).fetchone()
            self.publish_decision(row)
            if self.db.execute("SELECT 1 FROM session_records WHERE session_id=?", (row["session_id"],)).fetchone():
                self.recalculate(row["session_id"])
        return record_id

    def records(self, day: date) -> list[SessionRecord]:
        result = []
        for row in self.db.execute(
            "SELECT r.document FROM session_records r JOIN sessions s USING(session_id) ORDER BY s.started_ms,s.rowid",
        ):
            record = SessionRecord.model_validate_json(row[0])
            if self.date_of(record.started_ms, record.timezone) == day:
                result.append(self.current_record(record))
        return result

    def date_of(self, ms: int, zone: str) -> date:
        try:
            offset = ZoneInfo(zone)
        except ZoneInfoNotFoundError:
            offset = self.zone
        return datetime.fromtimestamp(ms / 1000, offset).date()

    def today(self) -> list[dict]:
        summaries = []
        today = self.date_of(self.store.clock(), self.zone_name)
        for row in self.db.execute(
            "SELECT s.session_id,s.started_ms,s.ended_ms,s.goal_minutes,s.note,s.phase,ss.document "
            "FROM sessions s LEFT JOIN session_summaries ss USING(session_id) ORDER BY s.started_ms,s.rowid",
        ):
            if self.date_of(row["started_ms"], self.zone_name) != today:
                continue
            values = dict(row)
            document = values.pop("document")
            values["goal_minutes"] = values["goal_minutes"] or None
            values["summary"] = json.loads(document)["summary"] if document else None
            values["contains_simulated_data"] = self.store.simulated_session(row["session_id"])
            values["contains_replay_data"] = self.store.replay_session(row["session_id"])
            summaries.append(values)
        return summaries

    def record(self, session_id: str) -> SessionRecord | None:
        row = self.db.execute("SELECT document FROM session_records WHERE session_id=?", (session_id,)).fetchone()
        if row:
            return self.current_record(SessionRecord.model_validate_json(row[0]))
        return None

    def current_record(self, record: SessionRecord) -> SessionRecord:
        if (
            record.time.state_denominator_ms is None or record.quality.online_denominator_ms is None
            or any(item.feedback and item.feedback_ts_ms is None for item in record.decisions)
        ):
            return self.recalculate(record.session_id)
        return record

    def recalculate(self, session_id: str) -> SessionRecord:
        with self.store.transaction():
            record = recompute(self.store, session_id)
            persist(self.store, record)
        return record

    def remove_session(self, session_id: str) -> None:
        session = self.db.execute("SELECT ended_ms FROM sessions WHERE session_id=?", (session_id,)).fetchone()
        if session is None:
            raise ValueError("session does not exist")
        if session[0] is None:
            raise ValueError("end the session before deleting it")
        if self.voice.decision_id and self.db.execute(
            "SELECT 1 FROM decisions WHERE decision_id=? AND session_id=?", (self.voice.decision_id, session_id),
        ).fetchone():
            self.voice.cancel(self.voice.decision_id)
        turn = self.chat.active
        if turn is not None and self.db.execute(
            "SELECT 1 FROM chat_turn_sessions WHERE turn_id=? AND session_id=?", (turn, session_id),
        ).fetchone():
            self.chat.cancel(turn)
        with self.store.transaction():
            self.store.remove_session(session_id)
            self.profile.invalidate_missing()
        self.agent.cursor = None
        self.step(max(self.store.clock(), self.agent.stored_cursor() + 1), poll_sources=False)

    async def consolidate(self, session_id: str) -> ConsolidationRecord | None:
        if self.db.execute("SELECT 1 FROM session_summaries WHERE session_id=?", (session_id,)).fetchone():
            return None
        record = self.recalculate(session_id)
        mode = "skipped"
        summary = ""
        error_code = None
        elapsed = None
        proposals = []
        if record.time.effective_ms >= round(self.settings.consolidation_min_minutes * 60_000):
            summary = template(record)
            mode = "template"
            _, profile = self.profile.context(None)
            allowed = {session_id, *(item["event_id"] for item in self.store.session_events(session_id))}
            source = record.model_dump(
                mode="json", exclude={"summary", "profile_proposals", "probes", "decisions"},
            )
            source["decisions"] = [
                item.model_dump(
                    mode="json", include={"decision_id", "ts_ms", "action", "variant", "emitted", "feedback", "feedback_ts_ms"},
                )
                for item in record.decisions if item.emitted
            ]
            source["probes"] = [
                {"probe_id": probe.probe_id, "answered_ms": probe.answered_ms, "answers": probe_answers(probe)}
                for probe in record.probes if probe.status == "answered"
            ]
            try:
                result = await self.model.structured(
                    f"{PROMPT}\n会话记录：{encode(source)}\n可用记录编号：{encode(sorted(allowed))}\n个人画像：{profile}",
                    ConsolidationOutput,
                )
                elapsed = result.elapsed_ms
                output = result.value
                if not output.summary.strip() or len(output.summary) > 120:
                    raise ModelError("invalid_summary")
                summary, proposals, mode = output.summary, output.proposals, "model"
            except (ModelError, ValidationError) as error:
                error_code = error.code if isinstance(error, ModelError) else "invalid_output"
                if isinstance(error, ModelError) and error.elapsed_ms is not None:
                    elapsed = error.elapsed_ms
        else:
            allowed = set()
        if not self.db.execute("SELECT 1 FROM sessions WHERE session_id=?", (session_id,)).fetchone():
            return None
        final = ConsolidationRecord(
            session_id=session_id, created_ms=self.store.clock(), effective_ms=record.time.effective_ms,
            statistics=ConsolidationStatistics(time=record.time, environment=record.environment),
            summary=summary, method=mode, error=error_code, model_elapsed_ms=elapsed,
            contains_simulated_data=record.contains_simulated_data,
            contains_replay_data=record.contains_replay_data,
        )
        with self.store.transaction():
            if self.db.execute("SELECT 1 FROM session_summaries WHERE session_id=?", (session_id,)).fetchone():
                return None
            self.db.execute("INSERT INTO session_summaries VALUES(?,?)", (session_id, final.model_dump_json()))
            for proposal in proposals:
                self.profile.propose_in_transaction(
                    proposal.model_dump(), "consolidation", allowed_evidence=allowed, session_id=session_id,
                )
            persist(self.store, recompute(self.store, session_id))
            self.store.add_stream("session_record", {"session_id": session_id, "summary": final.model_dump(mode="json")},
                                  session_id=session_id)
        return final

    async def fast_loop(self):
        while True:
            await asyncio.sleep(FAST_TICK_MS / 1000)
            try:
                self.step(self.store.clock())
            except Exception as error:
                LOG.exception("StudyMate runtime tick failed")
                self.tick_error = type(error).__name__
            else:
                self.tick_error = None

    async def consolidation_loop(self):
        while True:
            await self.pending_consolidation.wait()
            self.pending_consolidation.clear()
            pending = self.db.execute(
                "SELECT s.session_id FROM sessions s JOIN session_metadata m USING(session_id) "
                "LEFT JOIN session_summaries ss USING(session_id) WHERE s.ended_ms IS NOT NULL "
                "AND ss.session_id IS NULL ORDER BY s.ended_ms,s.rowid",
            ).fetchall()
            for row in pending:
                if self.db.execute("SELECT 1 FROM sessions WHERE session_id=?", (row[0],)).fetchone():
                    try:
                        await self.consolidate(row[0])
                    except Exception:
                        LOG.exception("StudyMate session consolidation failed")

    def start(self) -> None:
        self.actions.recover_pending()
        self.voice.start()
        self.voice_dialogue.start_service()
        self.wake.start()
        self.step(self.store.clock())
        self.tasks = [asyncio.create_task(loop()) for loop in (self.fast_loop, self.consolidation_loop)]
        self.devices.begin()

    async def close_streams(self):
        # Settle an active voice window before Uvicorn drains its HTTP connections.
        await self.wake.close()
        await self.voice_dialogue.close()
        await self.voice.close()
        if self.chat.active is not None:
            self.chat.cancel(self.chat.active)
        self.store.close_streams()

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.close_streams()
        await self.actions.close()
        await self.devices.close()
        await self.perception.stop()
        await self.chat.close()
