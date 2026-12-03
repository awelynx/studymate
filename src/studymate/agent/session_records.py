from collections import defaultdict, deque
from datetime import datetime, timezone
from importlib.resources import files
import json
from statistics import fmean

from .action_types import ACTION_FIELDS, ACTION_JSON
from .config import STATES, Config, milliseconds, parse_config
from .events import AUTO_AWAY, ENV, PERCEPTION, PERSON, SESSION, is_replay_signal, next_phase
from .probe_options import probe_answers
from .runtime import Agent
from .service_store import ServiceStore
from .service_types import (
    ConsolidationRecord, ConsolidationStatistics, DecisionRecord, ProposalResult, SessionEnvironment,
    SessionProbe, SessionQuality, SessionRecord, SessionTime,
)
from .storage import encode

PROMPT = files(__package__).joinpath("consolidation_prompt.txt").read_text(encoding="utf-8")


def decision_row(row) -> dict:
    result = dict(row)
    result["snapshot"] = json.loads(result["snapshot"])
    result.update(result["snapshot"].get("decision_diagnostics", {}))
    result["emitted"] = bool(result["emitted"])
    result["feedback_answered"] = result.get("feedback") is not None
    result["contains_simulated_data"] = result["snapshot"].get("contains_simulated_data", False)
    result["contains_replay_data"] = result["snapshot"].get("contains_replay_data", False)
    result["actions"] = json.loads(result["actions"])
    return result


DECISION_QUERY = (
    "SELECT d.*,o.output_id IS NOT NULL AS emitted,f.response AS feedback,f.ts_ms AS feedback_ts_ms,f.source AS feedback_source,"
    "f.word_count AS feedback_word_count,f.speech_ms AS feedback_speech_ms,"
    f"(SELECT json_group_array({ACTION_JSON}) FROM "
    f"(SELECT {ACTION_FIELDS} FROM hardware_actions WHERE decision_id=d.decision_id ORDER BY seq)) AS actions "
    "FROM decisions d LEFT JOIN outputs o ON o.output_id=d.decision_id "
    "LEFT JOIN feedback f ON f.decision_id=d.decision_id AND f.response IN ('accept','wait')"
)


class Timeline(Agent):
    """Replay historical state with the same signal expiry and stabilization as the fast loop."""

    def __init__(self, store: ServiceStore, config: Config, start: int, end: int, active: list[tuple[int, int]]):
        super().__init__(store, config, replay=True)
        self.start = start
        self.end = end
        self.cursor_ms = start
        self.active = deque(active)
        self.state = "unknown"
        self.changes = 0
        self.state_ms = dict.fromkeys(STATES, 0)
        self.missing_ms = end - start
        self.valid_until = start
        self.checked_reading = None
        self.origins = set()
        self.contains_replay_data = False

    def evaluate(self, at_ms, result, stored_breaks=()):
        if at_ms >= self.start:
            while self.active and self.active[0][0] < at_ms:
                begin, end = self.active[0]
                overlap = min(end, at_ms) - max(begin, self.cursor_ms)
                self.state_ms[self.state] += max(0, overlap)
                if end > at_ms:
                    break
                self.active.popleft()
            self.cursor_ms = at_ms
        super().evaluate(at_ms, result, stored_breaks)
        state = self.memory.state
        if self.start < at_ms < self.end and state != self.state:
            self.changes += 1
        self.state = state
        person = self.memory.person
        if self.start <= at_ms < self.end and person and at_ms < self.memory.expiry():
            self.origins.add(person["data_origin"])
            self.contains_replay_data |= is_replay_signal(person)
        reading = self.memory.reading
        if reading is not None and reading is not self.checked_reading:
            self.checked_reading = reading
            valid_until = min(self.end, reading["ts_ms"] + milliseconds(self.config.environment.valid_seconds))
            usable = max(0, valid_until - max(self.valid_until, at_ms))
            self.missing_ms -= usable
            if usable:
                self.origins.add(reading["data_origin"])
            self.valid_until = max(self.valid_until, valid_until)


