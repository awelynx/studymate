from copy import deepcopy
import json
import random
import sqlite3

import pytest

from studymate.agent import ingest
from studymate.agent.cli import main
from studymate.agent.config import load_config
from studymate.agent.events import ENV, PERSON, SESSION, SUGGESTION, validate_event
from studymate.agent.jsonl import Follower
from studymate.agent.policy import decide
from studymate.agent.runtime import Agent
from studymate.agent.simulate import sample_events
from studymate.agent.storage import Store, encode

MINUTE = 60_000
CONFIG = load_config()
TABLES = ("events", "sessions", "decisions", "outputs", "feedback", "probes", "profiles")


def event(kind, at, source, **fields):
    default_id = f"{source}-{at}"
    return {
        "type": kind, "event_id": fields.pop("event_id", default_id), "source": source,
        "ts_ms": at, "data_origin": "simulated", **fields,
    }


def session(at, action="start", goal=20):
    fields = {"goal_minutes": goal} if action == "start" else {}
    return event(SESSION, at, "sm", action=action, **fields)


def person(at, label="paper_study", quality=1):
    return event(PERSON, at, "camera_board", label=label, quality=quality)


def air(at, co2=660, status="valid"):
    return event(ENV, at, "environment_board", co2_ppm=co2, temperature_c=22, humidity_pct=40, status=status)


def test_ingest_deduplicates_across_connections_and_rejects_content(tmp_path, monkeypatch):
    path = tmp_path / "data.db"
    monkeypatch.setenv("STUDYMATE_DB", str(path))
    assert ingest(person(100))
    assert not ingest(person(100, label="away"), db_path=path)
    with pytest.raises(ValueError, match="unexpected fields"):
        ingest({**person(200), "window_title": "private"})
    with Store(path) as store:
        payload, = store.db.execute("SELECT payload FROM events").fetchall()
        assert json.loads(payload[0])["label"] == "paper_study"


@pytest.mark.parametrize("changes", [
    {"quality": True}, {"quality": -0.1}, {"quality": float("nan")}, {"ts_ms": 1.5},
    {"probs": {"paper_study": 2}}, {"probs": []}, {"data_origin": "replay"},
])
def test_person_event_validation(changes):
    with pytest.raises(ValueError):
        validate_event({**person(13), **changes})


def test_follow_jsonl_commits_complete_lines_once(tmp_path):
    path = tmp_path / "signals.jsonl"
    valid = encode(person(100)).encode()
    path.write_bytes(valid[:20])
    warnings = []
    follower = Follower(path)
    with Store(":memory:") as store:
        follower.poll(store, warnings.append)
        assert store.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
        with path.open("ab") as target:
            target.write(valid[20:] + b"\nmalformed\n" + valid + b"\n")
        follower.poll(store, warnings.append)
        follower.poll(store, warnings.append)
        assert store.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
        assert warnings == [f"{path}:2: invalid UTF-8 JSON"]


def test_state_stabilization_quality_and_expiry():
    with Store(":memory:") as store:
        agent = Agent(store, CONFIG, replay=True)
        store.ingest_many([
            session(0), person(0), person(5_000), person(11_000, "natural_pause"), person(21_000, "natural_pause"),
            person(30_000, "no_face"), person(40_000, "no_face"), person(50_000, "away"),
            person(65_000, "paper_study", 0.49), person(66_000, "custom_tag"),
            person(67_000, "paper_study", 0.5), person(72_000, "paper_study", 0.5),
        ])
        for at, state in (
            (9_999, "unknown"), (10_000, "engaged"), (25_999, "engaged"),
            (26_000, "pause"), (59_999, "pause"), (60_000, "away"),
            (65_000, "unknown"), (66_000, "unknown"), (77_000, "engaged"),
            (91_999, "engaged"), (92_000, "unknown"),
        ):
            agent.tick(at)
            assert agent.memory.state == state, at


