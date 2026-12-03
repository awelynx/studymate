import asyncio
from types import SimpleNamespace

import httpx
import pytest

from studymate.agent.adapter_store import labels_from_store
from studymate.agent.exploration import QUESTION, SPACING_MS, eligible
from studymate.agent.fast_decisions import hard_rule
from studymate.agent.http_service import create_app
from studymate.agent.policy import Decision
from studymate.agent.service_types import ServiceSettings
from studymate.agent.voice_input import Voice

from test_service import Clock, person

UNCERTAIN = dict(silent=0.50, short_rest=0.375, ventilate=0.125, wrapup=0.0, selfcheck=0.0)
DIAGNOSTICS = dict(hard_rule=None, model_action="silent", probabilities=UNCERTAIN)


def test_eligibility():
    pause = {"state": "pause", "interaction_mode": "buddy", "last_suggestion_ms": 0}
    assert eligible(pause, SPACING_MS, "silent", DIAGNOSTICS, 0.126, used=False, live=True)
    for threshold, at_ms, used, live in (
        (0.125, SPACING_MS, False, True), (0.126, SPACING_MS - 1, False, True),
        (0.126, SPACING_MS, True, True), (0.126, SPACING_MS, False, False),
        (None, SPACING_MS, False, True),
    ):
        assert not eligible(pause, at_ms, "silent", DIAGNOSTICS, threshold, used=used, live=live)
    for update in (
        {"state": "engaged"}, {"interaction_mode": "focus"}, {"config_profile": "demo"},
        {"pause_suggested": True}, {"conversation_active": True},
    ):
        assert not eligible(pause | update, SPACING_MS, "silent", DIAGNOSTICS, 0.126, used=False, live=True)
    for diagnostics in ({"model_action": "selfcheck"}, {"hard_rule": "session_limit"}):
        assert not eligible(pause, SPACING_MS, "silent", DIAGNOSTICS | diagnostics, 0.126, used=False, live=True)
    assert not eligible(pause, SPACING_MS, "selfcheck", DIAGNOSTICS, 0.126, used=False, live=True)


@pytest.mark.parametrize("answer", ["no", "short_rest", "ventilate"])
def test_live_exploration_feedback_and_restart(tmp_path, monkeypatch, answer):
    clock = Clock()
    db = tmp_path / "exploration.sqlite3"
    settings = ServiceSettings(
        personal_source="http", environment_source="http", main_url=None, camera_url=None,
        exploration_margin_threshold=0.13,
    )
    assert QUESTION in (group.voice for group in settings.action_map.values())
    assert "exploration" not in ServiceSettings(config_profile="demo", exploration_margin_threshold=0.13).action_map
    assert "exploration" not in ServiceSettings().action_map

    def mock_decisions(service):
        def evaluate(snapshot, at_ms, candidate=None, **kwargs):
            rule = hard_rule(snapshot, at_ms, service.config)
            return Decision("silent", None, None, "Fixture", rule), DIAGNOSTICS | {
                "backend": "xgboost", "model_version": "mvp", "hard_rule": rule,
                "model_action": None if rule else "silent",
            }
        monkeypatch.setattr(service.decision_engine, "evaluate", evaluate)

    def pause(service):
        start = clock.now
        for offset in (1, 10_001, 20_001, 30_001, 40_001):
            clock.now = start + offset
            assert service.ingest([person(clock.now, "natural_pause")])[0].status == "accepted"
            service.step(clock.now, poll_sources=False)

    async def run():
        app = create_app(db, settings=settings, mode="live", force_fake=True, clock=clock)
        async with app.router.lifespan_context(app):
            service = app.state.service
            mock_decisions(service)
            service.set_interaction_mode("buddy", source="panel")
            sid = service.session("start").session_id
            pause(service)
            (question,) = [item for item in service.decisions(sid) if item.action == "exploration"]
            assert question.emitted and question.exploration.question == QUESTION
            assert question.exploration.options == ["short_rest", "ventilate", "no"]
            assert service.snapshot().exploration_count == service.agent.memory.session.emitted == 1
            assert service.agent.memory.session.last_live_ms == question.ts_ms
            voice_acknowledgments = []

            async def collect(_, *_args):
                voice_acknowledgments.append(True)

            monkeypatch.setattr(Voice, "respond", collect)
            await service.voice.respond(question.decision_id, "exploration", "accept")
            assert voice_acknowledgments == []

        app = create_app(db, settings=settings, mode="live", force_fake=True, clock=clock)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            service = app.state.service
            mock_decisions(service)
            assert service.snapshot().exploration_count == 1
            clock.now += SPACING_MS
            pause(service)
            assert [item.decision_id for item in service.decisions(sid) if item.action == "exploration"] == [
                question.decision_id,
            ]
            endpoint = f"/decisions/{question.decision_id}/exploration-answer"
            defaults = SimpleNamespace(env_defaults={"co2_ppm": 600, "co2_slope_10m": 0})
            if answer == "no":
                no = (await client.post(endpoint, json={"answer": answer})).raise_for_status().json()
                assert no["exploration"]["response"] == "no"
                clock.now += 1
                service.step(clock.now, poll_sources=False)
                assert service.agent.memory.session.rejected == 1
                service.session("stop")
            else:
                service.feedback("accept", decision_id=question.decision_id, correct_state=None, source="voice")
                detail = service.decision(question.decision_id)
                assert detail.feedback_source == "voice" and detail.exploration.response == "yes"
                assert detail.exploration.choice is None
                service.session("stop")
                (weak,), _ = labels_from_store(service.store, defaults, service.config, clock.now + 10)
                assert (weak.target, weak.strength, weak.ts_ms) == ("non_silent", 1, question.ts_ms)
                upgraded = (await client.post(endpoint, json={"answer": answer})).raise_for_status().json()
                assert upgraded["exploration"]["choice"] == answer and upgraded["feedback_source"] == "voice"
            (label,), channels = labels_from_store(service.store, defaults, service.config, clock.now + 10)
            assert (label.target, label.strength) == (answer if answer != "no" else "silent", 1)
            assert channels == {}
            assert (await client.post(endpoint, json={"answer": answer})).status_code == 409
            events = [event for event in service.store.events_after(0) if event.kind == "exploration"]
            expected = ["asked", "answered"] if answer == "no" else ["asked", "needs_choice", "answered"]
            assert [event.data["phase"] for event in events] == expected
            assert service.recalculate(sid).exploration_count == 1

    asyncio.run(run())
