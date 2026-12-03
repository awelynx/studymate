import asyncio
from contextlib import contextmanager
import json

from .action_types import ACTION_TIMEOUT_MS
from .events import PERCEPTION, SESSION, next_phase
from .service_types import EventOrder, InputEventPage, InputEventRecord, StreamEvent
from .storage import Store, encode

SERVICE_SCHEMA = """
CREATE TABLE IF NOT EXISTS service_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms INTEGER NOT NULL,
    kind TEXT NOT NULL,
    session_id TEXT,
    turn_id INTEGER,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS service_events_turn ON service_events(turn_id,seq);
CREATE INDEX IF NOT EXISTS service_voice_wake_day ON service_events(json_extract(payload,'$.day')) WHERE kind='voice_wake';
CREATE INDEX IF NOT EXISTS service_events_session ON service_events(session_id);
CREATE UNIQUE INDEX IF NOT EXISTS service_voice_window_phase ON service_events(
    json_extract(payload,'$.window_id'),json_extract(payload,'$.phase')
) WHERE kind='voice_window';
CREATE INDEX IF NOT EXISTS service_events_device ON service_events(json_extract(payload,'$.device.device_id'),seq)
    WHERE kind='device_status';
CREATE TABLE IF NOT EXISTS voice_cloud_costs (
    voice_turn_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    day TEXT NOT NULL,
    estimated_usd REAL NOT NULL,
    PRIMARY KEY(voice_turn_id,item_id)
);
CREATE INDEX IF NOT EXISTS voice_cloud_costs_day ON voice_cloud_costs(day);
CREATE TABLE IF NOT EXISTS hardware_actions (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    action_id TEXT UNIQUE NOT NULL,
    kind TEXT NOT NULL,
    target TEXT NOT NULL,
    group_id TEXT NOT NULL,
    request_id TEXT,
    params TEXT NOT NULL,
    detail TEXT NOT NULL,
    decision_id TEXT REFERENCES decisions(decision_id) ON DELETE CASCADE,
    ts_ms INTEGER NOT NULL,
    result TEXT,
    completed_ms INTEGER,
    error TEXT,
    written_bytes INTEGER
);
CREATE INDEX IF NOT EXISTS hardware_actions_time ON hardware_actions(ts_ms DESC,seq DESC);
CREATE INDEX IF NOT EXISTS hardware_actions_decision ON hardware_actions(decision_id,seq);
CREATE TABLE IF NOT EXISTS source_health (
    source TEXT PRIMARY KEY,
    last_received_ms INTEGER NOT NULL,
    invalid_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS source_details (
    source TEXT PRIMARY KEY,
    slot TEXT,
    source_type TEXT NOT NULL,
    data_origin TEXT
);
CREATE TABLE IF NOT EXISTS device_outages (
    device TEXT NOT NULL,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER,
    PRIMARY KEY(device,start_ms)
);
CREATE TABLE IF NOT EXISTS device_boots (
    device TEXT PRIMARY KEY,
    boot_id TEXT NOT NULL,
    last_restart_ms INTEGER
);
CREATE INDEX IF NOT EXISTS input_events_time ON events(ts_ms,seq) WHERE internal=0;
CREATE INDEX IF NOT EXISTS input_events_type_time ON events(type,ts_ms,seq) WHERE internal=0;
CREATE INDEX IF NOT EXISTS input_events_source ON events(source,seq) WHERE internal=0;
CREATE TABLE IF NOT EXISTS input_transports (
    seq INTEGER REFERENCES events(seq) ON DELETE CASCADE,
    transport TEXT NOT NULL,
    received_ms INTEGER NOT NULL,
    PRIMARY KEY(seq,transport)
);
CREATE INDEX IF NOT EXISTS input_transports_latest ON input_transports(transport,received_ms DESC);
CREATE TABLE IF NOT EXISTS session_events (
    seq INTEGER PRIMARY KEY REFERENCES events(seq) ON DELETE CASCADE,
    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS session_events_session ON session_events(session_id,seq);
CREATE TABLE IF NOT EXISTS chat_turns (
    turn_id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_message TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'text',
    started_ms INTEGER NOT NULL,
    reply TEXT,
    status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_turn_sessions (
    turn_id INTEGER REFERENCES chat_turns(turn_id) ON DELETE CASCADE,
    session_id TEXT REFERENCES sessions(session_id) ON DELETE CASCADE,
    PRIMARY KEY(turn_id,session_id)
);
CREATE TABLE IF NOT EXISTS chat_summary (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    through_turn INTEGER NOT NULL,
    summary TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS profile_entries (
    entry_id TEXT PRIMARY KEY,
    document TEXT NOT NULL,
    status TEXT NOT NULL,
    updated_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS profile_versions (
    version TEXT PRIMARY KEY,
    session_id TEXT UNIQUE REFERENCES sessions(session_id) ON DELETE CASCADE,
    cutoff_ms INTEGER NOT NULL,
    entries TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS profile_decision_inputs (
    version TEXT PRIMARY KEY REFERENCES profile_versions(version) ON DELETE CASCADE,
    settings TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS profile_proposals (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_id TEXT UNIQUE NOT NULL,
    proposed_ms INTEGER NOT NULL,
    source TEXT NOT NULL,
    payload TEXT NOT NULL,
    entry_id TEXT,
    rejection TEXT
);
CREATE TABLE IF NOT EXISTS session_summaries (
    session_id TEXT PRIMARY KEY REFERENCES sessions(session_id) ON DELETE CASCADE,
    document TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS session_metadata (
    session_id TEXT PRIMARY KEY REFERENCES sessions(session_id) ON DELETE CASCADE,
    mode TEXT NOT NULL,
    timezone TEXT NOT NULL,
    config_version TEXT NOT NULL REFERENCES profiles(version)
);
CREATE TABLE IF NOT EXISTS session_records (
    session_id TEXT PRIMARY KEY REFERENCES sessions(session_id) ON DELETE CASCADE,
    document TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS session_profile_proposals (
    session_id TEXT REFERENCES sessions(session_id) ON DELETE CASCADE,
    proposal_id TEXT REFERENCES profile_proposals(proposal_id),
    PRIMARY KEY(session_id,proposal_id)
);
CREATE TABLE IF NOT EXISTS invalid_inputs (
    seq INTEGER PRIMARY KEY,
    session_id TEXT REFERENCES sessions(session_id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    ts_ms INTEGER NOT NULL
);
"""