def test_custom_labels_and_calibration_hook(tmp_path):
    path = tmp_path / "labels.toml"
    path.write_text('[labels]\nreading = "engaged"\n', encoding="utf-8")
    config = load_config(path)
    with Store(":memory:") as store:
        store.ingest_many({**person(at), "probs": {"reading": 0.9}} for at in (100, 5100))
        agent = Agent(store, config, calibrate=lambda label, probs: max(probs, key=probs.get))
        agent.tick(10_100)
        assert agent.memory.state == "engaged"
        assert config.version != CONFIG.version


def test_memory_rebuild_with_sessions_signals_and_feedback(tmp_path):
    path = tmp_path / "rebuild.db"
    with Store(path) as store:
        store.ingest_many([
            session(0), session(MINUTE, "pause"), session(2 * MINUTE, "resume"),
            session(3 * MINUTE, "break_start"), session(4 * MINUTE, "break_end"),
            air(13 * MINUTE, 750), air(16 * MINUTE, 800), air(20 * MINUTE, 855),
            person(20 * MINUTE), person(20 * MINUTE + 5_000), person(20 * MINUTE + 18_000),
            person(20 * MINUTE + 20_000, "natural_pause"), person(20 * MINUTE + 25_000, "natural_pause"),
        ])
        scheduled = Agent(store, CONFIG, rng=random.Random(7))
        scheduled.tick(0)
        probe_times = [
            row[0] for row in store.db.execute("SELECT scheduled_ms FROM probes ORDER BY ordinal")
        ]
        assert 4 * MINUTE <= probe_times[0] <= probe_times[1] <= 16 * MINUTE
        assert probe_times[1] - probe_times[0] >= 8 * MINUTE
        prompt = scheduled.tick(probe_times[0]).probes
        store.answer_probe(prompt[0], probe_times[0] + 1, activity="studying", energy="low")
        at = 20 * MINUTE + 35_000
        tick = scheduled.tick(at)
        assert not tick.outputs
        assert store.db.execute("SELECT action,variant FROM decisions").fetchone()[:] == (
            "suggest_break", "ventilate",
        )
        store.add_feedback("state", at + 1, correct_state="pause")
        at += 2
        scheduled.tick(at)
        live = deepcopy(scheduled.memory.snapshot(at, "baseline"))
        assert live["continuous_ms"] == at - 4 * MINUTE
        assert live["since_rest_ms"] == live["continuous_ms"]
        assert live["state_since_ms"] == at - 2
        assert live["state_proportions"]["engaged"] == pytest.approx(25_000 / (5 * MINUTE))
        assert sum(live["state_proportions"].values()) == pytest.approx(1)
        assert live["co2_change_ppm"] == 105 and live["co2_rising"]
        assert live["suggestions_emitted"] == live["rejections"] == 0
        assert live["shadow_suggestions"] == 1
        assert live["last_rejected_ms"] is None
        assert live["load"] == "normal" and "energy" not in live
        assert store.db.execute("SELECT shadow_suggestions FROM sessions").fetchone()[0] == 1
        assert store.db.execute("SELECT COUNT(*) FROM feedback").fetchone()[0] == 1
    with Store(path) as store:
        rebuilt = Agent(store, CONFIG)
        rebuilt.tick(at)
        assert rebuilt.memory.snapshot(at, "baseline") == live
        assert not rebuilt.tick(at).outputs
        rebuilt.tick(22 * MINUTE + 1)
        assert not rebuilt.memory.snapshot(22 * MINUTE + 1, "baseline")["environment_available"]


def conditions(**overrides):
    return {
        "state": "pause", "continuous_ms": 9 * MINUTE, "goal_ms": 10 * MINUTE,
        "habitual_ms": 10 * MINUTE, "load": "normal", "environment_available": True,
        "co2_ppm": 650, "co2_rising": False, "co2_high": False,
        "rejections": 0, "last_rejected_ms": None, "last_suggestion_ms": None,
        "suggestions_for_mode": 0, **overrides,
    }


