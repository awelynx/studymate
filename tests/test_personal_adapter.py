import asyncio
from contextlib import aclosing
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from studymate.agent.adapter_store import labels_from_store
from studymate.agent.cli import main
from studymate.agent.config import load_config
from studymate.agent.decision_model import ACTIONS, Prediction, load_decision_model
from studymate.agent.fast_decisions import DecisionEngine, adapter_point, map_features
from studymate.agent.http_service import create_app, subscribe
from studymate.agent.personal_adapter import DAY_MS, Label, Replay, adjusted_margins, rejection_reasons
from studymate.agent.service_store import ServiceStore
from studymate.agent.service_types import ServiceSettings
from studymate.agent.storage import encode

NOW = 1_796_163_706_115
SNAPSHOT = {
    "state": "pause", "person_ts_ms": NOW, "state_since_ms": NOW - 60_000,
    "last_rejected_ms": None, "rejections": 0, "last_suggestion_ms": None, "suggestions_for_mode": 0,
    "environment_available": True, "co2_ppm": 1100, "co2_change_ppm": 125, "co2_high": True,
    "co2_rising": True, "goal_ms": 45 * 60_000, "habitual_ms": 45 * 60_000, "continuous_ms": 20 * 60_000,
    "profile_habitual_ms": 85 * 60_000, "engaged_ratio_10m": 0.7, "load": "normal",
    "energy_answered_ms": NOW, "recent_energy": "good", "historical_acceptance": [0, 0],
    "expression": "tired", "local_hour": 19, "interaction_mode": "focus",
}
DEFAULTS = {"co2_ppm": 600, "co2_slope_10m": 0}
MODEL_PATH = Path(__file__).resolve().parents[1] / "models" / "decision"


def add_session(store, name, *, origin="real", profile="standard", snapshot=None, response="wait", ts_ms=NOW):
    config = load_config()
    store.db.execute("INSERT OR IGNORE INTO profiles(version,configuration) VALUES(?,?)",
                     (config.version, config.payload))
    store.db.execute(
        "INSERT INTO sessions(session_id,started_ms,ended_ms,goal_minutes,data_origin,phase) VALUES(?,?,?,?,?,'stopped')",
        (name, ts_ms - 120_000, ts_ms + 1, 45, origin),
    )
    store.db.execute(
        "INSERT INTO session_metadata(session_id,mode,timezone,config_version,config_profile) VALUES(?,'live','UTC',?,?)",
        (name, config.version, profile),
    )
    store.db.execute(
        "INSERT INTO decisions(decision_id,session_id,ts_ms,mode,candidate,action,variant,config_version,snapshot,reason,"
        "interaction_mode) VALUES(?,?,?,'live','pause_check','suggest_break','ventilate',?,?,'test','focus')",
        (name, name, ts_ms, config.version, encode(SNAPSHOT | (snapshot or {}))),
    )
    store.db.execute("INSERT INTO outputs VALUES(?,?,'sse')", (name, ts_ms))
    if response:
        store.add_feedback(response, ts_ms, decision_id=name)


def add_probe(store, session, probe, ordinal, *, suitability="yes", captured=True, ts_ms=NOW):
    store.db.execute("INSERT INTO probes(probe_id,session_id,ordinal,status) VALUES(?,?,?,'prompted')",
                     (probe, session, ordinal))
    store.answer_probe(probe, ts_ms, energy="low", suitability=suitability,
                       adapter_snapshot=SNAPSHOT if captured else None)


