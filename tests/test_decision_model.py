from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import json
import sqlite3
from types import SimpleNamespace

import pytest

from studymate.agent.cli import main
from studymate.agent.config import load_config
from studymate.agent.decision_model import ACTIONS, Encoding, Prediction, load_decision_model
from studymate.agent.fast_decisions import DecisionEngine, map_features
from studymate.agent.model import FakeProvider
from studymate.agent.service import StudyService
from studymate.agent.service_store import ServiceStore
from studymate.agent.service_types import ServiceSettings, StartInput

NOW = 10_000_000
ENV_DEFAULTS = {"co2_ppm": 600, "co2_slope_10m": 0}
CARD = {
    "state": "pause", "pause_s": 52, "engaged_ratio_10m": 0.72, "energy": "ok", "co2_ppm": 1200,
    "co2_slope_10m": 100, "goal_min": 45, "elapsed_min": 35, "habit_min": 25,
    "declines": 1, "min_since_decline": 16, "hist_accept": "high", "nudged": 1,
}


def as_snapshot(card):
    state = "unknown" if card["state"] == "uncertain" else card["state"]
    energy = {"ok": "good", "low": "low", "none": None}[card["energy"]]
    count = {"high": [3, 5], "low": [2, 5], "none": [0, 4]}[card["hist_accept"]]
    ago = card["min_since_decline"]
    pause = card["pause_s"]
    return {
        "state": state, "person_ts_ms": NOW - 1000,
        "state_since_ms": NOW - pause * 1000 if pause is not None else None,
        "engaged_ratio_10m": card["engaged_ratio_10m"], "recent_energy": energy,
        "energy_answered_ms": NOW - 1000 if energy else None, "historical_acceptance": count,
        "goal_ms": card["goal_min"] * 60_000, "continuous_ms": card["elapsed_min"] * 60_000,
        "profile_habitual_ms": card["habit_min"] * 60_000, "habitual_ms": card["goal_min"] * 60_000,
        "environment_available": True, "co2_ppm": card["co2_ppm"], "co2_change_ppm": card["co2_slope_10m"],
        "co2_high": card["co2_ppm"] >= 1000, "co2_rising": card["co2_slope_10m"] >= 100,
        "rejections": card["declines"], "last_rejected_ms": NOW - ago * 60_000 if ago is not None else None,
        "nudged": bool(card["nudged"]), "last_suggestion_ms": None, "suggestions_for_mode": 0, "load": "normal",
    }


def test_features_match_cards_and_expire_inputs():
    snapshot = as_snapshot(CARD)
    card, missing = map_features(snapshot, NOW, ENV_DEFAULTS)
    assert card == CARD and not missing
    snapshot.update(state="unknown", profile_habitual_ms=None, energy_answered_ms=NOW - 30 * 60_000 - 1,
                    environment_available=False, historical_acceptance=[3, 4], last_rejected_ms=None)
    card, missing = map_features(snapshot, NOW, ENV_DEFAULTS)
    assert missing and card == {
        **CARD, "state": "uncertain", "pause_s": None, "energy": "none", "habit_min": 45,
        "co2_ppm": 600, "co2_slope_10m": 0, "hist_accept": "none", "min_since_decline": None,
    }
    assert map_features({**snapshot, "historical_acceptance": [2, 5]}, NOW, {})[0]["hist_accept"] == "low"


@pytest.mark.parametrize(("updates", "rule"), [
    ({"person_ts_ms": NOW - 20_000}, "person_stale"),
    ({"state": "engaged"}, "not_in_pause"),
    ({"last_rejected_ms": NOW - 5 * 60_000 + 1}, "rejection_cooldown"),
    ({"last_rejected_ms": NOW - 6 * 60_000, "rejections": 2}, "repeated_rejection_cooldown"),
    ({"state_since_ms": NOW - 9_999}, "pause_too_short"),
    ({"last_suggestion_ms": NOW - 10 * 60_000 + 1}, "suggestion_spacing"),
    ({"suggestions_for_mode": 3}, "session_limit"),
])
def test_hard_rules_prevent_inference(updates, rule):
    snapshot = {**as_snapshot(CARD), **updates}

    def unexpected(_):
        pytest.fail("a hard rule must prevent prediction")

    fixture = SimpleNamespace(
        encoding=Encoding.fit([CARD]), env_defaults=ENV_DEFAULTS, predict=unexpected,
    )
    picked, audit = DecisionEngine(load_config(), fixture).evaluate(snapshot, NOW)
    assert picked.action == "silent" and audit["hard_rule"] == rule
    assert audit["probabilities"] is None and audit["backend"] == "xgboost"
    assert len(audit["input_features"]) == len(fixture.encoding.names)
    assert audit["rules_comparison"] is not None