@pytest.mark.parametrize(("overrides", "rule"), [
    ({"state": "engaged"}, "state_engaged"), ({"state": "away"}, "state_away"),
    ({"state": "unknown"}, "state_unknown"),
    ({"last_rejected_ms": 15 * MINUTE + 1}, "rejection_cooldown"),
    ({"last_suggestion_ms": 10 * MINUTE + 1}, "suggestion_spacing"),
    ({"suggestions_for_mode": 3}, "session_limit"),
])
def test_all_hard_rules_suppress_scoring(overrides, rule):
    result = decide(conditions(**overrides), 20 * MINUTE, CONFIG.policy)
    assert result.action == "silent"
    assert result.rule == rule and result.reason
    assert result.score is None


@pytest.mark.parametrize(("overrides", "action", "variant"), [
    ({"continuous_ms": MINUTE}, "silent", None),
    ({"last_rejected_ms": 15 * MINUTE, "last_suggestion_ms": 10 * MINUTE}, "suggest_break", "short_rest"),
    ({"co2_ppm": 1000, "co2_high": True}, "suggest_break", "ventilate"),
    ({"co2_ppm": 890, "co2_rising": True}, "suggest_break", "ventilate"),
    ({"continuous_ms": 11 * MINUTE, "load": "high"}, "suggest_wrapup", None),
])
def test_scoring_actions_and_boundary_times(overrides, action, variant):
    result = decide(conditions(**overrides), 20 * MINUTE, CONFIG.policy)
    assert (result.action, result.variant) == (action, variant)
    assert result.score == pytest.approx(result.benefit - (1 - result.acceptance_probability))
    assert result.reason


def test_goal_while_engaged_waits_until_pause_and_does_not_repeat():
    with Store(":memory:") as store:
        agent = Agent(store, CONFIG, replay=True)
        store.ingest_many([
            session(0, goal=1), *(person(at) for at in range(0, 61_000, 10_000)),
            person(61_000, "natural_pause"), person(71_000, "natural_pause"),
            person(81_000, "natural_pause"),
        ])
        agent.tick(60_000)
        assert store.db.execute("SELECT pending_suggestion FROM sessions").fetchone()[0] == 1
        assert store.db.execute("SELECT action,rule FROM decisions").fetchone()[:] == ("deferred", "goal_engaged")
        agent.tick(85_000)
        candidates = store.db.execute("SELECT ts_ms,candidate FROM decisions ORDER BY ts_ms").fetchall()
        assert list(map(tuple, candidates)) == [
            (60_000, "goal_reached_without_pause"), (76_000, "pending_goal_at_pause"),
        ]
        assert store.db.execute("SELECT pending_suggestion FROM sessions").fetchone()[0] == 0


def test_goal_during_existing_pause_has_one_candidate():
    with Store(":memory:") as store:
        agent = Agent(store, CONFIG, replay=True)
        store.ingest_many([
            session(0, goal=0.5), person(8_000, "natural_pause"),
            person(18_000, "natural_pause"), person(28_000, "natural_pause"),
        ])
        agent.tick(36_000)
        assert store.db.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == 1


def test_same_replay_is_identical_and_no_baseline_output(tmp_path, capsys):
    original = tmp_path / "events.jsonl"
    # Deliberately reverse timestamps to exercise event-time ordering.
    original.write_text("\n".join(map(encode, reversed(list(sample_events())))), encoding="utf-8")
    results = []
    for name in ("one", "two", "two"):
        path = tmp_path / f"{name}.db"
        assert main(["--db", str(path), "replay", str(original)]) == 0
        assert capsys.readouterr() == ("", "")
        with sqlite3.connect(path) as db:
            results.append({table: db.execute(f"SELECT * FROM {table}").fetchall() for table in TABLES})
            decisions = db.execute("SELECT action,variant,reason,snapshot FROM decisions ORDER BY ts_ms").fetchall()
            assert [(action, variant) for action, variant, *_ in decisions if action != "deferred"] == [
                ("silent", None), ("suggest_break", "short_rest"),
                ("suggest_break", "ventilate"), ("suggest_wrapup", None),
            ]
            assert sum(action == "deferred" for action, *_ in decisions) == 4
            assert all(reason and json.loads(snapshot) for _, _, reason, snapshot in decisions)
    assert results[0] == results[1] == results[2]
    assert results[0]["outputs"] == []