def test_label_extraction_and_provenance():
    with ServiceStore(":memory:") as store:
        add_session(store, "accepted", response="accept")
        add_session(store, "waited")
        add_session(store, "ignored", response=None)
        add_session(store, "fake", origin="simulated")
        add_session(store, "mixed", snapshot={"contains_simulated_data": True})
        add_session(store, "replay", snapshot={"contains_replay_data": True})
        add_session(store, "demo", profile="demo")
        add_session(store, "demo-snapshot", snapshot={"config_profile": "demo"})
        add_session(store, "mixed-probe")
        add_probe(store, "accepted", "yes", 1)
        add_probe(store, "waited", "no", 1, suitability="no")
        add_probe(store, "ignored", "old", 1, captured=False)
        add_probe(store, "ignored", "stale", 2, captured=False, ts_ms=NOW + 21_000)
        add_probe(store, "demo", "demo-probe", 1)
        add_probe(store, "replay", "replay-probe", 1)
        add_probe(store, "mixed-probe", "simulated-probe", 1)
        store.db.execute("UPDATE adapter_probe_snapshots SET snapshot=? WHERE probe_id='simulated-probe'",
                         (encode(SNAPSHOT | {"contains_simulated_data": True}),))
        labels, channels = labels_from_store(store, SimpleNamespace(env_defaults=DEFAULTS), load_config(), NOW + 22_000)
        assert sorted(label.target for label in labels) == ["non_silent", "non_silent", "silent", "silent", "ventilate"]
        weak = next(label for label in labels if label.id == "probe:yes")
        assert {"early", "co2_rising", "tired", "evening", "focus", "energy_low"} <= set(weak.point.features)
        assert channels == {"sse": {"accepted": 1, "answered": 2, "acceptance_rate": 0.5}}


@pytest.fixture
def model():
    trained, reason = load_decision_model(MODEL_PATH)
    if reason == "xgboost_unavailable":
        pytest.skip("install the model extra to fit personal adapters")
    assert reason is None
    return trained


def test_fits_and_weak_label_weights(model):
    config = load_config()
    card, _ = map_features(SNAPSHOT, NOW, model.env_defaults)
    point = adapter_point(card, SNAPSHOT, NOW, config)
    buddy = adapter_point(card, SNAPSHOT | {"interaction_mode": "buddy"}, NOW, config)
    labels = [Label(str(i), NOW, point, "silent") for i in range(200)]
    labels.extend(Label(f"buddy:{i}", NOW, buddy, "ventilate") for i in range(200))
    labels.append(Label("weak", NOW - 14 * DAY_MS, point, "non_silent"))
    replay = Replay(model, labels, NOW)
    assert replay.weights[-1] == 0.25
    before = replay.probabilities(None)
    for fitted in (replay.fit_linear(), replay.fit_tree()):
        after = replay.probabilities(fitted)
        assert after[0, 0] > before[0, 0]
        assert replay.metrics(after)["log_loss"] < replay.metrics(before)["log_loss"]
        engine = DecisionEngine(config, model)
        _, audit = engine.evaluate(SNAPSHOT, NOW, adapter_version=("mvp+p1", fitted))
        assert set(audit["contributions"]) == set(ACTIONS)
        assert any(item["corrections"] for item in audit["contributions"].values())
        deltas = adjusted_margins(replay.margins, replay.features, fitted)[0] - replay.margins[0]
        for action, delta in zip(ACTIONS, deltas, strict=True):
            contribution = audit["contributions"][action]
            assert contribution["delta_pp"] == pytest.approx(100 * (
                audit["personalized_probabilities"][action] - audit["base_probabilities"][action]
            ))
            corrections = contribution["corrections"]
            assert all(item["action"] == action and item["delta_logit"] != 0 for item in corrections)
            assert sum(item["delta_logit"] for item in corrections) == pytest.approx(delta, abs=1e-6)
        if fitted.kind == "tree":
            assert any(term["context"] in ("focus", "buddy") for item in audit["contributions"].values()
                       for term in item["corrections"])
        changes = replay.changes(before, after) + replay.changes(after, before)
        negative_changes = [change for change in changes if change["delta_pp"] < 0]
        assert negative_changes
        assert all("−" in change["en"] and "−" in change["zh"] for change in negative_changes)
    assert replay.soft_targets[-1, 0] == 0
    assert replay.soft_targets[-1].sum() == pytest.approx(1)


def test_gate_rejects_either_regression():
    baseline = {"log_loss": 0.5, "false_interruptions": 2}
    assert not rejection_reasons(baseline, baseline)
    assert rejection_reasons(baseline, baseline | {"log_loss": 0.51}) == ["loss_increased"]
    assert rejection_reasons(baseline, {"log_loss": 0.4, "false_interruptions": 3}) == [
        "false_interruptions_increased",
    ]


