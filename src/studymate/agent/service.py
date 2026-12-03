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

from .action_types import InteractionMode, InteractionModeSource
from .actions import Actions
from .camera_relay import CameraRelay, local_camera_url
from .chat import Chat, DialogueUnavailable
from .clock import unix_ms
from .config import Config, load_config, milliseconds, override_config
from .adapter_store import AdapterStore, local_hour
from .decision_model import card_encoding, load_decision_model
from .device_find import local_config, local_urls
from .devices import Devices
from .events import ENV, PERCEPTION, PERCEPTION_SOURCE, PERSON, SESSION, is_replay_signal, validate_event
from .exploration import EXPLORATION, QUESTION, eligible
from .fast_decisions import DecisionEngine, FAST_TICK_MS, MIN_PAUSE_MS, SUGGESTION_ACTIONS
from .model import Model, ModelError
from .perception_process import PerceptionSupervisor
from .policy import Decision, defer_at_goal
from .probe_options import probe_answers
from .profile import Profile
from .runtime import Agent
from .service_store import ServiceStore
from .service_types import (
    ConfigDifference, ConsolidationOutput, ConsolidationRecord, ConsolidationStatistics, DecisionRecord, Health, IngestResult,
    InteractionModeChange, InteractionModeResult, ServiceSettings, TapEvent,
    SessionRecord, SessionResult, SlotHealth, Snapshot, SourceHealth, StartInput, VoiceEffectStatus,
)
from .session_records import (
    DECISION_QUERY, PROFILE_EN_MAX_CHARS, PROMPT, SUMMARY_EN_MAX_WORDS,
    decision_row, limit_english, persist, phase_intervals, recompute, template, word_count,
)
from .sources import Simulator
from .storage import encode
from .taps import TapPoller
from .voice_conversation import VoiceConversation
from .voice_commands import VoiceCommands
from .voice_input import Voice
from .voice_dialogue import VoiceDialogue
from .voice_effect import VoiceEffect
from .voice_profiles import VoiceProfiles
from .voice_wake import VoiceWake

LOG = logging.getLogger(__name__)


class ServiceVoice(Voice):
    async def respond(self, decision_id, name, intent):
        if name != EXPLORATION:
            await super().respond(decision_id, name, intent)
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


