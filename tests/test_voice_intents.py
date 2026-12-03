import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from studymate.agent.service_types import ServiceSettings
from studymate.agent.voice_commands import IntentState, TEMPLATES
from studymate.agent.voice_intents import EXAMPLES, IntentClassifier, duration_and_topic, normalized
from test_hardware_actions import action_api, main_board


def test_intent_corpora_and_templates_are_disjoint():
    heldout = json.loads(Path(__file__).with_name("data").joinpath("voice-intent-holdout.json").read_text())
    assert EXAMPLES.keys() == heldout.keys()
    seeds = {normalized(text) for values in EXAMPLES.values() for text in values}
    cases = [normalized(text) for values in heldout.values() for text in values]
    assert len(cases) == len(set(cases)) and seeds.isdisjoint(cases)
    for intent, samples in heldout.items():
        assert len(samples) >= (20 if intent == "none" else 10)
        assert 15 <= len(EXAMPLES[intent]) <= 30
        if intent != "none":
            assert len(set(TEMPLATES[intent])) >= 3


@pytest.mark.parametrize(("text", "expected"), [
    ("Let's study Signals for twenty-five minutes.", (25, "Signals")),
    ("I want to do some signals for half an hour", (30, "signals")),
    ("Can we start? Twenty minutes", (20, None)),
    ("START a 45 minute session", (45, None)),
    ("Let's study for an hour", (60, None)),
    ("Study linear algebra for an hour and ten minutes", (70, "linear algebra")),
    ("I'd like to review Python for a quarter of an hour", (15, "Python")),
    ("Let's study circuits", (None, "circuits")),
    ("Forty five, please.", (45, None)),
])
def test_slots_come_from_the_transcript(text, expected):
    assert duration_and_topic(text, awaiting=True) == expected


def test_high_similarity_bypasses_fallback_and_ambiguity_uses_json():
    async def run():
        calls = []

        def respond(request):
            calls.append(json.loads(request.content))
            return httpx.Response(200, json={"message": {"content": '{"intent":"resume","duration_minutes":null}'}})

        classifier = IntentClassifier(ServiceSettings(), transport=httpx.MockTransport(respond))
        classifier.neighbors = SimpleNamespace(score=lambda _: [(0.9, "start_session"), (0.5, "none")])
        assert await classifier.classify("Time to study.") == ("start_session", "embedding")
        assert not calls
        classifier.neighbors.score = lambda _: [(0.8, "pause"), (0.77, "resume")]
        assert await classifier.classify("Start up again.") == ("resume", "ollama")
        assert calls[0]["format"] == "json" and calls[0]["think"] is False and calls[0]["stream"] is False

    asyncio.run(run())


def test_commands_store_topic_use_real_stats_and_confirm_outliers(main_board):
    async def run():
        async with action_api(main_board) as (_, service, clock, _):
            commands = service.voice_commands
            state = IntentState()
            assert commands.apply("start_session", "Let's study Signals", state) == "How long would you like to study?"
            assert "twenty-five minutes on Signals" in (await commands.reply("Twenty-five", state)).lower().replace("signals", "Signals")
            assert service.today()[-1]["note"] == "Signals" and service.today()[-1]["goal_minutes"] == 25
            assert state.cue == (["Focus", "25:00"], "happy", True)
            assert commands.apply("start_session", "Start a ten minute session.", state) == "A study session is already running."
            assert commands.apply("resume", "Continue", state) == "I couldn't resume the study session."
            clock[0] += 31 * 60_000
            assert "paused" in commands.apply("pause", "Hold the timer", state)
            clock[0] += 60_000
            assert "resumed" in commands.apply("resume", "I'm back", state)
            clock[0] += 21 * 60_000
            assert commands.apply("today_stats", "How much today?", state) == (
                "Fifty-two minutes in one session. Your longest stretch was thirty-one minutes.")
            assert "Fifty-two minutes of focus" in commands.apply("stop_session", "Let's wrap up.", state)
            assert state.cue == (["52 min focus", "Saved"], "happy", False)
            assert not service.session_id
            assert commands.apply("stop_session", "I'm done.", state) == "There is no active study session."
            assert commands.apply("start_session", "Start a two minute session.", state) == "Did you mean two minutes?"
            assert not service.session_id
            assert commands.apply("mode_buddy", "", state) == "Buddy mode is on. I'm here if you need me."
            assert service.interaction_mode == "buddy"
            assert commands.apply("mode_focus", "", state) == "Focus mode is on. I'll keep quiet."
            assert service.interaction_mode == "focus"
            assert commands.apply("yesterday_summary", "What was I working on?", state) == "I don't have anything from yesterday."

    asyncio.run(run())


@pytest.mark.parametrize(("new_ppm", "offset_ms", "fires"), [
    (799, 1000, True), (900, 1000, True), (901, 1000, False), (780, 900_001, False),
])
def test_air_recovery_is_linked_and_only_dispatched_once(main_board, monkeypatch, new_ppm, offset_ms, fires):
    async def run():
        async with action_api(main_board, mode="live", voice=True) as (client, service, clock, _):
            session_id = (await client.post("/sessions/start")).raise_for_status().json()["session_id"]
            service.db.execute("INSERT INTO decisions(decision_id,session_id,ts_ms,mode,candidate,action,variant,"
                               "config_version,snapshot,reason) VALUES('ventilation',?,?,'live','paused','suggest_break','ventilate',?,"
                               "'{\"co2_ppm\":1200}','fixture')", (session_id, clock[0], service.config.version))
            service.db.execute("INSERT INTO outputs(output_id,ts_ms,channel) VALUES('ventilation',?,'main_board')", (clock[0],))
            commands = service.voice_commands
            assert commands.apply("accept", "Sure", IntentState()) == "Thanks. I'll let you know when the air is fresh."
            monkeypatch.setattr(service.devices, "environment_available", lambda _: True)
            async def synthesize(text):
                assert text == "Air's fresh again. Ready to get back to it?"
                return b"\x01\x00" * 200
            monkeypatch.setattr(service.voice_dialogue, "synthesize", synthesize)
            clock[0] += offset_ms
            service.agent.memory.reading = {"status": "valid", "co2_ppm": new_ppm, "ts_ms": clock[0]}
            service.check_air_recovery(clock[0])
            await asyncio.gather(*service.actions.tasks)
            service.check_air_recovery(clock[0])
            assert not service.actions.tasks
            records = service.decision("ventilation").actions
            if fires:
                assert [r.kind for r in records] == ["display", "voice"]
                assert all(r.result == "ok" and r.decision_id == "ventilation" for r in records)
                assert records[0].detail == f"CO2 {(new_ppm+5)//10*10} ppm\nFresh air"
            else:
                assert not records

    asyncio.run(run())