def test_update_compare_rollback_and_restart(tmp_path, model):
    db_path = tmp_path / "adapter.sqlite3"
    settings = ServiceSettings(
        personal_source="http", environment_source="http", main_url=None, camera_url=None,
        decision_model_dir=str(MODEL_PATH),
    ).without_perception()
    now = NOW + 120_000

    async def run():
        app = create_app(db_path, settings=settings, force_fake=True, clock=lambda: now)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            service = app.state.service
            add_session(service.store, "training")
            service.profile.freeze("training", NOW, service.decision_history(NOW))
            assert await service.consolidate("training")
            versions = (await client.get("/decision-model/versions")).json()
            name = versions["current_version"]
            assert name == "mvp+p1"
            card = versions["versions"][-1]
            assert versions["current_ordinal"] == 1
            assert [entry["ordinal"] for entry in versions["versions"]] == [0, 1]
            assert card["new_labels"] == 1 and card["changes"][0]["zh"]
            assert card["parent_version"] == "mvp"
            assert versions["last_update"]["baseline"]["labels"] == 1
            compare = await client.get("/decisions/training/compare", params={"left": "mvp", "right": name})
            assert compare.status_code == 200, compare.text
            result = compare.json()
            assert result["left"]["base_probabilities"] == result["right"]["base_probabilities"]
            assert result["left"]["personalized_probabilities"] != result["right"]["personalized_probabilities"]
            assert (await client.get("/decisions/training/compare", params={
                "left": "mvp", "right": "nonexistent",
            })).status_code == 404
            _, diagnostics = service.decision_engine.evaluate(SNAPSHOT, NOW)
            assert diagnostics["model_version"] == name
            assert diagnostics["base_probabilities"] != diagnostics["personalized_probabilities"]
            service.db.execute("UPDATE decisions SET snapshot=? WHERE decision_id='training'",
                               (encode(SNAPSHOT | {"decision_diagnostics": diagnostics}),))
            detail = (await client.get("/decisions/training")).json()
            assert detail["model_version"] == name
            assert detail["probabilities"] == detail["personalized_probabilities"]
            assert detail["personalization"]["margin_changes"]
            assert detail["contributions"] == diagnostics["contributions"]
            old_diagnostics = {key: value for key, value in diagnostics.items() if key != "contributions"}
            service.db.execute("UPDATE decisions SET snapshot=? WHERE decision_id='training'",
                               (encode(SNAPSHOT | {"decision_diagnostics": old_diagnostics}),))
            assert (await client.get("/decisions/training")).json()["contributions"] == detail["contributions"]
            legacy = dict(card)
            legacy.pop("ordinal")
            legacy["changes"][0] |= {"delta_pp": -12.0, "en": "Change -12.0", "zh": "变化 -12.0"}
            service.db.execute("UPDATE adapter_versions SET document=? WHERE ordinal=1", (encode(legacy),))
            restored_card = (await client.get("/decision-model/versions")).json()["versions"][-1]
            assert restored_card["ordinal"] == 1
            assert restored_card["changes"][0]["en"] == "Change −12.0"
            assert restored_card["changes"][0]["zh"] == "变化 −12.0"
            assert restored_card["changes"][0]["delta_pp"] == -12.0
            assert (await client.post("/decision-model/rollback", json={"version": "mvp"})).json() == {
                "current_version": "mvp", "ordinal": 0,
            }
            health = (await client.get("/health")).json()
            assert health["decision_model_version"] == "mvp"
            assert not health["base_retrain_suggested"]
            assert isinstance(health["voice"], dict)
            versions = (await client.get("/decision-model/versions")).json()
            assert versions["current_ordinal"] == 0
            assert [entry["ordinal"] for entry in versions["versions"]] == [0, 1]
            cli = await client.post("/decision-model/rollback", json={"version": name, "source": "cli"})
            assert cli.json() == {"current_version": name, "ordinal": 1}
            add_session(service.store, "next", ts_ms=NOW + 1000)
            service.profile.freeze("next", NOW, service.decision_history(NOW))
            assert await service.consolidate("next")
            latest = (await client.get("/decision-model/versions")).json()
            assert latest["current_version"] == "mvp+p2" and latest["current_ordinal"] == 2
            assert [entry["ordinal"] for entry in latest["versions"]] == [0, 1, 2]
            events = [event for event in service.store.events_after(0) if event.kind == "decision_model_changed"]
            assert [event.data for event in events] == [
                {"version": name, "ordinal": 1, "reason": "update"},
                {"version": "mvp", "ordinal": 0, "reason": "rollback"},
                {"version": name, "ordinal": 1, "reason": "cli"},
                {"version": "mvp+p2", "ordinal": 2, "reason": "update"},
            ]
            async with aclosing(subscribe(service, events[2].seq - 1)) as stream:
                frame = await anext(stream)
            assert "\nevent: decision_model_changed\n" in frame
            assert json.loads(frame.split("\ndata: ", 1)[1])["data"] == events[2].data
            assert (await client.post("/decision-model/rollback", json={"version": name})).status_code == 200
        reopened = create_app(db_path, settings=settings, force_fake=True, clock=lambda: now)
        async with reopened.router.lifespan_context(reopened):
            service = reopened.state.service
            assert service.decision_engine.version == name
            assert service.adapters.version(name)[1].kind == card["kind"]

    asyncio.run(run())


