from datetime import datetime, timedelta, UTC
import json
from pathlib import Path

import pytest

from studymate.agent import ingest
from studymate.agent.cli import main
from studymate.agent.config import load_config
from studymate.agent.events import PERCEPTION, PERCEPTION_SOURCE, PERSON, SESSION, validate_event
from studymate.agent.jsonl import Follower, PerceptionFile
from studymate.agent.runtime import Agent
from studymate.agent.storage import Store, encode

EXAMPLE = json.loads((Path(__file__).parents[1] / "examples/camera-board-perception-snapshot.json").read_text())


def sample(at_ms=0, **updates):
    timestamp = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=at_ms)
    return {
        **EXAMPLE, "timestamp": timestamp.isoformat(), "online": True,
        "decision_ready": True, "activity": "sample_pause", "state_duration_seconds": 2.75,
        **updates,
    }


def mapped_config_path(tmp_path, bypass=True):
    path = tmp_path / "perception.toml"
    path.write_text(
        "[perception_sources.studymate_perception]\n"
        f"bypass_stabilization = {str(bypass).lower()}\n"
        "[perception_sources.studymate_perception.labels]\n"
        'unknown = "unknown"\nsample_pause = "pause"\nsample_work = "engaged"\nsample_away = "away"\n',
        encoding="utf-8",
    )
    return path


def test_raw_snapshot_dedup_preserves_every_field_and_unknown_schema_warns(tmp_path):
    path = tmp_path / "events.db"
    raw = {**EXAMPLE, "schema_version": 2, "future": {"counts": [1, None]}, "type": "upstream-kind"}
    with pytest.warns(RuntimeWarning, match="schema_version=2") as captured:
        assert ingest(raw, db_path=path)
        assert not ingest({**raw, "extra": "same timestamp"}, db_path=path)
    assert len(captured) == 1
    expected_ts = 1_796_157_445_652
    with Store(path) as store:
        row, = store.db.execute("SELECT event_id,ts_ms,type,payload FROM events").fetchall()
        assert row["event_id"] == f"{PERCEPTION_SOURCE}:{raw['timestamp']}"
        assert (row["ts_ms"], row["type"]) == (expected_ts, PERCEPTION)
        assert json.loads(row["payload"])["snapshot"] == raw


def test_timestamp_requires_timezone_and_accepts_offset():
    with pytest.raises(ValueError, match="time zone"):
        validate_event({**EXAMPLE, "timestamp": "2026-12-01T20:37:25.652475"})
    original = validate_event(EXAMPLE)
    offset = validate_event({**EXAMPLE, "timestamp": "2026-12-02T01:37:25.652475+05:00"})
    assert original["ts_ms"] == offset["ts_ms"]


def test_snapshot_file_skips_bad_reads_and_recovers(tmp_path):
    path = tmp_path / "snapshot.json"
    poller = PerceptionFile(path)
    warnings = []
    with Store(":memory:") as store:
        poller.poll(store, warnings.append)
        assert poller.bad_reads == 0
        for bad in (b'{"schema_version":1,', b"bad json", b"[]", b"\xff"):
            path.write_bytes(bad)
            poller.poll(store, warnings.append)
        assert poller.bad_reads == 4
        path.write_text(encode(sample(10_000)), encoding="utf-8")
        poller.poll(store, warnings.append)
        path.write_text(encode(sample(10_000, activity="changed_but_same_time")), encoding="utf-8")
        poller.poll(store, warnings.append)
        path.write_text(encode(sample(11_000, schema_version=3)), encoding="utf-8")
        poller.poll(store, warnings.append)
        poller.poll(store, warnings.append)
        assert store.perception_activity_counts() == {"sample_pause": 2}
        assert sum("schema_version=3" in warning for warning in warnings) == 1


@pytest.mark.parametrize(("updates", "quality"), [
    ({"online": False}, 0.0),
    ({"decision_ready": False}, 0.0),
    ({"transition_pending": True}, 1.0),
])
def test_unready_and_pending_snapshots_preserve_raw_but_turn_unknown(tmp_path, updates, quality):
    config = load_config(mapped_config_path(tmp_path))
    with Store(":memory:") as store:
        agent = Agent(store, config, replay=True)
        store.ingest_many([sample(10_000), sample(11_000, **updates)])
        agent.tick(10_000)
        assert agent.memory.state == "pause"
        agent.tick(11_000)
        assert agent.memory.state == "unknown"
        assert agent.memory.person["label"] == "sample_pause"
        assert agent.memory.person["quality"] == quality
        assert agent.memory.person["probs"] == {}
        assert agent.memory.reported_duration() is None
        assert store.perception_activity_counts() == {"sample_pause": 2}


def test_source_bypass_uses_reported_duration_and_expires(tmp_path):
    config = load_config(mapped_config_path(tmp_path))
    with Store(":memory:") as store:
        store.ingest_many([
            {"type": SESSION, "event_id": "start", "source": "sm", "data_origin": "simulated",
             "ts_ms": 0, "action": "start", "goal_minutes": 45},
            sample(10_000, target_status="engaged", reason="ignore", facial_expression="ignore",
                   robot_expression_hint="ignore", recent_input=True, idle_seconds=0),
            sample(12_000, state_duration_seconds=4.75),
        ])
        agent = Agent(store, config, replay=True)
        agent.tick(10_000)
        assert agent.memory.state == "pause"
        assert agent.memory.state_since == 7_250
        snap = json.loads(store.db.execute("SELECT snapshot FROM decisions").fetchone()[0])
        assert snap["person_quality"] == 1.0
        assert snap["person_state_duration_seconds"] == 2.75
        assert not snap.keys() & {"target_status", "reason", "facial_expression", "idle_seconds",
                                   "recent_input", "robot_expression_hint"}
        agent.tick(31_999)
        assert agent.memory.state == "pause" and agent.memory.reported_duration() == 4.75
        agent.tick(32_000)
        assert agent.memory.state == "unknown"
        rebuilt = Agent(store, config, replay=True)
        rebuilt.tick(32_000)
        assert rebuilt.memory.snapshot(32_000, "baseline") == agent.memory.snapshot(32_000, "baseline")