def test_baseline_live_loop_records_only_shadow_recommendations():
    with Store(":memory:") as store:
        store.ingest_many(sample_events())
        agent = Agent(store, CONFIG, clock=lambda: 1_800_010_000_000)
        assert not agent.tick().outputs
        assert store.db.execute("SELECT count(*) FROM outputs").fetchone()[0] == 0
        assert store.db.execute("SELECT SUM(shadow_suggestions) FROM sessions").fetchone()[0] == 3


def test_short_session_only_schedules_a_feasible_probe_and_can_skip():
    with Store(":memory:") as store:
        agent = Agent(store, CONFIG, rng=random.Random(3))
        store.ingest(session(0, goal=10))
        agent.tick(0)
        rows = store.db.execute("SELECT status,scheduled_ms FROM probes ORDER BY ordinal").fetchall()
        assert [row["status"] for row in rows] == ["scheduled", "unscheduled"]
        when = rows[0]["scheduled_ms"]
        assert 2 * MINUTE <= when <= 8 * MINUTE
        probe, = agent.tick(when).probes
        store.answer_probe(probe, when + 1)
        agent.tick(when + 2)
        assert "energy" not in agent.memory.snapshot(when + 2, "baseline")
        assert store.db.execute(
            "SELECT status,suitable,energy FROM probes WHERE probe_id=?", (probe,),
        ).fetchone()[:] == ("skipped", None, None)


def test_late_signal_keeps_original_and_received_times_and_rebuilds_in_arrival_order():
    with Store(":memory:", clock=lambda: 22_000) as store:
        agent = Agent(store, CONFIG, replay=True)
        store.ingest_many([session(0), person(0)])
        agent.tick(20_000)
        store.ingest_many([
            person(18_000, "natural_pause"), person(16_000, "away"), person(19_000, "natural_pause"),
        ])
        agent.tick(36_000)
        snapshot = agent.memory.snapshot(36_000, "baseline")
        assert snapshot["state"] == "pause"
        assert snapshot["person_ts_ms"] == 19_000
        assert snapshot["state_since_ms"] == 35_001
        row = store.db.execute(
            "SELECT ts_ms,received_ms,applied_ms FROM events WHERE event_id='camera_board-18000'",
        ).fetchone()
        assert row[:] == (18_000, 22_000, 20_001)
        rebuilt = Agent(store, CONFIG, replay=True)
        rebuilt.tick(36_000)
        assert rebuilt.memory.snapshot(36_000, "baseline") == snapshot


def test_auto_away_backdates_break_and_reconstruction_resets_on_return(tmp_path):
    path = tmp_path / "auto-away.db"
    with Store(path) as store:
        agent = Agent(store, CONFIG, replay=True)
        store.ingest_many([
            session(0), person(0), person(5_000), session(20_000, "pause"), session(40_000, "resume"),
            *(person(at, "away") for at in range(50_000, 200_001, 10_000)),
            person(230_000), person(235_000),
        ])
        agent.tick(30_000)
        assert agent.memory.session.duration(30_000) == 20_000
        agent.tick(199_999)
        assert agent.memory.session.phase == "active"
        assert agent.memory.state_since == 80_000
        agent.tick(200_000)
        assert agent.memory.session.phase == "break"
        assert agent.memory.session.duration(200_000) == 60_000
        row = store.db.execute(
            "SELECT json_extract(payload,'$.action'),ts_ms,received_ms,applied_ms "
            "FROM events WHERE source='auto_away'",
        ).fetchone()
        assert row[:] == ("break_start", 80_000, 200_000, 200_000)
    with Store(path) as store:
        agent = Agent(store, CONFIG, replay=True)
        agent.tick(229_999)
        assert agent.memory.state == "unknown"
        assert agent.memory.session.phase == "break"
        agent.tick(240_000)
        assert agent.memory.session.phase == "active"
        assert agent.memory.session.last_rest_ms == 240_000
        assert agent.memory.session.duration(240_000) == 0
        assert store.db.execute(
            "SELECT json_extract(payload,'$.action'),ts_ms FROM events WHERE source='auto_away' ORDER BY seq",
        ).fetchall()[1][:] == ("break_end", 240_000)
        rebuilt = Agent(store, CONFIG, replay=True)
        rebuilt.tick(240_000)
        assert rebuilt.memory.snapshot(240_000, "baseline") == agent.memory.snapshot(240_000, "baseline")