def phase_intervals(events: list[dict], start: int, end: int) -> tuple[list[tuple[int, int]], int, int]:
    phase = "active"
    active = []
    rests = rest_ms = 0
    cursor = start
    for event in events:
        if event["type"] != SESSION or event["action"] == "start":
            continue
        upcoming = next_phase(phase, event["action"])
        if upcoming == phase:
            continue
        at = event["ts_ms"] if event["action"] == "break_start" and event["source"] == AUTO_AWAY else event["applied_ms"]
        at = min(end, max(cursor, at))
        if phase == "active":
            active.append((cursor, at))
        elif phase == "break":
            rest_ms += at - cursor
        if upcoming == "break":
            rests += 1
        phase, cursor = upcoming, at
        if phase is None:
            break
    return active, rests, rest_ms


def quality(
    store: ServiceStore, config: Config, session_id: str, events: list[dict], start: int, end: int,
) -> SessionQuality:
    by_source = defaultdict(list)
    unmapped = defaultdict(int)
    for event in events:
        source = event["source"]
        if event["type"] == PERCEPTION:
            snapshot = event["snapshot"]
            labels = config.perception_sources[source].labels
            if snapshot["activity"] not in labels:
                unmapped[source] += 1
            by_source[source].append((event, snapshot.get("online") is True, config.state.signal_seconds))
        elif event["type"] == PERSON:
            if event["label"] not in config.labels:
                unmapped[source] += 1
            by_source[source].append((event, True, config.state.signal_seconds))
        elif event["type"] == ENV:
            by_source[source].append((event, event["status"] != "unavailable", config.environment.valid_seconds))
    ratios = {}
    for source, observations in by_source.items():
        online_ms = 0
        for i, (event, online, ttl) in enumerate(observations):
            next_ms = observations[i + 1][0]["applied_ms"] if i + 1 < len(observations) else end
            if online:
                online_ms += max(0, min(next_ms, event["ts_ms"] + milliseconds(ttl)) - event["applied_ms"])
        ratios[source] = online_ms / (end - start) if end > start else 0.0
    invalid_counts = dict(store.db.execute(
        "SELECT source,COUNT(*) FROM invalid_inputs WHERE session_id=? GROUP BY source", (session_id,),
    ))
    return SessionQuality(
        online_proportions=ratios, invalid_counts=invalid_counts, unmapped_counts=dict(unmapped),
        online_denominator_ms=end - start,
    )