def test_reported_away_duration_obeys_existing_automatic_break_rule(tmp_path):
    config = load_config(mapped_config_path(tmp_path))
    with Store(":memory:") as store:
        store.ingest_many([
            {"type": SESSION, "event_id": "start", "source": "sm", "data_origin": "simulated",
             "ts_ms": 0, "action": "start", "goal_minutes": 45},
            sample(124_000, activity="sample_away", state_duration_seconds=120),
            sample(125_000, activity="sample_work", state_duration_seconds=1),
        ])
        agent = Agent(store, config, replay=True)
        agent.tick(124_000)
        assert agent.memory.session.phase == "break"
        assert store.db.execute("SELECT ts_ms,applied_ms FROM events WHERE source='auto_away'").fetchone()[:] == (
            4_000, 124_000,
        )
        agent.tick(125_000)
        assert agent.memory.session.phase == "active" and agent.memory.session.duration(125_000) == 0


def test_source_switch_can_restore_local_stabilization(tmp_path):
    config = load_config(mapped_config_path(tmp_path, bypass=False))
    with Store(":memory:") as store:
        store.ingest_many([sample(10_000, activity="sample_work"), sample(15_000, activity="sample_work")])
        agent = Agent(store, config, replay=True)
        agent.tick(19_999)
        assert agent.memory.state == "unknown"
        agent.tick(20_000)
        assert agent.memory.state == "engaged"
        assert agent.memory.state_since == 20_000 and agent.memory.reported_duration() is None


def test_mixed_jsonl_uses_separate_label_tables_and_preserves_person_signal(tmp_path):
    legacy = {
        "type": PERSON, "source": "camera_board", "label": "paper_study", "quality": 1.0,
        "data_origin": "simulated", "ts_ms": 0, "event_id": "person-0",
    }
    second = {**legacy, "ts_ms": 5_000, "event_id": "person-1"}
    source = tmp_path / "input.jsonl"
    source.write_text("\n".join(map(encode, [
        legacy, second, sample(11_000, activity="focused"),
    ])) + "\n", encoding="utf-8")
    with Store(":memory:") as store:
        warnings = []
        Follower(source).poll(store, warnings.append)
        agent = Agent(store, load_config(), replay=True)
        agent.tick(9_999)
        assert agent.memory.state == "unknown"
        agent.tick(10_000)
        assert agent.memory.state == "engaged"
        agent.tick(11_000)
        assert agent.memory.state == "unknown"
        assert not warnings
        assert dict(store.db.execute("SELECT type,COUNT(*) FROM events GROUP BY type")) == {
            PERCEPTION: 1, PERSON: 2,
        }


def test_default_perception_labels_offline_close_and_reported_away_duration():
    from studymate.agent.cli import unmapped_perception_activities

    config = load_config()
    with Store(":memory:") as store:
        store.session_command("start", 0, {"goal_minutes": 30}, "real")
        agent = Agent(store, config, replay=True)
        for at, activity, expected in [
            (1_000, "screen_study", "engaged"), (2_000, "paper_study", "engaged"),
            (3_000, "pause", "pause"), (4_000, "away", "away"),
            (5_000, "unknown", "unknown"), (6_000, "other", "unknown"),
        ]:
            store.ingest(sample(at, activity=activity))
            agent.tick(at)
            assert agent.memory.state == expected
        store.ingest(sample(125_000, activity="away", online=False, reason="session_ended", state_duration_seconds=120))
        agent.tick(125_000)
        assert agent.memory.state == "unknown"
        assert agent.memory.session.phase == "active"
        assert store.db.execute("SELECT COUNT(*) FROM events WHERE source='auto_away'").fetchone()[0] == 0
        store.ingest(sample(126_000, activity="away", state_duration_seconds=120))
        agent.tick(126_000)
        assert agent.memory.session.phase == "break"
        assert store.db.execute("SELECT ts_ms FROM events WHERE source='auto_away'").fetchone()[0] == 6_000
        assert unmapped_perception_activities(store.perception_activity_counts(), config) == {"other": 1}


def test_run_and_labels_summarize_new_and_all_unmapped_snapshots(tmp_path, capsys, monkeypatch):
    import studymate.agent.cli

    db = tmp_path / "counts.db"
    snapshot = tmp_path / "snapshot.json"
    stream = tmp_path / "input.jsonl"
    config = mapped_config_path(tmp_path)
    with Store(db) as store:
        store.ingest(sample(0, activity="before_run"))
    stream.write_text("\n".join(map(encode, [
        sample(1000, activity="novel"), sample(2000, activity="novel"),
        sample(3000), sample(4000, activity="unknown"),
    ])) + "\n", encoding="utf-8")
    snapshot.write_text(encode(sample(2000, activity="novel")), encoding="utf-8")

    def stop(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(studymate.agent.cli.time, "sleep", stop)
    common = ["--db", str(db), "--config", str(config)]
    assert main([*common, "run", "--perception-file", str(snapshot), "--input", str(stream)]) == 0
    out = capsys.readouterr()
    assert out.out == ""
    assert "遇到的未映射取值及次数：{\"novel\":2}" in out.err
    assert "无效读取次数：0" in out.err
    assert main([*common, "labels"]) == 0
    assert json.loads(capsys.readouterr().out) == {"before_run": 1, "novel": 2}