def test_monitor_and_cli_without_board(tmp_path, model, monkeypatch, capsys):
    from studymate.agent.adapter_store import AdapterStore

    with ServiceStore(tmp_path / "state.sqlite3") as store:
        add_session(store, "recent")
        adapter_store = AdapterStore(store, DecisionEngine(load_config(), model))
        for attempt in range(5):
            if attempt:
                add_session(store, f"session{attempt}")
            with store.transaction():
                adapter_store.record(
                    "recent" if attempt == 0 else f"session{attempt}", NOW, "mvp",
                    SimpleNamespace(saturated=True), ({}, {}, None, None, []), {}, set(),
                )
            assert bool(adapter_store.monitor()) == (attempt == 4)
        assert adapter_store.monitor() == ["replay_loss_not_improved", "adapter_at_constraint"]

    class Client:
        def __init__(self, *, base_url, **kwargs):
            assert base_url == "http://127.0.0.1:18710"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def post(self, url, *, json):
            assert url == "/decision-model/rollback" and json == {"version": "mvp", "source": "cli"}
            return httpx.Response(200, json={"current_version": "mvp", "ordinal": 0},
                                  request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "Client", Client)
    assert main(["model", "rollback", "mvp", "--port", "18710"]) == 0
    assert "current_version" in capsys.readouterr().out


def test_compare_rule_stage(tmp_path, model, monkeypatch):
    settings = ServiceSettings(personal_source="http", environment_source="http", main_url=None, camera_url=None,
                               decision_model_dir=str(MODEL_PATH)).without_perception()
    probabilities = dict.fromkeys(ACTIONS, 0.0) | {"ventilate": 1.0}

    async def run():
        app = create_app(tmp_path / "compare.sqlite3", settings=settings, force_fake=True, clock=lambda: NOW + 2000)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            service = app.state.service
            monkeypatch.setattr(service.decision_engine.model, "predict", lambda card: Prediction("ventilate", probabilities, []))
            fixtures = (
                ("hard", {"person_ts_ms": None}, "person_stale", "silent", None),
                ("pause", {"pause_suggested": True}, "same_pause", "silent", probabilities),
                ("device", {"device_environment": True, "environment_available": False},
                 "environment_missing", "silent", probabilities),
                ("talk", {"conversation_active": True}, "conversation_active", "deferred", probabilities),
            )
            for name, snapshot, rule, action, expected in fixtures:
                add_session(service.store, name, snapshot=snapshot, response=None)
                compared = await client.get(f"/decisions/{name}/compare", params={"left": "mvp", "right": "mvp"})
                result = compared.raise_for_status().json()
                assert result["left"] == result["right"]
                assert result["left"]["rule"] == rule and result["left"]["action"] == action
                assert result["left"]["base_probabilities"] == result["left"]["personalized_probabilities"] == expected

    asyncio.run(run())