def demo_config_differences(settings: ServiceSettings, config: Config, standard: Config) -> list[ConfigDifference]:
    if settings.config_profile != "demo":
        return []
    differences = []
    for section in ("environment", "policy", "probes", "state"):
        expected = vars(getattr(standard, section))
        for key, demo in vars(getattr(config, section)).items():
            if demo != expected[key]:
                differences.append(ConfigDifference(key=f"agent.{section}.{key}", standard=expected[key], demo=demo))
    standard_min = ServiceSettings.model_fields["consolidation_min_minutes"].default
    if settings.consolidation_min_minutes != standard_min:
        differences.append(ConfigDifference(
            key="consolidation_min_minutes", standard=standard_min, demo=settings.consolidation_min_minutes,
        ))
    return sorted(differences, key=lambda item: item.key)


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
        if (self.mode == "live" and self.service.voice_conversation.active is not None
                and decision.action in SUGGESTION_ACTIONS):
            snapshot["deferred_suggestion"] = {"action": decision.action, "variant": decision.variant}
            decision = Decision("deferred", None, None, "conversation_active", "conversation_active")
        if self.service.voice_dialogue.active is None and eligible(
            snapshot, at_ms, decision.action, metadata, self.service.settings.exploration_margin_threshold,
            used=self.memory.session.exploration_count > 0, live=self.mode == "live",
        ):
            decision = Decision(EXPLORATION, None, None, "The model is unsure during a pause.", "active_exploration")
            metadata["message"] = QUESTION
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
                saved = json.loads(row["snapshot"])
                audit = saved.get("decision_diagnostics", {})
                deferred = saved.get("deferred_suggestion", {})
                previous = (row["action"], row["variant"], audit.get("hard_rule"), audit.get("backend", "rules"),
                            audit.get("model_version"),
                            deferred.get("action"), deferred.get("variant"))
        deferred = snapshot.get("deferred_suggestion", {})
        current = (decision.action, decision.variant, metadata.get("hard_rule"), metadata["backend"],
                   metadata.get("model_version"),
                   deferred.get("action"), deferred.get("variant"))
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
        perception = (
            person["snapshot"]
            if person is not None and person["type"] == PERCEPTION and at_ms < self.memory.expiry() else {}
        )
        expression = perception.get("expression", perception.get("facial_expression"))
        timezone = self.db.execute("SELECT timezone FROM session_metadata WHERE session_id=?", (session_id,)).fetchone()
        return {
            **snapshot,
            "config_profile": self.service.settings.config_profile,
            "calibration": perception.get("calibration"),
            "expression": expression if isinstance(expression, str) and expression.strip()
            and expression != "unknown" and perception.get("expression_valid") is not False else None,
            "facial_expression": perception.get("facial_expression") if perception.get("expression_valid") else None,
            "interaction_mode": self.service.interaction_mode,
            "local_hour": local_hour(at_ms, timezone[0] if timezone else self.service.zone_name),
            "conversation_active": self.mode == "live" and self.service.voice_conversation.active is not None,
            "device_environment": self.service.settings.environment_source == "device",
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
            self.db.execute(
                "UPDATE decisions SET interaction_mode=? WHERE decision_id=?",
                (self.service.interaction_mode, decision_id),
            )
            row = self.db.execute(DECISION_QUERY + " WHERE d.decision_id=?", (decision_id,)).fetchone()
            self.service.publish_decision(row)
            if row["action"] == EXPLORATION:
                self.service.publish_exploration(row, "asked")
        return decision_id

    def record_output(self, decision_id, at_ms, decision, result):
        if decision.action == EXPLORATION:
            # Publishing the question to the panel is itself an output.
            super().record_output(decision_id, at_ms, decision, result)
            return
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
        upstream = self.devices.camera_stream
        self.camera_relay = CameraRelay(upstream, clock=store.clock)
        self.actions = Actions(self)
        self.taps = TapPoller(self)
        self.voice_commands = VoiceCommands(self)
        effect = self.db.execute("SELECT preset FROM voice_effect_settings WHERE id=1").fetchone()
        self.voice_effect = VoiceEffect(settings, effect["preset"] if effect else None)
        self.voice_profiles = VoiceProfiles(self)
        self.voice = ServiceVoice(self)
        self.voice_dialogue = VoiceDialogue(self)
        self.voice_conversation = VoiceConversation(self)
        self.perception = PerceptionSupervisor(
            settings, store.clock, lambda status: store.add_stream("perception_status", status.model_dump()),
            publish_enrollment=lambda result: store.add_stream(
                "enrollment_result", result.model_dump(exclude_none=True), ts_ms=result.at_ms,
            ),
            command=perception_command, camera_upstream=upstream,
            camera_stream=local_camera_url(settings.port) if upstream else None,
        )
        standard_config = load_config()
        self.config = config or standard_config
        if settings.agent:
            self.config = override_config(self.config, settings.agent)
        self.config_differences = demo_config_differences(settings, self.config, standard_config)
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
        self.adapters = AdapterStore(store, self.decision_engine)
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
        self.voice_conversation.recover()
        self.wake = VoiceWake(self)
        self.last_snapshot = None
        self.tick_error = None
        self.pending_consolidation = asyncio.Event()
        self.tasks = []

    @property
    def session_id(self) -> str | None:
        session = self.agent.memory.session
        return session.id if session else None

    @property
    def interaction_mode(self) -> InteractionMode:
        return self.db.execute("SELECT interaction_mode FROM interaction_settings WHERE id=1").fetchone()[0]

    def set_interaction_mode(
        self, mode: InteractionMode, *, source: InteractionModeSource, tap_cursor=None, tap_event: TapEvent | None = None,
    ) -> InteractionModeResult:
        payload = InteractionModeChange(interaction_mode=mode, source=source)
        with self.store.transaction():
            if tap_cursor is not None:
                self.db.execute("UPDATE interaction_settings SET tap_boot_id=?,tap_seq=? WHERE id=1", tap_cursor)
            changed = self.db.execute(
                "UPDATE interaction_settings SET interaction_mode=? WHERE id=1 AND interaction_mode!=?", (mode, mode),
            ).rowcount
            if changed:
                seq = self.store.add_stream("interaction_mode_changed", payload.model_dump())
            else:
                seq = self.store.latest_event_seq()
            if tap_event is not None:
                self.store.add_stream("tap", tap_event.model_dump(exclude_none=True), ts_ms=tap_event.ts_ms)
        if changed:
            if mode == "focus" and self.voice.decision_id is not None:
                self.voice.cancel(self.voice.decision_id)
            feedback = self.actions.interaction_feedback
            self.actions.start_task(feedback(mode, announce=False) if mode == "buddy" and source == "voice" else feedback(mode))
        return InteractionModeResult(interaction_mode=mode, source=source, changed=bool(changed), epoch=self.store.epoch, seq=seq)

    def effect_status(self, seq=None):
        return VoiceEffectStatus(preset=self.voice_effect.preset, epoch=self.store.epoch,
                                 seq=self.store.latest_event_seq() if seq is None else seq)

    def set_voice_effect(self, preset):
        changed = self.voice_effect.preset != preset
        try:
            effect = VoiceEffect(self.settings, preset) if changed else self.voice_effect
        except (ImportError, OSError):
            raise DialogueUnavailable("voice_effect_unavailable") from None
        with self.store.transaction():
            self.db.execute("INSERT INTO voice_effect_settings VALUES(1,?) "
                            "ON CONFLICT(id) DO UPDATE SET preset=excluded.preset", (preset,))
            seq = self.store.add_stream("voice_effect_changed", {"preset": preset}) if changed else None
        self.voice_effect = effect
        return self.effect_status(seq)

    def register_session(self, session_id: str, cutoff_ms: int) -> None:
        if self.profile.version(session_id=session_id) is None:
            self.profile.freeze(session_id, cutoff_ms, self.decision_history(cutoff_ms))
        self.db.execute(
            "INSERT INTO session_metadata(session_id,mode,timezone,config_version,config_profile,consolidation_min_minutes) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET config_profile='demo', "
            "consolidation_min_minutes=excluded.consolidation_min_minutes WHERE excluded.config_profile='demo'",
            (session_id, self.agent.mode, self.zone_name, self.config.version, self.settings.config_profile,
             self.settings.consolidation_min_minutes),
        )
        if not self.config.probes.count:
            self.db.execute(
                "UPDATE probes SET status='missed' WHERE session_id=? AND status IN ('scheduled','prompted')",
                (session_id,),
            )

    def decision_history(self, cutoff: int) -> dict:
        fields = self.settings.history_context_fields
        real_sessions = {
            row["session_id"]: row for row in self.db.execute(
                "SELECT session_id,started_ms,ended_ms FROM sessions WHERE ended_ms<=? AND data_origin='real'",
                (cutoff,),
            )
            if self.store.personal_evidence_session(row["session_id"])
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
                "WHERE f.ts_ms<=? AND f.response IN ('accept','wait') AND d.action!='exploration'", (cutoff,),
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
            exploration_count=session.exploration_count if session else 0,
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
        retrain_reasons = self.adapters.monitor()
        interaction_mode, seq, last_change = self.store.interaction_snapshot()
        return Health(
            epoch=self.store.epoch, seq=seq, now_ms=self.store.clock(),
            mode=self.agent.mode, interaction_mode=interaction_mode, interaction_mode_last_change=last_change,
            model_backend=self.model.backend, model=self.model.name,
            model_fallback_reason=self.model.fallback_reason, config_version=self.config.version,
            config_profile=self.settings.config_profile, config_differences=self.config_differences,
            profile_version=self.profile.current_version().version, sources=sources, slots=self.slots(),
            tick_error=self.tick_error,
            decision_backend=self.decision_engine.backend, decision_model_version=self.decision_engine.version,
            decision_fallback_reason=self.decision_fallback_reason,
            base_retrain_suggested=bool(retrain_reasons), base_retrain_reasons=retrain_reasons,
            signal_seconds=self.config.state.signal_seconds, valid_seconds=self.config.environment.valid_seconds,
            latest_event_seq=seq,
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
        self.check_air_recovery(now)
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

    def decision(self, decision_id: str, *, with_contributions=False) -> DecisionRecord | None:
        row = self.db.execute(DECISION_QUERY + " WHERE d.decision_id=?", (decision_id,)).fetchone()
        if row is None:
            return None
        details = decision_row(row)
        if with_contributions and details.get("contributions") is None:
            details["contributions"] = self.adapters.explain_saved(details)
        return DecisionRecord.model_validate(details)

    def publish_decision(self, row) -> None:
        decision = DecisionRecord.model_validate(decision_row(row))
        self.store.add_stream("decision", decision.model_dump(), session_id=decision.session_id)

    def publish_exploration(self, row, phase):
        details = decision_row(row)["exploration"]
        self.store.add_stream("exploration", {"decision_id": row["decision_id"], "phase": phase,
                                             "exploration": details}, session_id=row["session_id"])

    def answer_exploration(self, decision_id, answer):
        decision = self.decision(decision_id)
        if decision is None or decision.action != EXPLORATION:
            raise ValueError("decision is not an exploration question")
        self.feedback(
            "wait" if answer == "no" else "accept", decision_id=decision_id, correct_state=None,
            exploration_choice=None if answer == "no" else answer,
        )
        return self.decision(decision_id)

    def answer_probe(self, probe_id, **answers):
        now = self.store.clock()
        row = self.db.execute("SELECT session_id FROM probes WHERE probe_id=?", (probe_id,)).fetchone()
        snapshot = None
        if row and row["session_id"] == self.session_id and answers.get("suitability") in ("yes", "no"):
            snapshot = self.agent.decision_snapshot(now)
        self.store.answer_probe(probe_id, now, adapter_snapshot=snapshot, **answers)

    def feedback(
        self, response: str, *, decision_id: str | None, correct_state: str | None, source="panel",
        word_count=None, speech_ms=None, exploration_choice=None,
    ) -> str:
        record_id = self.store.add_feedback(
            response, self.store.clock(), decision_id=decision_id, correct_state=correct_state, source=source,
            word_count=word_count, speech_ms=speech_ms,
            exploration_choice=exploration_choice,
        )
        if response in ("accept", "wait") and decision_id:
            if source == "panel":
                self.voice.cancel(decision_id)
            row = self.db.execute(DECISION_QUERY + " WHERE d.decision_id=?", (decision_id,)).fetchone()
            self.publish_decision(row)
            if row["action"] == EXPLORATION:
                phase = "needs_choice" if response == "accept" and row["exploration_choice"] is None else "answered"
                self.publish_exploration(row, phase)
            if self.db.execute("SELECT 1 FROM session_records WHERE session_id=?", (row["session_id"],)).fetchone():
                self.recalculate(row["session_id"])
        return record_id

    def check_air_recovery(self, now):
        if (self.agent.mode != "live" or self.voice_conversation.active is not None or self.voice.task is not None
                or self.voice_dialogue.active is not None or self.actions.active_groups or self.actions.tasks):
            return
        reading = self.agent.memory.reading
        if (not reading or reading["status"] != "valid" or not self.devices.environment_available(reading)
                or now - reading["ts_ms"] > milliseconds(self.config.environment.valid_seconds)):
            return
        ppm = reading["co2_ppm"]
        row = self.db.execute("UPDATE ventilation_followups SET recovered_ms=? WHERE decision_id=("
                              "SELECT decision_id FROM ventilation_followups WHERE recovered_ms IS NULL "
                              "AND accepted_ms>=? AND accepted_ms<? AND (?<800 OR baseline_ppm-?>=300) "
                              "ORDER BY accepted_ms LIMIT 1) RETURNING decision_id",
                              (now, now - 15 * 60_000, reading["ts_ms"], ppm, ppm)).fetchone()
        if row is not None:
            self.actions.air_fresh(row[0], ppm)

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
            values["config_profile"] = "demo" if self.store.demo_session(row["session_id"]) else "standard"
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
        summary_en = None
        error_code = None
        elapsed = None
        proposals = []
        minimum = self.db.execute(
            "SELECT consolidation_min_minutes FROM session_metadata WHERE session_id=?", (session_id,),
        ).fetchone()[0]
        if minimum is None:
            minimum = self.settings.consolidation_min_minutes
        if record.time.effective_ms >= round(minimum * 60_000):
            summary, summary_en = template(record)
            mode = "template"
            _, profile = self.profile.context(None)
            allowed = {session_id, *(item["event_id"] for item in self.store.session_events(session_id))}
            source = record.model_dump(
                mode="json", exclude={"summary", "profile_proposals", "probes", "decisions"},
            )
            source["decisions"] = [
                item.model_dump(
                    mode="json", include={
                        "decision_id", "ts_ms", "action", "variant", "emitted", "feedback", "feedback_ts_ms", "exploration",
                    },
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
                if not output.summary.strip() or len(output.summary) > 120 or not output.summary_en.strip():
                    raise ModelError("invalid_summary")
                summary = output.summary
                summary_en = limit_english(output.summary_en, SUMMARY_EN_MAX_WORDS, word_count) or summary_en
                proposals, mode = output.proposals, "model"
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
            summary=summary, summary_en=summary_en, method=mode, error=error_code, model_elapsed_ms=elapsed,
            contains_simulated_data=record.contains_simulated_data,
            contains_replay_data=record.contains_replay_data,
            config_profile=record.config_profile,
        )
        with self.store.transaction():
            if self.db.execute("SELECT 1 FROM session_summaries WHERE session_id=?", (session_id,)).fetchone():
                return None
            self.db.execute("INSERT INTO session_summaries VALUES(?,?)", (session_id, final.model_dump_json()))
            for proposal in proposals:
                payload = proposal.model_dump()
                if proposal.text_en is not None:
                    payload["text_en"] = limit_english(proposal.text_en, PROFILE_EN_MAX_CHARS)
                self.profile.propose_in_transaction(
                    payload, "consolidation", allowed_evidence=allowed, session_id=session_id,
                )
            persist(self.store, recompute(self.store, session_id))
            self.store.add_stream("session_record", {"session_id": session_id, "summary": final.model_dump(mode="json")},
                                  session_id=session_id)
            self.db.execute("INSERT OR IGNORE INTO adapter_pending VALUES(?)", (session_id,))
        await self.update_adapter(session_id)
        return final

    async def update_adapter(self, session_id):
        await self.adapters.update(session_id)
        self.db.execute("DELETE FROM adapter_pending WHERE session_id=?", (session_id,))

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
            waiting = self.db.execute(
                "SELECT session_id FROM adapter_pending JOIN sessions USING(session_id) ORDER BY ended_ms,sessions.rowid",
            ).fetchall()
            for row in waiting:
                try:
                    await self.update_adapter(row[0])
                except Exception:
                    LOG.exception("StudyMate personal adapter update failed")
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
        self.voice_profiles.start()
        self.wake.start()
        self.step(self.store.clock())
        self.tasks = [asyncio.create_task(loop()) for loop in (self.fast_loop, self.consolidation_loop)]
        if self.devices.main.url and self.settings.main_action_token:
            self.tasks.append(asyncio.create_task(self.taps.run()))
        self.devices.begin()

    async def close_streams(self):
        await self.camera_relay.close()
        # Settle an active voice window before Uvicorn drains its HTTP connections.
        await self.wake.close()
        await self.voice_conversation.close()
        await self.voice_profiles.close()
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