def recompute(store: ServiceStore, session_id: str) -> SessionRecord:
    row = store.db.execute(
        "SELECT s.*,m.mode,m.timezone,m.config_version,p.configuration,v.version FROM sessions s "
        "JOIN session_metadata m USING(session_id) JOIN profile_versions v USING(session_id) "
        "JOIN profiles p ON p.version=m.config_version WHERE s.session_id=? AND s.ended_ms IS NOT NULL",
        (session_id,),
    ).fetchone()
    if row is None:
        raise ValueError("no completed service session with that ID")
    start, end = row["started_ms"], row["ended_ms"]
    config = parse_config(json.loads(row["configuration"]))
    events = store.session_events(session_id)
    active, rests, rest_ms = phase_intervals(events, start, end)
    effective = sum(right - left for left, right in active)
    timeline = Timeline(store, config, start, end, active)
    timeline.rebuild(end)
    reading_rows = [event for event in events if event["type"] == ENV and event["status"] == "valid"]
    co2 = [event["co2_ppm"] for event in reading_rows]
    temperatures = [event["temperature_c"] for event in reading_rows]
    humidity = [event["humidity_pct"] for event in reading_rows]
    decisions = [DecisionRecord.model_validate(decision_row(decision)) for decision in store.db.execute(
        DECISION_QUERY + " WHERE d.session_id=? ORDER BY d.ts_ms,d.rowid", (session_id,),
    )]
    probes = [SessionProbe(**dict(probe)) for probe in store.db.execute(
        "SELECT probe_id,prompted_ms,answered_ms,status,activity,energy,suitability FROM probes "
        "WHERE session_id=? AND prompted_ms IS NOT NULL ORDER BY ordinal", (session_id,),
    )]
    summary = store.db.execute("SELECT document FROM session_summaries WHERE session_id=?", (session_id,)).fetchone()
    proposals = [ProposalResult(
        proposal_id=item["proposal_id"], entry_id=item["entry_id"] if item["rejection"] is None else None,
        status="accepted" if item["rejection"] is None else "rejected", reason=item["rejection"],
    ) for item in store.db.execute(
        "SELECT p.* FROM profile_proposals p JOIN session_profile_proposals sp USING(proposal_id) "
        "WHERE sp.session_id=? ORDER BY p.seq", (session_id,),
    )]
    origins = {row["data_origin"], *(event["data_origin"] for event in events)} | timeline.origins
    if any(decision.contains_simulated_data for decision in decisions):
        origins.add("simulated")
    contains_replay_data = (
        timeline.contains_replay_data or any(is_replay_signal(event) for event in events)
        or any(decision.contains_replay_data for decision in decisions)
    )
    start_event = next((event for event in events if event["event_id"] == session_id), {})
    time = SessionTime(
        effective_ms=effective, break_count=rests, break_ms=rest_ms, state_denominator_ms=effective,
        state_proportions={state: duration / effective if effective else 0.0
                           for state, duration in timeline.state_ms.items()},
        state_changes=timeline.changes,
    )
    environment = SessionEnvironment(
        co2_mean_ppm=fmean(co2) if co2 else None, co2_peak_ppm=max(co2) if co2 else None,
        co2_change_ppm=co2[-1] - co2[0] if co2 else None,
        temperature_range_c=(min(temperatures), max(temperatures)) if temperatures else None,
        humidity_range_pct=(min(humidity), max(humidity)) if humidity else None,
        missing_ms=timeline.missing_ms,
    )
    summary_record = None
    if summary:
        summary_record = ConsolidationRecord.model_validate_json(summary[0]).model_copy(
            update={"statistics": ConsolidationStatistics(time=time, environment=environment)},
        )
    return SessionRecord(
        session_id=session_id, started_ms=start, ended_ms=end, timezone=row["timezone"],
        goal_minutes=row["goal_minutes"] or None, note=row["note"], mode=row["mode"],
        goal_source=start_event.get("goal_source", "explicit") if row["goal_minutes"] else None,
        data_origin="mixed" if len(origins) > 1 else next(iter(origins)),
        contains_simulated_data="simulated" in origins,
        contains_replay_data=contains_replay_data,
        time=time, environment=environment,
        decisions=decisions, probes=probes,
        summary=summary_record,
        profile_proposals=proposals, config_version=row["config_version"], profile_version=row["version"],
        quality=quality(store, config, session_id, events, start, end),
    )


def persist(store: ServiceStore, record: SessionRecord) -> None:
    store.db.execute(
        "INSERT INTO session_records VALUES(?,?) ON CONFLICT(session_id) DO UPDATE SET document=excluded.document",
        (record.session_id, record.model_dump_json()),
    )


def template(record: SessionRecord) -> str:
    emitted = [item for item in record.decisions if item.emitted]
    actions = {"short_rest": "短休", "ventilate": "通风", "suggest_wrapup": "收尾", "selfcheck": "自查"}
    recommendations = "、".join(dict.fromkeys(actions[item.variant or item.action] for item in emitted))
    feedback = f"接受{sum(item.feedback == 'accept' for item in emitted)}次，暂缓{sum(item.feedback == 'wait' for item in emitted)}次"
    suggestions = f"发出{len(emitted)}次建议（{recommendations}），{feedback}。" if emitted else "未发出建议。"
    answered = [probe for probe in record.probes if probe.status == "answered"]
    self_report = "没有自评。"
    if answered:
        latest = answered[-1]
        details = [f"{item['question']}→{item['answer']}" for item in probe_answers(latest)]
        self_report = f"自评已回答{len(answered)}次，最近一次为{'、'.join(details)}。"
    return (
        f"有效学习{record.time.effective_ms / 60000:.2f}分钟，休息{record.time.break_count}次。"
        f"{suggestions}{self_report}"
    )