def test_selfcheck_message_and_caps_preserve_prediction():
    probabilities = dict.fromkeys(ACTIONS, 0.0) | {"selfcheck": 1.0}
    model = SimpleNamespace(
        env_defaults=ENV_DEFAULTS, encoding=Encoding.fit([CARD]),
        predict=lambda card: Prediction("selfcheck", probabilities, []),
    )
    engine = DecisionEngine(load_config(), model)
    snapshot = {**as_snapshot(CARD), "nudged": False, "session_note": "复习三页"}
    decision, audit = engine.evaluate(snapshot, NOW)
    assert decision.action == "selfcheck" and audit["message"] == "要回到刚才的小目标「复习三页」吗？"
    for flags, rule in [({"pause_suggested": True}, "same_pause"), ({"nudged": True}, "selfcheck_limit")]:
        decision, audit = engine.evaluate({**snapshot, **flags}, NOW)
        assert decision.action == "silent" and decision.rule == rule
        assert audit["probabilities"] == probabilities and audit["message"] is None


def test_load_fallbacks_are_visible(monkeypatch, tmp_path):
    import builtins

    assert load_decision_model(tmp_path) == (None, "model_missing")
    importing = builtins.__import__

    def deny(name, *args, **kwargs):
        if name == "xgboost":
            raise ModuleNotFoundError(name)
        return importing(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", deny)
    assert load_decision_model() == (None, "xgboost_unavailable")
    with ServiceStore(":memory:") as store:
        service = StudyService(store, ServiceSettings(), FakeProvider())
        health = service.health()
        assert health.decision_backend == "rules" and health.decision_fallback_reason == "xgboost_unavailable"
        _, audit = service.decision_engine.evaluate(as_snapshot(CARD), NOW)
        assert audit["backend"] == "rules" and audit["probabilities"] is None


@pytest.fixture
def decision_model():
    model, reason = load_decision_model()
    if reason == "xgboost_unavailable":
        pytest.skip("install the model extra to run offline/runtime parity")
    assert reason is None
    return model


def test_all_test_cards_match_offline_inference_through_runtime(decision_model):
    import numpy as np

    cards = [json.loads(line) for line in Path("data/vignettes-v2/test.jsonl").read_text().splitlines()]
    model = decision_model
    vector = np.array([model.encoding.vector(card) for card in cards], dtype=float)
    offline = model.booster.inplace_predict(vector)
    engine = DecisionEngine(load_config(), model)
    correct = 0
    for card, expected in zip(cards, offline, strict=True):
        predicted = engine.predict_snapshot(as_snapshot(card), NOW)
        assert predicted.vector == model.encoding.vector(card), card["id"]
        assert list(predicted.probabilities.values()) == pytest.approx(expected, abs=0, rel=0), card["id"]
        assert predicted.action == ACTIONS[expected.argmax()], card["id"]
        correct += predicted.action == card["label"]
    assert correct == 1994


@pytest.mark.parametrize(("flags", "version"), [([], "mvp"), (["--version", "mvp.2"], "mvp.2")])
def test_train_cli_writes_versioned_artifacts(decision_model, tmp_path, capsys, flags, version):
    assert main(["model", "train", "--output", str(tmp_path), *flags]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["version"] == version
    model = tmp_path / f"xgboost-{version}.json"
    card = json.loads((tmp_path / f"xgboost-{version}-card.json").read_text())
    assert card["version"] == version
    assert card["training_data"] == "data/vignettes-v2"
    assert card["model_sha256"] == sha256(model.read_bytes()).hexdigest()


def test_replay_model_is_deterministic_and_shadow_only(decision_model, tmp_path):
    events = tmp_path / "input.jsonl"
    assert main(["simulate", "-o", str(events)]) == 0
    results = []
    for name in ("first", "second"):
        database = tmp_path / f"{name}.sqlite"
        assert main(["--db", str(database), "replay", str(events), "--decision-model"]) == 0
        with sqlite3.connect(database) as db:
            db.row_factory = sqlite3.Row
            assert db.execute("SELECT COUNT(*) FROM outputs").fetchone()[0] == 0
            rows = db.execute("SELECT * FROM decisions ORDER BY ts_ms,decision_id").fetchall()
            assert any(json.loads(row["snapshot"])["decision_diagnostics"]["probabilities"] for row in rows)
            results.append(rows)
    assert results[0] == results[1]


def test_default_goal_and_record_denominators():
    now = [1_800_000_000_000]
    settings = ServiceSettings(personal_source="http", environment_source="http", decision_model_dir="missing")
    assert settings.port == 8710
    with ServiceStore(":memory:", clock=lambda: now[0]) as store:
        service = StudyService(store, settings, FakeProvider())
        key = service.session("start").session_id

        def advance(seconds, activity=None):
            now[0] += seconds * 1000
            if activity:
                packet = {
                    "source": "studymate_perception", "activity": activity, "schema_version": 1,
                    "timestamp": datetime.fromtimestamp(now[0]/1000, timezone.utc).isoformat(),
                    "online": True, "decision_ready": True, "transition_pending": False,
                }
                assert service.ingest([packet])[0].status == "accepted"
            service.step(now[0])

        advance(1, "engaged")  # Unknown upstream label remains in the unmapped count.
        advance(1, "paper_study")
        advance(2)
        service.session("pause")
        advance(2, "away")
        advance(2)
        service.session("break")
        advance(2)
        advance(1, "paper_study")
        service.session("resume")
        advance(3)
        service.session("stop")
        record = service.recalculate(key)
        assert record.goal_minutes == 45 and record.goal_source == "default"
        assert record.time.state_denominator_ms == record.time.effective_ms
        assert record.quality.online_denominator_ms == record.ended_ms - record.started_ms
        assert record.quality.online_denominator_ms > record.time.state_denominator_ms
        assert record.time.state_proportions["away"] == 0
        assert record.quality.online_proportions["studymate_perception"] > 0.8
        assert sum(record.time.state_proportions.values()) == pytest.approx(1.0)
        assert service.recalculate(key) == record


def test_profile_freezes_real_history_counts_and_habit():
    now = [1_800_000_000_000]
    settings = ServiceSettings(
        personal_source="http", environment_source="http", decision_model_dir="missing",
        history_context_fields=["state"],
    )
    probabilities = dict.fromkeys(ACTIONS, 0.0) | {"short_rest": 1.0}
    fixture = SimpleNamespace(
        encoding=Encoding.fit([CARD]), env_defaults=ENV_DEFAULTS,
        predict=lambda card: Prediction("short_rest", probabilities, []),
    )
    with ServiceStore(":memory:", clock=lambda: now[0]) as store:
        service = StudyService(store, settings, FakeProvider(), mode="live")
        service.decision_engine = DecisionEngine(service.config, fixture)
        durations = []
        for index in range(6):
            origin = "simulated" if index == 5 else "real"
            key = service.session("start", StartInput(data_origin=origin)).session_id
            now[0] += (index + 11) * 1000
            assert service.ingest([{
                "source": "studymate_perception", "activity": "pause", "schema_version": 1,
                "timestamp": datetime.fromtimestamp(now[0] / 1000, timezone.utc).isoformat(),
                "data_origin": origin, "online": True, "decision_ready": True,
                "transition_pending": False, "state_duration_seconds": 11,
            }])[0].status == "accepted"
            service.step(now[0])
            emitted = next(item for item in service.decisions(key) if item.action == "suggest_break")
            store.db.execute("INSERT INTO outputs VALUES(?,?,'main_board')", (emitted.decision_id, now[0]))
            store.add_feedback("accept" if index < 3 else "wait", now[0], decision_id=emitted.decision_id)
            now[0] += 1000
            service.session("stop")
            if origin == "real":
                durations.append(service.recalculate(key).time.effective_ms)
            now[0] += 1000
        next_key = service.session("start").session_id
        frozen = service.profile.version(session_id=next_key)
        assert frozen.habitual_ms == sorted(durations)[2]
        assert frozen.acceptance_counts == {'["pause"]': [3, 5]}
        assert frozen.history_context_fields == ["state"]



def test_service_records_only_changed_conclusions_during_two_minute_pause(tmp_path):
    db = tmp_path / "pause.sqlite"
    start = 1_800_000_000_000
    clock = [start - 1]
    settings = ServiceSettings(personal_source="http", environment_source="http", decision_model_dir="missing")
    calls = []

    class CountingEngine(DecisionEngine):
        def evaluate(self, snapshot, at_ms, candidate=None):
            calls.append(at_ms)
            return super().evaluate(snapshot, at_ms, candidate)

    def new_service(store):
        service = StudyService(store, settings, FakeProvider())

        def predict(card):
            action = "short_rest" if card["pause_s"] >= 60 else "silent"
            other = card["pause_s"] / 1000
            probabilities = dict.fromkeys(ACTIONS, 0.0) | {action: 1.0 - other, "ventilate": other}
            return Prediction(action, probabilities, [])

        model = SimpleNamespace(
            env_defaults=ENV_DEFAULTS, encoding=Encoding.fit([CARD]), predict=predict,
        )
        service.decision_engine = CountingEngine(service.config, model)
        return service

    def tick(service, second):
        clock[0] = start + second * 1000
        event = {
            "source": "studymate_perception", "activity": "pause", "schema_version": 1,
            "timestamp": datetime.fromtimestamp(clock[0] / 1000, timezone.utc).isoformat(),
            "data_origin": "simulated", "online": True, "decision_ready": True,
            "transition_pending": False, "state_duration_seconds": second,
        }
        events = [event] if second else [{
            "type": "SessionEvent", "source": "test", "event_id": "pause-fixture", "ts_ms": clock[0],
            "data_origin": "simulated", "action": "start", "goal_minutes": 45,
        }, event]
        assert all(row.status == "accepted" for row in service.ingest(events))
        service.step(clock[0])

    with ServiceStore(db, clock=lambda: clock[0]) as store:
        service = new_service(store)
        for second in range(56):
            tick(service, second)
    with ServiceStore(db, clock=lambda: clock[0]) as store:
        reopened = new_service(store)
        for second in range(56, 121):
            tick(reopened, second)
        decisions = reopened.decisions("pause-fixture")
        assert [(row.ts_ms - start, row.action, row.variant, row.hard_rule, row.backend) for row in decisions] == [
            (0, "silent", None, "pause_too_short", "xgboost"),
            (10_000, "silent", None, None, "xgboost"),
            (60_000, "suggest_break", "short_rest", None, "xgboost"),
            (61_000, "silent", None, "suggestion_spacing", "xgboost"),
        ]
        assert calls == [start + i * 1000 for i in range(121)]
        assert [event.data["decision_id"] for event in store.events_after(0) if event.kind == "decision"] == [
            row.decision_id for row in decisions
        ]
        assert not any(row.emitted for row in decisions)

        # A new stable pause writes its first result even if it matches the prior pause.
        for second, activity, duration in [(121, "screen_study", 0), (122, "pause", 30)]:
            clock[0] = start + second * 1000
            reopened.ingest([{
                "source": "studymate_perception", "activity": activity, "schema_version": 1,
                "timestamp": datetime.fromtimestamp(clock[0] / 1000, timezone.utc).isoformat(),
                "data_origin": "simulated", "online": True, "decision_ready": True,
                "transition_pending": False, "state_duration_seconds": duration,
            }])
            reopened.step(clock[0])
        assert len(reopened.decisions("pause-fixture")) == 5
        assert reopened.decisions("pause-fixture")[-1].hard_rule == "suggestion_spacing"

        reopened.decision_engine = DecisionEngine(reopened.config, None)
        tick(reopened, 123)
        rows = reopened.decisions("pause-fixture")
        assert len(rows) == 6
        assert rows[-1].backend == "rules" and rows[-1].hard_rule == "suggestion_spacing"


def test_goal_deferred_once_per_stable_state_until_pause():
    clock = [1_800_000_000_000]
    settings = ServiceSettings(personal_source="http", environment_source="http", decision_model_dir="missing")
    with ServiceStore(":memory:", clock=lambda: clock[0]) as store:
        service = StudyService(store, settings, FakeProvider())
        key = service.session("start", StartInput(goal_minutes=0.03)).session_id
        for activity in ("paper_study", "paper_study", "away", "paper_study", "unknown", "pause"):
            clock[0] += 1000
            service.ingest([{
                "source": "studymate_perception", "activity": activity, "schema_version": 1,
                "timestamp": datetime.fromtimestamp(clock[0] / 1000, timezone.utc).isoformat(),
                "data_origin": "simulated", "online": True, "decision_ready": True, "transition_pending": False,
                "state_duration_seconds": 0,
            }])
            service.step(clock[0])
        rows = service.decisions(key)
        assert [row.snapshot["state"] for row in rows if row.action == "deferred"] == ["engaged", "away", "unknown"]
        assert rows[-1].candidate == "pending_goal_at_pause"
        assert not any(row.emitted for row in rows)