class ServiceStore(Store):
    def __init__(self, path=None, **kwargs):
        super().__init__(path, **kwargs)
        try:
            self.db.executescript(SERVICE_SCHEMA)
            with self.transaction():
                columns = {row["name"] for row in self.db.execute("PRAGMA table_info(hardware_actions)")}
                if "request_id" not in columns:
                    self.db.execute("ALTER TABLE hardware_actions ADD COLUMN request_id TEXT")
                columns = {row["name"] for row in self.db.execute("PRAGMA table_info(chat_turns)")}
                if "source" not in columns:
                    self.db.execute("ALTER TABLE chat_turns ADD COLUMN source TEXT NOT NULL DEFAULT 'text'")
            self.changed = asyncio.Event()
            self.live_transcripts = []
            self.streams_closing = False
            self.backfill_sessions()
        except BaseException:
            self.db.close()
            raise

    def backfill_sessions(self) -> None:
        """Associate rows written by older runtimes using their effective ordering."""
        with self.transaction():
            if not self.db.execute(
                "SELECT 1 FROM events e LEFT JOIN session_events l USING(seq) "
                "WHERE e.applied_ms IS NOT NULL AND l.seq IS NULL AND e.type=? LIMIT 1", (SESSION,),
            ).fetchone():
                return
            session_id = phase = None
            for row in self.db.execute(
                "SELECT seq,type,payload FROM events WHERE applied_ms IS NOT NULL ORDER BY applied_ms,seq",
            ):
                event = json.loads(row["payload"])
                prior = session_id
                if row["type"] == SESSION:
                    phase = next_phase(phase, event["action"])
                    if not phase:
                        session_id = None
                    elif prior is None:
                        session_id = event["event_id"]
                owner = event.get("session_id") or prior or session_id
                if owner:
                    self.link_event(row["seq"], owner)

    def link_event(self, seq: int, session_id: str) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO session_events(seq,session_id) "
            "SELECT ?,session_id FROM sessions WHERE session_id=?", (seq, session_id),
        )

    def add_stream(self, kind: str, data: dict, *, session_id=None, turn_id=None, ts_ms=None) -> int:
        seq = self.db.execute(
            "INSERT INTO service_events(ts_ms,kind,session_id,turn_id,payload) VALUES(?,?,?,?,?)",
            (self.clock() if ts_ms is None else ts_ms, kind, session_id, turn_id, encode(data)),
        ).lastrowid
        self.changed.set()
        return seq

    def voice_cloud_cost(self, voice_turn_id, item_id, day, estimated_usd):
        self.db.execute("INSERT INTO voice_cloud_costs VALUES(?,?,?,?) ON CONFLICT(voice_turn_id,item_id) "
                        "DO UPDATE SET estimated_usd=excluded.estimated_usd", (voice_turn_id, item_id, day, estimated_usd))

    def voice_cloud_total(self, day):
        return self.db.execute("SELECT COALESCE(SUM(estimated_usd),0) FROM voice_cloud_costs WHERE day=?", (day,)).fetchone()[0]

    def voice_wake_count(self, day):
        return self.db.execute("SELECT COUNT(*) FROM service_events WHERE kind='voice_wake' "
                               "AND json_extract(payload,'$.day')=?", (day,)).fetchone()[0]

    @contextmanager
    def live_stream(self, enabled):
        transcripts = {}
        if enabled:
            self.live_transcripts.append(transcripts)
        try:
            yield transcripts
        finally:
            if enabled:
                self.live_transcripts[:] = [item for item in self.live_transcripts if item is not transcripts]

    def add_live_transcript(self, seq, text):
        # A connection only receives transcripts generated while it is connected.
        for transcripts in self.live_transcripts:
            transcripts.clear()
            transcripts[seq] = text

    def latest_event_seq(self) -> int:
        row = self.db.execute("SELECT seq FROM sqlite_sequence WHERE name='service_events'").fetchone()
        return row[0] if row else 0

    def unfinished_voice_windows(self):
        return self.db.execute(
            "SELECT opened.payload,opened.session_id FROM service_events opened "
            "WHERE opened.kind='voice_window' AND json_extract(opened.payload,'$.phase')='started' "
            "AND json_extract(opened.payload,'$.window_id') IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM service_events closed WHERE closed.kind='voice_window' "
            "AND json_extract(closed.payload,'$.phase')='ended' "
            "AND json_extract(closed.payload,'$.window_id')=json_extract(opened.payload,'$.window_id')) "
            "ORDER BY opened.seq"
        ).fetchall()

    def close_streams(self):
        self.streams_closing = True
        self.changed.set()

    def last_device_update(self, device: str):
        return self.db.execute(
            "SELECT ts_ms,json_extract(payload,'$.device.last_seen_ms') AS last_seen_ms "
            "FROM service_events WHERE kind='device_status' AND json_extract(payload,'$.device.device_id')=? "
            "ORDER BY seq DESC LIMIT 1", (device,),
        ).fetchone()

    def active_device_outage(self, device: str) -> int | None:
        row = self.db.execute(
            "SELECT MIN(start_ms) FROM device_outages WHERE device=? AND end_ms IS NULL", (device,),
        ).fetchone()
        return row[0]

    def record_device_outage(self, device: str, offline: bool, now: int) -> None:
        if offline:
            self.db.execute(
                "INSERT OR IGNORE INTO device_outages(device,start_ms) SELECT ?,? "
                "WHERE NOT EXISTS (SELECT 1 FROM device_outages WHERE device=? AND end_ms IS NULL)", (device, now, device),
            )
        else:
            self.db.execute(
                "UPDATE device_outages SET end_ms=? WHERE device=? AND end_ms IS NULL", (now, device),
            )

    def device_outage_history(self, device: str, now: int):
        return self.db.execute(
            "SELECT start_ms,end_ms FROM device_outages WHERE device=? AND start_ms<=? "
            "AND (end_ms IS NULL OR end_ms>?) ORDER BY start_ms DESC LIMIT 50",
            (device, now, now - 24 * 60 * 60 * 1000),
        )

    def has_health_source(self, source: str) -> bool:
        return self.db.execute(
            "SELECT 1 FROM source_health WHERE source=? UNION ALL SELECT 1 FROM events "
            "WHERE source=? AND internal=0 LIMIT 1", (source, source),
        ).fetchone() is not None

    def events_after(self, after: int, turn_id=None, *, chat_only=False, limit=None) -> list[StreamEvent]:
        # Old device events did not record signal snapshots and cannot use the new wire contract.
        query = "SELECT * FROM service_events WHERE seq>? AND kind!='device_state'"
        args = [after]
        if turn_id is not None:
            query += " AND turn_id=?"
            args.append(turn_id)
        elif chat_only:
            query += " AND turn_id IS NOT NULL"
        query += " ORDER BY seq"
        if limit is not None:
            query += " LIMIT ?"
            args.append(limit)
        result = []
        for row in self.db.execute(query, args):
            kind, data = row["kind"], json.loads(row["payload"])
            if kind in ("action_request", "action_receipt"):
                kind = "action_result"
                data["timeout_ms"] = ACTION_TIMEOUT_MS[data["kind"]]
            elif kind == "decision":
                data.setdefault("feedback_source", "panel" if data.get("feedback") else None)
                data.setdefault("feedback_word_count", None)
                data.setdefault("feedback_speech_ms", None)
                for action in data.get("actions", ()):
                    action.setdefault("timeout_ms", ACTION_TIMEOUT_MS[action["kind"]])
                    action.setdefault("request_id", None)
            if kind == "action_result":
                data.setdefault("request_id", None)
            result.append(StreamEvent(
                seq=row["seq"], ts_ms=row["ts_ms"], kind=kind, turn_id=row["turn_id"], data=data,
            ))
        return result

    def input_events(
        self, *, limit: int, order: EventOrder, source=None, kind=None, since=None, until=None,
        before=None, before_seq=None, skip_device_outages=False,
    ) -> InputEventPage:
        filters = ["internal=0"]
        if skip_device_outages:
            filters.append(
                "NOT EXISTS(SELECT 1 FROM device_outages o WHERE o.device='main' AND events.source=o.device "
                "AND events.ts_ms>=o.start_ms AND (o.end_ms IS NULL OR events.ts_ms<o.end_ms))",
            )
        args = []
        for column, comparison, value in (
            ("source", "=", source), ("type", "=", kind), ("ts_ms", ">=", since), ("ts_ms", "<=", until),
        ):
            if value is not None:
                filters.append(f"{column}{comparison}?")
                args.append(value)
        if order == "time" and before is not None and before_seq is not None:
            filters.append("(ts_ms,seq)<(?,?)")
            args.extend((before, before_seq))
        else:
            for column, value in (("ts_ms", before), ("seq", before_seq)):
                if value is not None:
                    filters.append(f"{column}<?")
                    args.append(value)
        ordering = "ts_ms DESC,seq DESC" if order == "time" else "seq DESC"
        rows = self.db.execute(
            f"SELECT seq,event_id,type,source,ts_ms,received_ms,applied_ms,data_origin,payload FROM events "
            f"WHERE {' AND '.join(filters)} ORDER BY {ordering} LIMIT ?", (*args, limit + 1),
        ).fetchall()
        events = [InputEventRecord(**(dict(row) | {"payload": json.loads(row["payload"])})) for row in rows[:limit]]
        cursor = events[-1] if len(rows) > limit else None
        return InputEventPage(
            events=events, order=order,
            next_before=cursor.ts_ms if cursor and order == "time" else None,
            next_before_seq=cursor.seq if cursor else None,
        )

    def session_events(self, session_id: str) -> list[dict]:
        return [
            {**json.loads(row["payload"]), "applied_ms": row["applied_ms"]}
            for row in self.db.execute(
                "SELECT e.applied_ms,e.payload FROM events e JOIN session_events l USING(seq) "
                "WHERE l.session_id=? ORDER BY e.applied_ms,e.seq", (session_id,),
            )
        ]

    def evidence_exists(self, evidence: str) -> bool:
        # Input IDs and session IDs are legacy IDs. Chat user messages use chat:<turn_id>.
        if self.db.execute(
            "SELECT 1 FROM events WHERE event_id=? UNION ALL SELECT 1 FROM sessions WHERE session_id=? LIMIT 1",
            (evidence, evidence),
        ).fetchone():
            return True
        prefix, _, turn = evidence.partition(":")
        return prefix == "chat" and bool(self.db.execute(
            "SELECT 1 FROM chat_turns WHERE CAST(turn_id AS TEXT)=?", (turn,),
        ).fetchone())

    def simulated_session(self, session_id: str) -> bool:
        return self.db.execute(
            "SELECT 1 FROM sessions WHERE session_id=? AND data_origin='simulated' "
            "UNION ALL SELECT 1 FROM events e JOIN session_events l USING(seq) "
            "WHERE l.session_id=? AND e.data_origin='simulated' "
            "UNION ALL SELECT 1 FROM decisions WHERE session_id=? "
            "AND json_extract(snapshot,'$.contains_simulated_data')=1 "
            "UNION ALL SELECT 1 FROM session_records WHERE session_id=? "
            "AND json_extract(document,'$.contains_simulated_data')=1 LIMIT 1",
            (session_id, session_id, session_id, session_id),
        ).fetchone() is not None

    def simulated_evidence(self, evidence: str) -> bool:
        if self.simulated_session(evidence) or self.db.execute(
            "SELECT 1 FROM events WHERE event_id=? AND data_origin='simulated'", (evidence,),
        ).fetchone():
            return True
        return self.chat_session_evidence(evidence, self.simulated_session)

    def replay_session(self, session_id: str) -> bool:
        return self.db.execute(
            "SELECT 1 FROM events e JOIN session_events l USING(seq) "
            "WHERE l.session_id=? AND e.type=? AND json_extract(e.payload,'$.snapshot.source_kind')='file' "
            "UNION ALL SELECT 1 FROM decisions WHERE session_id=? "
            "AND json_extract(snapshot,'$.contains_replay_data')=1 "
            "UNION ALL SELECT 1 FROM session_records WHERE session_id=? "
            "AND json_extract(document,'$.contains_replay_data')=1 LIMIT 1",
            (session_id, PERCEPTION, session_id, session_id),
        ).fetchone() is not None

    def replay_evidence(self, evidence: str) -> bool:
        if self.replay_session(evidence) or self.db.execute(
            "SELECT 1 FROM events WHERE event_id=? AND type=? "
            "AND json_extract(payload,'$.snapshot.source_kind')='file'", (evidence, PERCEPTION),
        ).fetchone():
            return True
        return self.chat_session_evidence(evidence, self.replay_session)

    def chat_session_evidence(self, evidence: str, check_session) -> bool:
        prefix, _, turn = evidence.partition(":")
        return prefix == "chat" and any(
            check_session(row[0]) for row in self.db.execute(
                "SELECT session_id FROM chat_turn_sessions WHERE CAST(turn_id AS TEXT)=?", (turn,),
            )
        )

    def remove_session(self, session_id: str) -> None:
        self.db.execute(
            "DELETE FROM service_events WHERE session_id=? OR turn_id IN "
            "(SELECT turn_id FROM chat_turn_sessions WHERE session_id=?)", (session_id, session_id),
        )
        removed = self.db.execute(
            "DELETE FROM chat_turns WHERE turn_id IN (SELECT turn_id FROM chat_turn_sessions WHERE session_id=?)",
            (session_id,),
        ).rowcount
        if removed:
            self.db.execute("DELETE FROM chat_summary")
        self.db.execute("DELETE FROM feedback WHERE session_id=?", (session_id,))
        self.db.execute(
            "DELETE FROM outputs WHERE output_id IN (SELECT decision_id FROM decisions WHERE session_id=?)",
            (session_id,),
        )
        self.db.execute("DELETE FROM decisions WHERE session_id=?", (session_id,))
        self.db.execute("DELETE FROM probes WHERE session_id=?", (session_id,))
        self.db.execute("DELETE FROM events WHERE seq IN (SELECT seq FROM session_events WHERE session_id=?)", (session_id,))
        self.db.execute("DELETE FROM events WHERE internal=1 AND json_extract(payload,'$.session_id')=?", (session_id,))
        self.db.execute("DELETE FROM sessions WHERE session_id=?", (session_id,))
