from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
from uuid import uuid4
import warnings

from .clock import unix_ms
from .config import STATES
from .events import FEEDBACK, PERCEPTION, PROBE, SESSION, next_phase, validate_event
from .exploration import CHOICES, EXPLORATION
from .probe_options import ACTIVITIES, ENERGIES, SUITABILITIES

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY,
    event_id TEXT NOT NULL,
    type TEXT NOT NULL,
    source TEXT NOT NULL,
    ts_ms INTEGER NOT NULL,
    received_ms INTEGER NOT NULL,
    data_origin TEXT NOT NULL,
    payload TEXT NOT NULL,
    internal INTEGER NOT NULL DEFAULT 0,
    applied_ms INTEGER,
    UNIQUE (internal, event_id)
);
CREATE INDEX IF NOT EXISTS pending_events ON events(ts_ms, seq) WHERE applied_ms IS NULL;
CREATE INDEX IF NOT EXISTS applied_events ON events(applied_ms, seq) WHERE applied_ms IS NOT NULL;
CREATE INDEX IF NOT EXISTS event_types ON events(type, seq);
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    started_ms INTEGER NOT NULL,
    ended_ms INTEGER,
    goal_minutes REAL NOT NULL,
    goal_category TEXT,
    note TEXT,
    data_origin TEXT NOT NULL,
    phase TEXT NOT NULL,
    pending_suggestion INTEGER NOT NULL DEFAULT 0,
    shadow_suggestions INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS profiles (
    version TEXT PRIMARY KEY,
    configuration TEXT NOT NULL,
    trained_through_ms INTEGER,
    sample_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS decisions (
    decision_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    ts_ms INTEGER NOT NULL,
    mode TEXT NOT NULL,
    candidate TEXT NOT NULL,
    action TEXT NOT NULL,
    variant TEXT,
    score REAL,
    rule TEXT,
    benefit REAL,
    acceptance_probability REAL,
    config_version TEXT NOT NULL REFERENCES profiles(version),
    snapshot TEXT NOT NULL,
    reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outputs (
    output_id TEXT PRIMARY KEY REFERENCES decisions(decision_id),
    ts_ms INTEGER NOT NULL,
    channel TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS decisions_by_session ON decisions(session_id, ts_ms);
CREATE TABLE IF NOT EXISTS feedback (
    feedback_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    decision_id TEXT UNIQUE REFERENCES outputs(output_id),
    ts_ms INTEGER NOT NULL,
    response TEXT NOT NULL,
    correct_state TEXT,
    observed_state TEXT,
    source TEXT NOT NULL DEFAULT 'panel' CHECK(source IN ('panel', 'voice')),
    word_count INTEGER,
    speech_ms INTEGER
);
CREATE TABLE IF NOT EXISTS probes (
    probe_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    ordinal INTEGER NOT NULL,
    scheduled_ms INTEGER,
    prompted_ms INTEGER,
    answered_ms INTEGER,
    status TEXT NOT NULL,
    suitable INTEGER,
    energy TEXT,
    activity TEXT,
    suitability TEXT,
    UNIQUE (session_id, ordinal)
);
CREATE INDEX IF NOT EXISTS probes_by_session ON probes(session_id, status, scheduled_ms);
CREATE TABLE IF NOT EXISTS runtime_cursor (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    at_ms INTEGER NOT NULL
);
"""


def db_path(path: str | Path | None = None) -> str:
    return str(path or os.environ.get("STUDYMATE_DB") or "data/local/studymate.sqlite3")


def encode(data: object) -> str:
    return json.dumps(data, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


class Store:
    def __init__(self, path: str | Path | None = None, *, clock=unix_ms):
        self.clock = clock
        path = db_path(path)
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=15, isolation_level=None)
        try:
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(SCHEMA)
            if self.db.execute("PRAGMA user_version").fetchone()[0] < 3:
                self.migrate()
        except BaseException:
            self.db.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.db.close()

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def migrate(self) -> None:
        with self.transaction():
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if version < 1:
                columns = {
                    "events": {"received_ms": "INTEGER"},
                    "sessions": {"note": "TEXT", "shadow_suggestions": "INTEGER NOT NULL DEFAULT 0"},
                    "probes": {"activity": "TEXT", "suitability": "TEXT"},
                }
                for table, fields in columns.items():
                    known = {row["name"] for row in self.db.execute(f"PRAGMA table_info({table})")}
                    for name, sql_type in fields.items():
                        if name not in known:
                            self.db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}")
                self.db.execute(
                    "UPDATE sessions SET shadow_suggestions=(SELECT COUNT(*) FROM decisions d "
                    "WHERE d.session_id=sessions.session_id AND d.mode='baseline' "
                    "AND d.action IN ('suggest_break','suggest_wrapup','selfcheck'))"
                )
                self.db.execute(
                    "UPDATE probes SET suitability=CASE suitable WHEN 1 THEN 'yes' WHEN 0 THEN 'no' END "
                    "WHERE suitability IS NULL"
                )
                self.db.execute("PRAGMA user_version=1")
            if version < 2:
                if "source" not in {row["name"] for row in self.db.execute("PRAGMA table_info(feedback)")}:
                    self.db.execute(
                        "ALTER TABLE feedback ADD COLUMN source TEXT NOT NULL DEFAULT 'panel' "
                        "CHECK(source IN ('panel', 'voice'))"
                    )
                self.db.execute("PRAGMA user_version=2")
            if version < 3:
                known = {row["name"] for row in self.db.execute("PRAGMA table_info(feedback)")}
                for column in ("word_count", "speech_ms"):
                    if column not in known:
                        self.db.execute(f"ALTER TABLE feedback ADD COLUMN {column} INTEGER")
                self.db.execute("PRAGMA user_version=3")

    def insert_event(
        self, event: dict, *, internal: bool = False, applied_ms: int | None = None,
        received_ms: int | None = None,
    ) -> bool:
        statement = """
            INSERT INTO events(event_id,type,source,ts_ms,received_ms,data_origin,payload,internal,applied_ms)
            VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(internal,event_id) DO NOTHING
        """
        received_ms = self.clock() if received_ms is None else received_ms
        return self.db.execute(statement, (
            event["event_id"], event["type"], event["source"], event["ts_ms"], received_ms,
            event["data_origin"], encode(event), internal, applied_ms,
        )).rowcount == 1

    def ingest(self, event, *, received_ms: int | None = None, warn=None, allow_goalless=False) -> bool:
        event = validate_event(event, allow_goalless=allow_goalless)
        inserted = self.insert_event(event, received_ms=received_ms)
        if inserted and event["type"] == PERCEPTION:
            version = event["snapshot"].get("schema_version")
            if type(version) is not int or version != 1:
                message = (
                    f"{PERCEPTION} schema_version={encode(version)}，当前预期为 1，"
                    f"快照 {encode(event['event_id'])} 已记录"
                )
                if warn is None:
                    warnings.warn(message, RuntimeWarning, stacklevel=2)
                else:
                    warn(message)
        return inserted

    def ingest_many(self, events, *, warn=None) -> int:
        with self.transaction():
            return sum(self.ingest(event, warn=warn) for event in events)

    def perception_activity_counts(self, after_seq: int = 0) -> dict[str, int]:
        return dict(self.db.execute(
            "SELECT json_extract(payload,'$.snapshot.activity'),COUNT(*) "
            "FROM events WHERE type=? AND seq>? GROUP BY 1 ORDER BY 1",
            (PERCEPTION, after_seq),
        ))

    def session_command(
        self, action: str, now: int, fields: dict, data_origin: str, *, allow_goalless=False,
    ) -> str:
        with self.transaction():
            current = self.db.execute(
                "SELECT phase,data_origin FROM sessions WHERE ended_ms IS NULL"
            ).fetchone()
            phase = current["phase"] if current else None
            session_origin = current["data_origin"] if current else data_origin
            pending = self.db.execute(
                "SELECT payload FROM events WHERE type=? AND applied_ms IS NULL "
                "AND ts_ms<=? ORDER BY ts_ms,seq", (SESSION, now),
            )
            for row in pending:
                pending_event = json.loads(row["payload"])
                upcoming = next_phase(phase, pending_event["action"])
                if phase is None and upcoming == "active":
                    session_origin = pending_event["data_origin"]
                phase = upcoming
            if action == "break":
                action = "break_end" if phase == "break" else "break_start"
            if action == "resume" and phase == "break":
                action = "break_end"
            if next_phase(phase, action) == phase:
                raise ValueError(f"cannot {action} when session phase is {phase or 'none'}")
            event = {
                "type": SESSION, "event_id": uuid4().hex, "source": "sm",
                "ts_ms": now, "data_origin": data_origin if action == "start" else session_origin,
                "action": action, **fields,
            }
            self.ingest(event, received_ms=now, allow_goalless=allow_goalless)
            return event["event_id"]

    def internal_event(
        self, kind: str, event_id: str, session_id: str, now: int, *, source: str = "sm", **fields,
    ) -> dict:
        session = self.db.execute(
            "SELECT data_origin FROM sessions WHERE session_id=?", (session_id,),
        ).fetchone()
        return {
            "type": kind, "event_id": event_id, "session_id": session_id, "source": source,
            "ts_ms": now, "data_origin": session["data_origin"], **fields,
        }

    def add_feedback(
        self, response: str, now: int, *, decision_id=None, correct_state=None, source="panel",
        word_count=None, speech_ms=None, exploration_choice=None,
    ) -> str:
        with self.transaction():
            if exploration_choice is not None and (
                exploration_choice not in CHOICES or response != "accept" or source != "panel"
            ):
                raise ValueError("invalid exploration choice")
            if response in ("accept", "wait"):
                row = self.db.execute(
                    "SELECT d.session_id,d.action FROM decisions d JOIN outputs o ON d.decision_id=o.output_id "
                    "WHERE o.output_id=?", (decision_id,),
                ).fetchone()
                if row is None:
                    raise ValueError("feedback needs an emitted decision ID")
                existing = self.db.execute(
                    "SELECT feedback_id,response FROM feedback WHERE decision_id=?", (decision_id,),
                ).fetchone()
                if exploration_choice is not None and row["action"] != EXPLORATION:
                    raise ValueError("decision is not an exploration question")
                if existing:
                    if exploration_choice is not None and existing["response"] == "accept" and self.db.execute(
                        "UPDATE feedback SET exploration_choice=? WHERE feedback_id=? AND exploration_choice IS NULL",
                        (exploration_choice, existing["feedback_id"]),
                    ).rowcount:
                        return existing["feedback_id"]
                    raise ValueError("this decision already has feedback")
            elif response == "state" and correct_state in STATES:
                row = self.db.execute("SELECT session_id FROM sessions WHERE ended_ms IS NULL").fetchone()
                if row is None:
                    raise ValueError("state feedback needs an active session")
            else:
                raise ValueError("invalid feedback")
            session_id = row["session_id"]
            event_id = uuid4().hex
            self.db.execute(
                "INSERT INTO feedback(feedback_id,session_id,decision_id,ts_ms,response,correct_state,source,"
                "word_count,speech_ms) VALUES(?,?,?,?,?,?,?,?,?)",
                (event_id, session_id, decision_id, now, response, correct_state, source, word_count, speech_ms),
            )
            if exploration_choice is not None:
                self.db.execute("UPDATE feedback SET exploration_choice=? WHERE feedback_id=?",
                                (exploration_choice, event_id))
            metrics = {"word_count": word_count, "speech_ms": speech_ms} if source == "voice" else {}
            self.insert_event(self.internal_event(
                FEEDBACK, event_id, session_id, now, response=response,
                decision_id=decision_id, correct_state=correct_state, feedback_source=source, **metrics,
            ), internal=True, received_ms=now)
            return event_id

    def answer_probe(
        self, probe_id: str, now: int, *, activity: str | None = None, energy: str | None = None,
        suitability: str | None = None, adapter_snapshot: dict | None = None,
    ) -> None:
        answers = (activity, energy, suitability)
        for answer, options in zip(answers, (ACTIVITIES, ENERGIES, SUITABILITIES), strict=True):
            if answer is not None and (not isinstance(answer, str) or answer not in options):
                raise ValueError("invalid probe answer")
        skipped = all(answer is None for answer in answers)
        suitable = {"yes": 1, "no": 0}.get(suitability)
        with self.transaction():
            row = self.db.execute(
                "SELECT session_id FROM probes WHERE probe_id=? AND status='prompted'", (probe_id,),
            ).fetchone()
            if row is None:
                raise ValueError("probe is not awaiting an answer")
            self.db.execute(
                "UPDATE probes SET status=?,answered_ms=?,suitable=?,energy=?,activity=?,suitability=? "
                "WHERE probe_id=?",
                ("skipped" if skipped else "answered", now, suitable, energy, activity, suitability, probe_id),
            )
            if suitable is not None and adapter_snapshot is not None:
                self.db.execute("INSERT INTO adapter_probe_snapshots VALUES(?,?)", (probe_id, encode(adapter_snapshot)))
            self.insert_event(self.internal_event(
                PROBE, probe_id, row["session_id"], now, activity=activity, suitability=suitability,
                energy=energy, skipped=skipped,
            ), internal=True, received_ms=now)