def test_brief_away_and_unknown_continue_study_timer():
    with Store(":memory:") as store:
        agent = Agent(store, CONFIG, replay=True)
        store.ingest_many([
            session(0), person(0), person(5_000), person(15_000, "natural_pause"),
            person(25_000, "natural_pause"), *(person(at, "away") for at in (35_000, 45_000, 55_000)),
        ])
        agent.tick(200_000)
        assert agent.memory.state == "unknown"
        assert agent.memory.session.duration(200_000) == 200_000
        assert not store.db.execute("SELECT 1 FROM events WHERE source='auto_away'").fetchone()


@pytest.mark.parametrize(("label", "wait"), [("paper_study", 10_000), ("natural_pause", 15_000)])
def test_stabilization_requires_two_fresh_samples_in_hold(label, wait):
    with Store(":memory:") as store:
        agent = Agent(store, CONFIG, replay=True)
        initial = person(0, label)
        store.ingest_many([initial, {**initial, "event_id": "same-sampling-time"}])
        agent.tick(wait)
        assert agent.memory.state == "unknown"
        second_at = wait + 1
        store.ingest_many([person(second_at, label), person(second_at + 1, label)])
        agent.tick(second_at + wait - 1)
        assert agent.memory.state == "unknown"
        agent.tick(second_at + wait)
        assert agent.memory.state == CONFIG.labels[label]


@pytest.mark.parametrize(("label", "state", "reason"), [
    ("paper_study", "engaged", "仍在投入"),
    ("away", "away", "当前离座"),
    (None, "unknown", "当前状态未知"),
])
def test_non_pause_goal_crossing_is_a_single_unscored_deferred_decision(label, state, reason):
    with Store(":memory:") as store:
        agent = Agent(store, CONFIG, replay=True)
        store.ingest(session(0, goal=1))
        if label is not None:
            store.ingest_many(person(at, label) for at in range(0, 61_000, 5_000))
        agent.tick(100_000)
        row, = store.db.execute("SELECT ts_ms,action,rule,score,reason FROM decisions").fetchall()
        assert row[:4] == (60_000, "deferred", f"goal_{state}", None)
        assert reason in row[4]
        assert store.db.execute("SELECT shadow_suggestions FROM sessions").fetchone()[0] == 0
        assert store.db.execute("SELECT COUNT(*) FROM outputs").fetchone()[0] == 0


def test_warming_and_unavailable_use_last_valid_environment_reading_until_expiry():
    with Store(":memory:") as store:
        agent = Agent(store, CONFIG, replay=True)
        store.ingest_many([
            session(0), air(0, 750), air(10_000, 700), air(20_000, 850),
            air(30_000, None, "warming_up"), air(40_000, None, "unavailable"),
        ])
        for at, status in ((30_000, "warming_up"), (40_000, "unavailable"), (140_000, "unavailable")):
            agent.tick(at)
            snap = agent.memory.snapshot(at, "baseline")
            assert snap["environment_available"]
            assert snap["environment_latest_status"] == status
            assert snap["environment_status"] == "valid" and snap["environment_ts_ms"] == 20_000
            assert snap["co2_ppm"] == 850 and snap["co2_rising"] and snap["co2_change_ppm"] == 100
        agent.tick(140_001)
        snap = agent.memory.snapshot(140_001, "baseline")
        assert not snap["environment_available"] and snap["co2_ppm"] is None


