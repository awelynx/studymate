from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from hashlib import sha256
from itertools import groupby
import json
import random

from .clock import unix_ms
from .config import Config, milliseconds
from .events import AUTO_AWAY, FEEDBACK, SESSION, SUGGESTION
from .memory import LabelCalibrator, Memory
from .fast_decisions import SUGGESTION_ACTIONS
from .policy import decide, defer_at_goal
from .storage import Store, encode


@dataclass
class Tick:
    received_ms: int
    outputs: list[tuple[str, str, str | None, str]] = field(default_factory=list)
    probes: list[str] = field(default_factory=list)


class Agent:
    def __init__(
        self, store: Store, config: Config, *, mode: str = "baseline",
        clock: Callable[[], int] = unix_ms, rng: random.Random | None = None,
        calibrate: LabelCalibrator | None = None, replay: bool = False,
        output_channel: str | None = None,
    ):
        if mode != "baseline" and (mode != "live" or output_channel is None):
            raise ValueError("当前设计仅支持影子评分，请使用 --mode baseline")
        self.store = store
        self.db = store.db
        self.config = config
        self.mode = mode
        self.output_channel = output_channel
        self.clock = clock
        self.rng = rng if rng is not None else random.Random()
        self.calibrate = calibrate
        self.replay = replay
        self.memory = Memory(config, calibrate)
        self.cursor = None
        self.at_ms = -1

    def stored_cursor(self) -> int:
        row = self.db.execute("SELECT at_ms FROM runtime_cursor WHERE singleton=1").fetchone()
        return row["at_ms"] if row else -1

    def rebuild(self, through_ms: int) -> None:
        """Recompute memory using the effective event timeline and persisted suggestion events."""
        self.memory = Memory(self.config, self.calibrate)
        self.at_ms = -1
        rows = self.db.execute(
            "SELECT applied_ms,payload,internal FROM events WHERE applied_ms<=? ORDER BY applied_ms,seq",
            (through_ms,),
        )
        for at_ms, group in groupby(rows, key=lambda row: row["applied_ms"]):
            self.advance(at_ms - 1, None)
            suggestions = []
            breaks = []
            for row in group:
                event = json.loads(row["payload"])
                if event["type"] == SUGGESTION:
                    suggestions.append(event)
                elif row["internal"] and event["type"] == SESSION and event["source"] == AUTO_AWAY:
                    breaks.append(event)
                else:
                    self.memory.apply(event, at_ms)
            # Automatic breaks were recorded after settling the sensor state at this timestamp.
            self.evaluate(at_ms, None, breaks)
            for event in suggestions:
                self.memory.apply(event, at_ms)
        self.advance(through_ms, None)
        self.cursor = through_ms

    def tick(self, through_ms: int | None = None) -> Tick:
        now = self.clock() if through_ms is None else through_ms
        result = Tick(now)
        try:
            with self.store.transaction():
                cursor = self.stored_cursor()
                if self.cursor != cursor:
                    self.rebuild(cursor)
                if now <= cursor:
                    return result
                self.db.execute(
                    "INSERT OR IGNORE INTO profiles(version,configuration) VALUES(?,?)",
                    (self.config.version, self.config.payload),
                )
                first_ms = cursor + 1
                rows = self.db.execute(
                    "SELECT seq,MAX(ts_ms,?) AS effective_ms,payload FROM events "
                    "WHERE applied_ms IS NULL AND ts_ms<=? ORDER BY effective_ms,seq",
                    (first_ms, now),
                ).fetchall()
                for at_ms, group in groupby(rows, key=lambda row: row["effective_ms"]):
                    self.advance(at_ms - 1, result)
                    for row in group:
                        event = json.loads(row["payload"])
                        previous = self.memory.session
                        self.apply(event, at_ms)
                        self.db.execute("UPDATE events SET applied_ms=? WHERE seq=?", (at_ms, row["seq"]))
                        owner = event.get("session_id")
                        session = previous or self.memory.session
                        if owner is not None or session is not None:
                            self.link_event(row["seq"], owner or session.id)
                    self.evaluate(at_ms, result)
                self.advance(now, result)
                self.db.execute(
                    "INSERT INTO runtime_cursor VALUES(1,?) ON CONFLICT(singleton) "
                    "DO UPDATE SET at_ms=excluded.at_ms", (now,),
                )
                if not self.replay:
                    self.poll_probes(now, result)
            self.cursor = now
        except BaseException:
            self.cursor = None
            raise
        return result

    def advance(self, through_ms: int, result: Tick | None) -> None:
        while (deadline := self.next_deadline()) is not None and deadline <= through_ms:
            self.evaluate(deadline, result)
        if through_ms > self.at_ms:
            self.evaluate(through_ms, result)

    def next_deadline(self) -> int | None:
        return self.memory.next_deadline(self.at_ms)

    def candidate(self, at_ms: int, changed: bool) -> str | None:
        return self.memory.candidate(at_ms, changed)

    def evaluate(self, at_ms: int, result: Tick | None, stored_breaks: Sequence[dict] = ()) -> None:
        self.at_ms = at_ms
        session = self.memory.session
        changed = self.memory.settle_state(at_ms)
        breaks = self.memory.automatic_break_events(at_ms)
        if result is None:
            for event in stored_breaks:
                self.memory.apply(event, at_ms)
        elif session is not None:
            for action, started_ms in breaks:
                self.record_auto_break(session.id, action, started_ms, at_ms, result)
        prior_pending = session.pending_suggestion if session is not None else False
        candidate = self.candidate(at_ms, changed)
        if result is None or session is None:
            return
        if prior_pending != session.pending_suggestion:
            self.db.execute(
                "UPDATE sessions SET pending_suggestion=? WHERE session_id=?",
                (session.pending_suggestion, session.id),
            )
        if candidate is not None:
            self.record_decision(session.id, at_ms, candidate, result)

    def apply(self, event: dict, at_ms: int) -> None:
        previous = self.memory.session
        self.memory.apply(event, at_ms)
        session = self.memory.session
        if event["type"] == SESSION:
            if previous is None and session is not None:
                self.db.execute(
                    "INSERT INTO sessions(session_id,started_ms,goal_minutes,goal_category,note,data_origin,phase) "
                    "VALUES(?,?,?,?,?,?,?)", (
                        session.id, at_ms, event.get("goal_minutes") or 0, event.get("goal_category"),
                        event.get("note"), event["data_origin"], session.phase,
                    ),
                )
                if not self.replay:
                    self.schedule_probes(session.id, at_ms, session.goal_ms)
            elif previous is not None and session is None:
                self.db.execute(
                    "UPDATE sessions SET ended_ms=?,phase='stopped',pending_suggestion=0 WHERE session_id=?",
                    (at_ms, previous.id),
                )
                self.db.execute(
                    "UPDATE probes SET status='missed' WHERE session_id=? AND status IN ('scheduled','prompted')",
                    (previous.id,),
                )
            elif session is not None:
                self.db.execute(
                    "UPDATE sessions SET phase=?,pending_suggestion=? WHERE session_id=?",
                    (session.phase, session.pending_suggestion, session.id),
                )
        elif event["type"] == FEEDBACK and event["response"] == "state":
            self.db.execute(
                "UPDATE feedback SET observed_state=? WHERE feedback_id=?",
                (self.memory.state, event["event_id"]),
            )

    def record_auto_break(
        self, session_id: str, action: str, event_ms: int, at_ms: int, result: Tick,
    ) -> None:
        event_id = sha256(f"{AUTO_AWAY}:{session_id}:{action}:{at_ms}".encode()).hexdigest()[:24]
        event = self.store.internal_event(
            SESSION, event_id, session_id, event_ms, source=AUTO_AWAY, action=action,
        )
        self.store.insert_event(
            event, internal=True, applied_ms=at_ms, received_ms=at_ms if self.replay else result.received_ms,
        )
        self.link_internal_event(event_id, session_id)
        self.apply(event, at_ms)

    def link_event(self, seq: int, session_id: str) -> None:
        pass

    def link_internal_event(self, event_id: str, session_id: str) -> None:
        pass

    def record_decision(self, session_id: str, at_ms: int, candidate: str, result: Tick) -> str | None:
        snapshot = self.decision_snapshot(at_ms)
        decision, metadata = self.choose_decision(snapshot, at_ms, candidate)
        if not self.should_record_decision(at_ms, snapshot, decision, metadata):
            return None
        snapshot["decision_diagnostics"] = metadata
        decision_id = sha256(f"{session_id}:{at_ms}".encode()).hexdigest()[:24]
        self.db.execute(
            "INSERT INTO decisions(decision_id,session_id,ts_ms,mode,candidate,action,variant,score,rule,"
            "benefit,acceptance_probability,config_version,snapshot,reason) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                decision_id, session_id, at_ms, self.mode, candidate, decision.action, decision.variant,
                decision.score, decision.rule, decision.benefit, decision.acceptance_probability,
                self.config.version, encode(snapshot), decision.reason,
            ),
        )
        if decision.action not in SUGGESTION_ACTIONS:
            return decision_id
        event = self.store.internal_event(
            SUGGESTION, decision_id, session_id, at_ms, mode=self.mode, action=decision.action,
        )
        self.store.insert_event(
            event, internal=True, applied_ms=at_ms, received_ms=at_ms if self.replay else result.received_ms,
        )
        self.link_internal_event(decision_id, session_id)
        self.memory.apply(event, at_ms)
        if self.mode == "baseline":
            self.db.execute(
                "UPDATE sessions SET shadow_suggestions=shadow_suggestions+1 WHERE session_id=?", (session_id,),
            )
        else:
            self.record_output(decision_id, at_ms, decision, result)
        return decision_id

    def record_output(self, decision_id, at_ms, decision, result):
        self.db.execute(
            "INSERT INTO outputs(output_id,ts_ms,channel) VALUES(?,?,?)",
            (decision_id, at_ms, self.output_channel),
        )
        result.outputs.append((decision_id, decision.action, decision.variant, decision.reason))

    def should_record_decision(self, at_ms, snapshot, decision, metadata) -> bool:
        return True

    def choose_decision(self, snapshot: dict, at_ms: int, candidate: str):
        if candidate == "goal_reached_without_pause":
            decision = defer_at_goal(snapshot)
        else:
            decision = decide(snapshot, at_ms, self.config.policy)
        return decision, {"backend": "rules"}

    def decision_snapshot(self, at_ms: int) -> dict:
        return self.memory.snapshot(at_ms, self.mode)

    def schedule_probes(self, session_id: str, start_ms: int, goal_ms: int | None) -> None:
        if goal_ms is None:
            return
        settings = self.config.probes
        earliest = start_ms + round(goal_ms * settings.earliest_fraction)
        latest = start_ms + round(goal_ms * settings.latest_fraction)
        separation = milliseconds(settings.spacing_seconds)
        count = settings.count if not separation else min(settings.count, (latest - earliest) // separation + 1)
        compressed_end = latest - max(count - 1, 0) * separation
        offsets = sorted(self.rng.randint(earliest, compressed_end) for _ in range(count))
        for index in range(settings.count):
            ordinal = index + 1
            scheduled = offsets[index] + index * separation if index < count else None
            probe_id = sha256(f"probe:{session_id}:{ordinal}".encode()).hexdigest()[:24]
            self.db.execute(
                "INSERT INTO probes(probe_id,session_id,ordinal,scheduled_ms,status) VALUES(?,?,?,?,?)",
                (probe_id, session_id, ordinal, scheduled, "scheduled" if scheduled is not None else "unscheduled"),
            )

    def poll_probes(self, now: int, result: Tick) -> None:
        session = self.memory.session
        if session is None or session.goal_ms is None:
            return
        due = self.db.execute(
            "SELECT probe_id FROM probes WHERE session_id=? AND status='scheduled' "
            "AND scheduled_ms<=? ORDER BY ordinal DESC", (session.id, now),
        ).fetchall()
        if not due:
            return
        last_prompt = self.db.execute(
            "SELECT MAX(prompted_ms) FROM probes WHERE session_id=?", (session.id,),
        ).fetchone()[0]
        separation = milliseconds(self.config.probes.spacing_seconds)
        latest = session.started_ms + round(session.goal_ms * self.config.probes.latest_fraction)
        ready_at = now if last_prompt is None else last_prompt + separation
        for index, row in enumerate(due):
            probe_id = row["probe_id"]
            if index == 0 and ready_at <= now <= latest:
                self.db.execute(
                    "UPDATE probes SET status='prompted',prompted_ms=? WHERE probe_id=?", (now, probe_id),
                )
                result.probes.append(probe_id)
            elif index != 0 or max(now, ready_at) > latest:
                self.db.execute("UPDATE probes SET status='missed' WHERE probe_id=?", (probe_id,))