def test_probe_questions_partial_responses_and_uncertainty_are_stored_for_evaluation(tmp_path, capsys):
    path = tmp_path / "probes.db"
    with Store(path) as store:
        agent = Agent(store, CONFIG, rng=random.Random(4))
        store.ingest(session(0))
        agent.tick(0)
        scheduled = store.db.execute("SELECT scheduled_ms FROM probes ORDER BY ordinal").fetchall()
        first, = agent.tick(scheduled[0][0]).probes
        store.answer_probe(first, scheduled[0][0] + 1, activity="uncertain", energy="low")
        agent.tick(scheduled[0][0] + 2)
        snap = agent.memory.snapshot(scheduled[0][0] + 2, "baseline")
        assert snap["load"] == "normal" and "energy" not in snap
        second, = agent.tick(scheduled[1][0]).probes
        assert main(["--db", str(path), "feedback", "probe", second, "--suitable", "unclear"]) == 0
        assert capsys.readouterr().out.strip() == "提示前自评已记录。"
        rows = store.db.execute(
            "SELECT status,activity,energy,suitability,suitable FROM probes ORDER BY ordinal",
        ).fetchall()
        assert list(map(tuple, rows)) == [
            ("answered", "uncertain", "low", None, None),
            ("answered", None, None, "unclear", None),
        ]


def test_session_note_only_in_start_payload_and_session(tmp_path, capsys):
    path = tmp_path / "note.db"
    note = "完成习题第三问"
    assert main(["--db", str(path), "session", "start", "--goal", "20", "--note", note]) == 0
    assert note not in capsys.readouterr().out
    with Store(path) as store:
        row = store.db.execute("SELECT ts_ms,received_ms,payload FROM events").fetchone()
        assert row["ts_ms"] == row["received_ms"]
        assert json.loads(row["payload"])["note"] == note
        agent = Agent(store, CONFIG, replay=True)
        agent.tick(row["ts_ms"])
        assert store.db.execute("SELECT note FROM sessions").fetchone()[0] == note
        assert "note" not in agent.memory.snapshot(row["ts_ms"], "baseline")
    with pytest.raises(ValueError, match="one line"):
        validate_event({**session(0), "note": "one\ntwo"})
    with pytest.raises(ValueError, match="only session start"):
        validate_event({**session(0, "stop"), "note": "one"})


def test_live_scoring_is_disabled(tmp_path, capsys):
    assert main(["--db", str(tmp_path / "live.db"), "run", "--mode", "live"]) == 1
    assert "影子评分" in capsys.readouterr().err


def test_shadow_spacing_and_quota_are_separate_from_previous_live_suggestions():
    with Store(":memory:") as store:
        agent = Agent(store, CONFIG, replay=True)
        initial = session(0)
        store.ingest(initial)
        store.insert_event(event(
            SUGGESTION, 11 * MINUTE + 30_000, "sm-legacy", mode="live", session_id=initial["event_id"],
        ), internal=True)
        for at in range(0, 46 * MINUTE, 10_000):
            label = "natural_pause" if at // MINUTE in (12, 13, 23, 34, 45) and at % MINUTE < 30_000 else "focused"
            store.ingest(person(at, label))
            if at % MINUTE == 0:
                store.ingest(air(at, 1200))
        agent.tick(46 * MINUTE)
        rows = store.db.execute(
            "SELECT action,rule,snapshot FROM decisions WHERE action!='deferred' ORDER BY ts_ms",
        ).fetchall()
        assert [row[:2] for row in rows] == [
            ("suggest_break", None), ("silent", "suggestion_spacing"),
            ("suggest_wrapup", None), ("suggest_wrapup", None), ("silent", "session_limit"),
        ]
        assert json.loads(rows[0]["snapshot"])["suggestions_emitted"] == 1
        assert json.loads(rows[0]["snapshot"])["shadow_suggestions"] == 0
        assert json.loads(rows[-1]["snapshot"])["shadow_suggestions"] == 3
        assert store.db.execute("SELECT shadow_suggestions FROM sessions").fetchone()[0] == 3
        assert store.db.execute("SELECT COUNT(*) FROM outputs").fetchone()[0] == 0
