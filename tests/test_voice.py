import asyncio
from contextlib import contextmanager
from io import BytesIO
import json
import socket
import sqlite3
import struct
import wave

import httpx
import pytest
import uvicorn

from studymate.agent import voice_cache, voice_input
from studymate.agent.config import load_config
from studymate.agent.http_service import create_app, subscribe
from studymate.agent.runtime import Agent
from studymate.agent.service_cli import StudyMateServer
from studymate.agent.service_store import ServiceStore
from studymate.agent.service_types import ServiceSettings
from studymate.agent.storage import Store
from test_hardware_actions import NOW, TOKEN, action_api, main_board, trigger_short_rest

QUIET_GUARD = [0] * 10


def wav_fixture(samples):
    output = BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((2, 2, 16_000, 0, "NONE", "not compressed"))
        wav.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return output.getvalue()


@pytest.mark.parametrize("rate", [None, 3.0])
def test_build_offline_cache_http_and_incremental(tmp_path, monkeypatch, rate):
    database = tmp_path / "omnivoice.db"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE voice_profiles(id TEXT, name TEXT, seed INT)")
        db.executemany("INSERT INTO voice_profiles VALUES(?,?,?)", [
            ("1", "Fixture", 5), ("2", "Demo Voice", 7),
        ])
    requests = []

    def respond(request):
        if request.method == "GET":
            assert request.url.path == "/v1/audio/voices"
            return httpx.Response(200, json={"voices": [
                {"name": "Fixture", "type": "profile", "voice_id": "1"},
                {"name": "Demo Voice", "type": "profile", "voice_id": "2"},
            ]})
        assert request.url.path == "/v1/audio/speech"
        payload = json.loads(request.content)
        text = payload.pop("input")
        is_selftest = text in dict(voice_cache.SELFTEST_PHRASES)
        if rate is not None and not is_selftest:
            assert payload.pop("duration") == round(min(8.0, max(1.0, len(text.split()) / rate)), 2)
        assert payload == {"voice": "2" if is_selftest else "1", "model": "omnivoice",
                           "language": "en", "response_format": "wav", "num_step": 16}
        requests.append(text)
        return httpx.Response(200, content=wav_fixture([100, -100] * (400 + len(text))))

    def convert_fixture(data):
        with wave.open(BytesIO(data), "rb") as wav:
            return wav.readframes(wav.getnframes())

    monkeypatch.setattr(voice_cache, "convert_wav", convert_fixture)

    @contextmanager
    def backend():
        with httpx.Client(transport=httpx.MockTransport(respond), base_url="http://127.0.0.1") as client:
            yield voice_cache.VoiceStudio(client, tmp_path)

    settings = ServiceSettings(voice_name="Fixture", voice_dialogue_steps=5,
                               voice_voicestudio_words_per_second=rate)
    cache = voice_cache.VoiceCache(settings.voice_name, tmp_path, words_per_second=rate)
    first = voice_cache.build(settings, cache=cache, backend=backend)
    reminder_count = len(voice_cache.phrases(settings))
    assert len(first) == len(requests) == 18 + len(voice_cache.BUDDY_MODE_PHRASES)
    assert all(clip["duration_s"] > 0 and not clip["reused"] for clip in first)
    assert {clip["synthesis"]["num_step"] for clip in first} == {16}
    assert all(cache.read(clip["text"]) for clip in first[:reminder_count])
    different_rate = voice_cache.VoiceCache(settings.voice_name, tmp_path, words_per_second=2.0)
    assert different_rate.read(first[0]["text"]) is None
    legacy = cache.manifest()
    legacy["clips"][first[0]["text_sha256"]]["synthesis"].pop("num_step")
    assert cache.read(first[0]["text"], legacy) is not None
    test_cache = voice_cache.VoiceCache("Demo Voice", tmp_path / "selftest")
    assert all(test_cache.read(clip["text"]) for clip in first[reminder_count:reminder_count + 2])
    assert all(clip["reused"] for clip in voice_cache.build(settings, cache=cache, backend=backend))
    assert len(requests) == len(first)

    settings.action_map["wrapup"].voice = "A new wrap-up reminder."
    assert sum(not clip["reused"] for clip in voice_cache.build(settings, cache=cache, backend=backend)) == 1
    assert requests[len(first):] == ["A new wrap-up reminder."]

    with sqlite3.connect(database) as db:
        db.execute("UPDATE voice_profiles SET seed=6 WHERE id='1'")
    changed = voice_cache.build(settings, cache=cache, backend=backend)
    assert all(not clip["reused"] for clip in changed[:reminder_count])
    assert all(clip["reused"] for clip in changed[reminder_count:reminder_count + 2])
    assert all(not clip["reused"] for clip in changed[reminder_count + 2:])
    assert len(requests) == len(first) * 2 - 1
    with pytest.raises(ValueError, match="available: Fixture"):
        voice_cache.build(ServiceSettings(voice_name="unknown voice"),
                          cache=voice_cache.VoiceCache("unknown voice", tmp_path), backend=backend)


@pytest.mark.parametrize(("pcm", "error"), [
    (bytes(16), "silent"), (struct.pack("<hhhh", 0, 32767, 0, 0), "clipped"),
    (bytes(voice_cache.MAX_BYTES + 4), "9 seconds"),
])
def test_reject_unusable_cache_audio(pcm, error):
    with pytest.raises(ValueError, match=error):
        voice_cache.validate_pcm(pcm)


@pytest.mark.parametrize(("transcript", "expected"), [
    ("YES! Let's do it.", ("accept", ["yes", "let's do it"])),
    ("Oh yes, I know.", ("accept", ["yes"])),
    ("He said yes to that.", ("unknown", [])),
    ("Just think twice, maybe later tonight.", ("wait", ["later", "maybe later"])),
    ("Oh that sounds good to me right now.", ("accept", ["sounds good"])),
    ("Oh that sounds good to me indeed right now.", ("unknown", [])),
    ("Could you HOLD ON?", ("wait", ["hold on"])),
    ("The kettle's hot already.", ("unknown", [])),
    ("Yep, not yet.", ("unknown", ["yep", "not yet"])),
    ("Nonetheless, smoke might rise.", ("unknown", [])),
    ("Let’s do it!", ("accept", ["let's do it"])),
])
def test_fixed_intent_matches_complete_words_and_phrases(transcript, expected):
    settings = ServiceSettings()
    assert voice_input.match_intent(
        voice_input.words(transcript), max_words=settings.voice_max_words,
        short_reply_max_words=settings.voice_single_word_max_words,
    ) == expected


class Audio:
    def __init__(self, frames=(), *, stay_open=False, history=()):
        self.script = frames
        self.history = history
        self.stay_open = stay_open
        self.entered = asyncio.Event()
        self.closed = asyncio.Event()
        self.count = 0

    def pre_roll(self):
        return tuple(struct.pack("<h", value) * voice_input.FRAME_SAMPLES for value in self.history)

    async def frames(self):
        self.entered.set()
        try:
            for value in self.script:
                self.count += 1
                yield struct.pack("<h", value) * voice_input.FRAME_SAMPLES
            if self.stay_open:
                await asyncio.Event().wait()
        finally:
            self.closed.set()


class Vad:
    def is_speech(self, pcm, rate):
        assert rate == 16_000 and len(pcm) == 960
        return struct.unpack_from("<h", pcm)[0] != 0


class Recognizer:
    def __init__(self, transcript):
        self.transcript = transcript
        self.received = []

    def recognize(self, pcm):
        self.received.append(pcm)
        return self.transcript


def test_capture_ends_after_speech_and_700ms_silence(monkeypatch):
    async def run():
        source = Audio([0] * 10 + [1] * 2 + [0] * 23 + [1] + [0] * 40)
        capture = voice_input.Capture()
        pcm = await voice_input.collect(source, Vad(), capture, ambient_ms=300, ambient_speech_ms=200)
        assert source.closed.is_set() and capture.speech_ms == 90 and not capture.ambient
        assert source.count == 60
        assert len(pcm) == 54 * 960

        monkeypatch.setattr(voice_input, "WINDOW_S", 0.02)
        source = Audio(stay_open=True)
        capture = voice_input.Capture()
        assert await voice_input.collect(source, Vad(), capture, ambient_ms=300, ambient_speech_ms=200) == b""
        assert capture.speech_ms == 0 and not capture.ambient
        assert source.closed.is_set()
    asyncio.run(run())


@pytest.mark.parametrize(("transcript", "answer", "speech_key", "voiced_frames"), [
    ("Yes, sounds good.", "accept", "accept", 1),
    ("Later, not now.", "wait", "wait", 133),
    ("This is the privacy fixture.", None, "unknown", 1),
    ("Yeah, maybe later.", None, "unknown", 1),
    ("Oh that sounds good to me indeed right now.", None, "unknown", 1),
    ("Sure.", None, "unknown", 134),
    ("", None, None, 17),
    (None, None, None, 0),
])
def test_live_window_waits_for_all_receipts_records_intent_but_not_transcript(
    main_board, monkeypatch, transcript, answer, speech_key, voiced_frames,
):
    spoken = []
    raw = struct.pack("<hhhh", -1000, 1000, -1000, 1000)

    def clip(_, text):
        spoken.append(text)
        return None if text == "Would you like a short break?" else raw

    async def configure(self):
        self.source = Audio(QUIET_GUARD + [1] * voiced_frames)
        self.recognizer = Recognizer(transcript)
        self.vad = Vad()

    monkeypatch.setattr(voice_input.Voice, "prepare", configure)
    monkeypatch.setattr(voice_input.Voice, "permission", lambda _: "authorized")
    monkeypatch.setattr(voice_cache.VoiceCache, "read", clip)

    async def run():
        async with action_api(main_board, mode="live", voice=True, voice_input="mac") as (client, service, clock, _):
            with service.store.live_stream(True) as existing:
                decision = await trigger_short_rest(client, service, clock)
                assert decision.actions[-1].result == "skipped"
                assert decision.actions[-1].error == "voice_cache_missing"
                assert decision.delivered_outputs == ["display", "gesture", "sound"]
                assert [item.model_dump() for item in decision.suppressed_outputs] == [
                    {"kind": "voice", "reason": "voice_cache_missing"},
                ]
                assert not service.voice.source.entered.is_set()
                assert [post[1] for post in main_board.posts] == ["display", "gesture", "sound"]
                clock[0] += 300
                await asyncio.wait_for(service.voice.task, 2)
                assert main_board.posts[3][1:3] == ("display", {"lines": ["Short break?", "Listening..."], "hold_s": 20})
                events = [event for event in service.store.events_after(0) if event.kind == "voice_window"]
                assert [event.data["phase"] for event in events] == ["started", "ended"] + (
                    ["result"] if speech_key else []
                )
                assert events[1].data["speech_detected"] == bool(voiced_frames)
                assert events[1].data["reason"] == ("answered" if answer else "unknown" if speech_key else "silence")
                assert "error" not in events[1].data
                tokens = voice_input.words(transcript) if transcript is not None else None
                word_count = len(tokens) if tokens is not None else None
                assert events[1].data["word_count"] == word_count
                assert events[1].data["speech_ms"] == voiced_frames * 30
                assert len({event.data["window_id"] for event in events}) == 1
                assert all(event.data["decision_id"] == decision.decision_id for event in events)
                assert all("transcript" not in event.data for event in events)
                with service.store.live_stream(True) as new_client:
                    assert new_client == {}
                row = (await client.get(f"/decisions/{decision.decision_id}")).json()
                assert row["feedback"] == answer
                assert row["feedback_source"] == ("voice" if answer else None)
                assert row["feedback_word_count"] == (word_count if answer else None)
                assert row["feedback_speech_ms"] == (voiced_frames * 30 if answer else None)
                if answer:
                    metrics = service.db.execute("SELECT word_count,speech_ms FROM feedback").fetchone()
                    assert tuple(metrics) == (word_count, voiced_frames * 30)
                    payload = service.db.execute("SELECT payload FROM events WHERE type='FeedbackRecorded'").fetchone()[0]
                    assert json.loads(payload)["word_count"] == word_count
                    assert json.loads(payload)["speech_ms"] == voiced_frames * 30
                    assert transcript not in payload
                if speech_key:
                    assert existing == {events[-1].seq: transcript}
                    assert events[-1].data["intent"] == (answer or "unknown")
                    expected_keywords = [] if voiced_frames == 134 else voice_input.match_intent(
                        tokens, max_words=8, short_reply_max_words=4,
                    )[1]
                    assert events[-1].data["keywords"] == expected_keywords
                    assert events[-1].data["recognition_ms"] >= 0
                    assert spoken == ["Would you like a short break?", voice_cache.REPLIES[speech_key]]
                    assert main_board.posts[-1][1] == "audio"
                    if answer:
                        assert main_board.posts[-2][2]["lines"] == ["OK" if answer == "accept" else "Later"]
                else:
                    assert existing == {}
                    assert bool(service.voice.recognizer.received) == bool(voiced_frames)
                    assert len(main_board.posts) == 4
    asyncio.run(run())


def test_panel_feedback_stops_window_and_no_manual_or_baseline_window(main_board, monkeypatch):
    monkeypatch.setattr(voice_input, "PAUSE_S", 0.005)

    async def configure(self):
        self.source = Audio(QUIET_GUARD + [1], stay_open=True)
        self.recognizer = Recognizer("yes")
        self.vad = Vad()

    monkeypatch.setattr(voice_input.Voice, "prepare", configure)
    monkeypatch.setattr(voice_input.Voice, "permission", lambda _: "authorized")

    async def run():
        async with action_api(main_board, mode="live", voice_input="mac") as (client, service, clock, _):
            assert (await client.post("/dashboard/actions/test", json={"target": "all"})).is_success
            assert service.voice.task is None
            decision = await trigger_short_rest(client, service, clock)
            await asyncio.wait_for(service.voice.source.entered.wait(), 2)
            response = await client.post("/feedback", json={"response": "wait", "decision_id": decision.decision_id})
            assert response.is_success
            await asyncio.wait_for(service.voice.source.closed.wait(), 1)
            await asyncio.wait_for(service.voice.task, 1)
            assert not service.voice.recognizer.received
            assert service.decision(decision.decision_id).feedback_source == "panel"
            voice_events = [event.data for event in service.store.events_after(0) if event.kind == "voice_window"]
            assert [data["phase"] for data in voice_events] == ["started", "ended"]
            assert voice_events[1]["reason"] == "panel" and "error" not in voice_events[1]

        async with action_api(main_board, mode="baseline", voice_input="mac") as (client, service, clock, _):
            decision = await trigger_short_rest(client, service, clock)
            assert not decision.emitted
            assert service.voice.task is None
    asyncio.run(run())


def test_missing_dependencies_reported_and_old_feedback_migrates(main_board, tmp_path, monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "sherpa_onnx", None)
    monkeypatch.setattr(voice_input, "microphone_permission", lambda: "not_determined")

    async def run():
        async with action_api(main_board, mode="live", voice_input="mac") as (client, service, _, _):
            await service.voice.loader
            health = (await client.get("/health")).json()["voice"]
            assert health["input"] == "mac" and not health["recognition_model_ready"]
            assert health["input_reason"] == (
                "missing_voice_dependencies" if sys.platform == "darwin" else "unsupported_platform"
            )
    asyncio.run(run())

    path = tmp_path / "old.sqlite3"
    with Store(path) as old:
        session_id = old.session_command("start", 1000, {"goal_minutes": 10}, "real")
        Agent(old, load_config()).tick(1000)
        old.db.execute("INSERT INTO feedback(feedback_id,session_id,ts_ms,response) VALUES('prior',?,2000,'state')",
                       (session_id,))
        old.db.execute("ALTER TABLE feedback DROP COLUMN source")
        old.db.execute("ALTER TABLE feedback DROP COLUMN word_count")
        old.db.execute("ALTER TABLE feedback DROP COLUMN speech_ms")
        old.db.execute("PRAGMA user_version=1")
    with Store(path) as migrated:
        row = migrated.db.execute("SELECT source,word_count,speech_ms FROM feedback WHERE feedback_id='prior'").fetchone()
        assert tuple(row) == ("panel", None, None)


@pytest.mark.parametrize(("mode", "enabled", "fail"), [
    ("live", "none", False), ("live", "mac", True),
])
def test_receiving_no_output_or_disabling_input_leaves_no_window(main_board, monkeypatch, mode, enabled, fail):
    async def configure(self):
        self.source = Audio(stay_open=True)
        self.recognizer = Recognizer("okay")
        self.vad = Vad()

    monkeypatch.setattr(voice_input.Voice, "prepare", configure)
    monkeypatch.setattr(voice_input.Voice, "permission", lambda _: "authorized")
    if fail:
        main_board.overrides.update({kind: "error" for kind in ("display", "gesture", "sound")})

    async def run():
        async with action_api(main_board, mode=mode, voice_input=enabled) as (client, service, clock, _):
            decision = await trigger_short_rest(client, service, clock)
            assert decision.emitted != fail
            assert service.voice.task is None
    asyncio.run(run())


def test_sse_transcript_is_only_serialized_for_current_subscribers(main_board):
    async def run():
        async with action_api(main_board) as (_, service, _, _):
            start = service.store.latest_event_seq()
            live = subscribe(service, start)
            # Advance the generator and keep it open before producing a voice result.
            service.store.add_stream("voice_window", {"phase": "started"})
            assert "started" in await anext(live)
            seq = service.store.add_stream("voice_window", {"phase": "result", "intent": "unknown"})
            service.store.add_live_transcript(seq, "Live only fixture")
            assert "Live only fixture" in await anext(live)
            await live.aclose()
            replay = subscribe(service, seq - 1)
            raw = await anext(replay)
            assert "result" in raw and "transcript" not in raw and "Live only fixture" not in raw
            await replay.aclose()
    asyncio.run(run())


@pytest.mark.parametrize(("failure", "message"), [
    ("capture", "Microphone capture failed."),
    ("recognition", "Speech recognition failed."),
])
def test_voice_ended_reports_errors_without_persisting_diagnostics(main_board, monkeypatch, failure, message):
    class BrokenAudio(Audio):
        async def frames(self):
            async for frame in super().frames():
                yield frame
            raise OSError("private audio diagnostic")

    class BrokenRecognizer:
        def recognize(self, _):
            raise RuntimeError("private recognition diagnostic")

    async def configure(self):
        self.source = (BrokenAudio if failure == "capture" else Audio)(QUIET_GUARD + [1])
        self.recognizer = BrokenRecognizer()
        self.vad = Vad()

    monkeypatch.setattr(voice_input, "PAUSE_S", 0.005)
    monkeypatch.setattr(voice_input.Voice, "prepare", configure)
    monkeypatch.setattr(voice_input.Voice, "permission", lambda _: "authorized")

    async def run():
        async with action_api(main_board, mode="live", voice_input="mac") as (client, service, clock, _):
            decision = await trigger_short_rest(client, service, clock)
            await asyncio.wait_for(service.voice.task, 2)
            events = [event.data for event in service.store.events_after(0) if event.kind == "voice_window"]
            assert [data["phase"] for data in events] == ["started", "ended"]
            assert events[1]["reason"] == "error"
            assert events[1]["error"] == message
            assert events[1]["speech_detected"]
            assert service.decision(decision.decision_id).feedback is None
            assert "private" not in json.dumps(events)

    asyncio.run(run())


def test_panel_response_during_recognition_sets_panel_end_reason(main_board, monkeypatch):
    from threading import Event

    release = Event()

    async def configure(self):
        loop = asyncio.get_running_loop()
        recognizing = asyncio.Event()

        class DelayedRecognizer:
            def recognize(self, _):
                loop.call_soon_threadsafe(recognizing.set)
                release.wait(timeout=2)
                return "yes"

        self.recognizing = recognizing
        self.source = Audio(QUIET_GUARD + [1])
        self.recognizer = DelayedRecognizer()
        self.vad = Vad()

    monkeypatch.setattr(voice_input, "PAUSE_S", 0.005)
    monkeypatch.setattr(voice_input.Voice, "prepare", configure)
    monkeypatch.setattr(voice_input.Voice, "permission", lambda _: "authorized")

    async def run():
        async with action_api(main_board, mode="live", voice_input="mac") as (client, service, clock, _):
            decision = await trigger_short_rest(client, service, clock)
            try:
                await asyncio.wait_for(service.voice.recognizing.wait(), 1)
                assert service.voice.source.closed.is_set()
                response = await client.post("/feedback", json={"response": "wait", "decision_id": decision.decision_id})
                assert response.is_success
            finally:
                release.set()
            await asyncio.wait_for(service.voice.task, 2)
            events = [event.data for event in service.store.events_after(0) if event.kind == "voice_window"]
            assert [data["phase"] for data in events] == ["started", "ended"]
            assert events[1]["reason"] == "panel" and "error" not in events[1]
            final = service.decision(decision.decision_id)
            assert final.feedback == "wait" and final.feedback_source == "panel"

    asyncio.run(run())


@pytest.mark.parametrize(("settings", "history", "frames", "transcript", "reason"), [
    ({}, [0] + [1] * 9, [1] * 7 + [0] * 9 + [1], "yes", "ambient"),
    ({}, [0] + [1] * 9, [1] * 7 + [0] * 10, "yes", "silence"),
    ({}, [1] * 10, [1] * 7 + [0] * 10 + [1], "yes", "answered"),
    ({}, [1] * 8, [1], "yes", "answered"),
    ({}, [1] * 5 + [0] + [1] * 4, [1], "yes", "answered"),
    ({}, [1] * 10, [0] * 10 + [1], "yes", "answered"),
    ({}, QUIET_GUARD, [1] * 10, "yes", "answered"),
    ({}, QUIET_GUARD, [0] * 10, "yes", "silence"),
    ({"voice_ambient_speech_ms": 60}, [1, 1], [1], "yes", "ambient"),
    ({"voice_ambient_ms": 60}, [1] * 10, [1], "yes", "answered"),
    ({"voice_max_words": 2}, QUIET_GUARD, [1], "Yes sounds good.", "unknown"),
    ({"voice_single_word_max_words": 2}, QUIET_GUARD, [1], "Oh yes please.", "unknown"),
    ({"voice_max_speech_ms": 60}, QUIET_GUARD, [1, 0, 1, 0, 1], "yes", "unknown"),
])
def test_configured_voice_guardrails(main_board, monkeypatch, settings, history, frames, transcript, reason):
    async def configure(self):
        self.source = Audio(frames, history=history)
        self.recognizer = Recognizer(transcript)
        self.vad = Vad()

    monkeypatch.setattr(voice_input, "PAUSE_S", 0.005)
    monkeypatch.setattr(voice_cache.VoiceCache, "read", lambda *_: struct.pack("<hhhh", 90, -90, 90, -90))
    monkeypatch.setattr(voice_input.Voice, "prepare", configure)
    monkeypatch.setattr(voice_input.Voice, "permission", lambda _: "authorized")

    async def run():
        async with action_api(main_board, mode="live", voice=True, voice_input="mac", **settings) as (client, service, clock, _):
            decision = await trigger_short_rest(client, service, clock)
            await asyncio.wait_for(service.voice.task, 2)
            events = [event.data for event in service.store.events_after(0) if event.kind == "voice_window"]
            assert events[1]["reason"] == reason
            assert service.decision(decision.decision_id).feedback == ("accept" if reason == "answered" else None)
            if reason == "ambient":
                assert service.voice.recognizer.received == []
                assert [data["phase"] for data in events] == ["started", "ended"]
                assert events[1]["speech_ms"] >= settings.get("voice_ambient_speech_ms", 200)
                assert events[1]["word_count"] is None
                assert [post[1] for post in main_board.posts].count("audio") == 1

    asyncio.run(run())


def test_voice_window_ends_during_server_shutdown_and_resumes_once(main_board, tmp_path, monkeypatch):
    async def configure(self):
        self.source = Audio(stay_open=True)
        self.recognizer = Recognizer("yes")
        self.vad = Vad()

    monkeypatch.setattr(voice_input, "PAUSE_S", 0.005)
    monkeypatch.setattr(voice_input.Voice, "prepare", configure)
    monkeypatch.setattr(voice_input.Voice, "permission", lambda _: "authorized")

    async def run():
        path = tmp_path / "service.sqlite"
        clock = [NOW]
        with ServiceStore(path) as store:
            store.db.execute("UPDATE interaction_settings SET interaction_mode='buddy' WHERE id=1")
        settings = ServiceSettings(
            environment_source="device", personal_source="http", main_url=main_board.url,
            camera_url=None, main_action_token=TOKEN, voice_input="mac", decision_model_dir="missing",
        )
        app = create_app(path, settings=settings, mode="live", force_fake=True, clock=lambda: clock[0])
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            server = StudyMateServer(uvicorn.Config(app, log_level="critical", timeout_graceful_shutdown=0.2))
            serving = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(6):
                    while not server.started:
                        await asyncio.sleep(0.01)
                    service = app.state.service
                    async with httpx.AsyncClient(
                        base_url=f"http://127.0.0.1:{listener.getsockname()[1]}", trust_env=False,
                    ) as client:
                        await service.devices.read(client, service.devices.main, "status")
                        cursor = service.store.latest_event_seq()
                        decision = await trigger_short_rest(client, service, clock)
                        arrived = []
                        async with client.stream("GET", f"/events/stream?after={cursor}", timeout=None) as response:
                            response.raise_for_status()
                            async for line in response.aiter_lines():
                                if line.startswith("data: "):
                                    event = json.loads(line[6:])
                                    if event["kind"] == "voice_window":
                                        assert event["data"]["decision_id"] == decision.decision_id
                                        arrived.append(event)
                                        if event["data"]["phase"] == "started":
                                            server.should_exit = True
                        await serving
                    assert service.voice.source.closed.is_set()
            finally:
                server.should_exit = True
                await serving

        assert [event["data"]["phase"] for event in arrived] == ["started", "ended"]
        opened, ended = arrived
        assert ended["data"]["reason"] == "error"
        assert opened["data"]["window_id"] == ended["data"]["window_id"]
        restarted = create_app(path, settings=settings, mode="live", force_fake=True, clock=lambda: clock[0])
        async with restarted.router.lifespan_context(restarted):
            reopened = restarted.state.service
            replay = subscribe(reopened, opened["seq"])
            try:
                async with asyncio.timeout(1):
                    async for chunk in replay:
                        if "event: voice_window" in chunk:
                            assert reopened.store.epoch != ended["epoch"]
                            assert json.loads(chunk.split("data: ", 1)[1]) == {**ended, "epoch": reopened.store.epoch}
                            break
            finally:
                await replay.aclose()
            windows = [event for event in reopened.store.events_after(opened["seq"]) if event.kind == "voice_window"]
            assert [event.seq for event in windows] == [ended["seq"]]

    asyncio.run(run())


def test_restart_recovers_window_when_process_previously_did_not_settle(tmp_path):
    async def run():
        path = tmp_path / "interrupted.sqlite"
        with ServiceStore(path) as store:
            session = store.session_command("start", NOW, {"goal_minutes": 10}, "real")
            Agent(store, load_config()).tick(NOW)
            opened = store.add_stream("voice_window", {
                "phase": "started", "window_id": "fixture", "decision_id": "fixture", "started_ms": NOW,
            }, session_id=session)
        app = create_app(path, settings=ServiceSettings(personal_source="disabled"), force_fake=True)
        for _ in range(2):
            async with app.router.lifespan_context(app):
                pending = [event.data for event in app.state.service.store.events_after(opened)
                           if event.kind == "voice_window"]
                assert len(pending) == 1
                assert pending[0]["phase"] == "ended" and pending[0]["window_id"] == "fixture"
                assert pending[0]["reason"] == "error" and pending[0]["speech_ms"] is None

    asyncio.run(run())


def test_sigterm_closes_idle_sse_without_waiting_for_the_grace_timeout(tmp_path):
    import signal
    import subprocess
    import sys
    import time

    config = tmp_path / "service.toml"
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    config.write_text(f"port={port}\nshutdown_grace_seconds=2\npersonal_source='disabled'\n")
    args = [
        sys.executable, "-c", "from studymate.agent.cli import main; raise SystemExit(main())",
        "--db", str(tmp_path / "service.sqlite"), "serve", "--fake", "--no-perception",
        "--service-config", str(config),
    ]
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=0.3) as client:
                deadline = time.monotonic() + 8
                while True:
                    try:
                        client.get("/health").raise_for_status()
                        break
                    except httpx.TransportError:
                        if process.poll() is not None or time.monotonic() >= deadline:
                            raise
                        time.sleep(0.03)
                with client.stream("GET", "/events/stream?after=latest", timeout=3) as stream:
                    stream.raise_for_status()
                    begin = time.monotonic()
                    process.send_signal(signal.SIGTERM)
                    list(stream.iter_lines())
                    _, stderr = process.communicate(timeout=4)
                    elapsed = time.monotonic() - begin
            assert process.returncode in (0, -signal.SIGTERM)
            assert elapsed < 2
            assert "Exception in ASGI" not in stderr
            assert "timeout graceful shutdown" not in stderr
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


@pytest.mark.parametrize("transcripts", [
    ["Okay, sure.", "Not now, later."],
    ["Okay, sure.", "Words unrelated to the test."],
])
def test_manual_selftest_reuses_board_and_microphone_path_without_feedback(main_board, monkeypatch, transcripts):
    levels = struct.pack("<h", 20) * voice_input.FRAME_SAMPLES
    spoken = struct.pack("<h", 900) * voice_input.FRAME_SAMPLES
    monitor = {"opened": 0}

    class AcousticFixture:
        def pre_roll(self):
            return [levels] * len(QUIET_GUARD)

        async def frames(self):
            monitor["opened"] += 1
            attempt = monitor["opened"]
            assert len(main_board.audio_payloads) == attempt - 1
            yield levels
            while len(main_board.audio_payloads) < attempt:
                await asyncio.sleep(0.001)
            for frame in [spoken] * 10 + [levels] * 24:
                yield frame

    class FixtureVAD:
        def is_speech(self, pcm, rate):
            return struct.unpack_from("<h", pcm)[0] > 200

    class FixtureASR:
        def recognize(self, _):
            return transcripts[monitor["opened"] - 1]

    async def configure(self):
        self.source = AcousticFixture()
        self.recognizer = FixtureASR()
        self.vad = FixtureVAD()

    raw = struct.pack("<hhhh", 1000, -1000, 1000, -1000)
    names = []

    def read(cache, text):
        names.append((cache.name, text))
        return raw if cache.name == "Demo Voice" else None

    monkeypatch.setattr(voice_input.Voice, "prepare", configure)
    monkeypatch.setattr(voice_input.Voice, "permission", lambda _: "authorized")
    monkeypatch.setattr(voice_cache.VoiceCache, "read", read)

    async def run():
        async with action_api(main_board, voice_input="mac") as (client, service, _, _):
            await service.voice.loader
            response = await client.post("/voice/selftest", json={"volume": 0.15})
            assert response.status_code == 200
            report = response.json()
            assert report["passed"] == transcripts[1].startswith("Not")
            assert [row["expected"] for row in report["clips"]] == ["accept", "wait"]
            assert report["clips"][1]["intent"] == ("wait" if report["passed"] else "unknown")
            for row, transcript in zip(report["clips"], transcripts, strict=True):
                assert row["word_count"] == len(voice_input.words(transcript))
                assert row["speech_ms"] == 300 and row["after_playback_ms"] >= 0
                assert row["peak_pcm16"] == 900 and row["rms_dbfs"] < 0 and row["snr_db"] > 0
                assert "transcript" not in row
            assert names == [("Demo Voice", text) for text, _ in voice_cache.SELFTEST_PHRASES]
            assert main_board.audio_payloads == [struct.pack("<hhhh", 150, -150, 150, -150)] * 2
            assert service.db.execute("SELECT count(*) FROM feedback").fetchone()[0] == 0
            assert not [event for event in service.store.events_after(0) if event.kind == "voice_window"]
            assert service.voice.task is None

    asyncio.run(run())


def test_selftest_requires_both_cache_entries_and_an_idle_service(main_board, monkeypatch):
    async def configure(self):
        self.source = Audio(stay_open=True)
        self.recognizer = Recognizer("yes")
        self.vad = Vad()

    raw = struct.pack("<hhhh", 1000, -1000, 1000, -1000)
    monkeypatch.setattr(voice_input.Voice, "prepare", configure)
    monkeypatch.setattr(voice_input.Voice, "permission", lambda _: "authorized")
    monkeypatch.setattr(voice_cache.VoiceCache, "read", lambda _, text: raw if text == "okay, sure" else None)

    async def run():
        async with action_api(main_board, voice_input="mac") as (client, service, _, _):
            await service.voice.loader
            missing = await client.post("/voice/selftest", json={})
            assert missing.status_code == 409 and "sm voice build" in missing.json()["detail"]
            await client.post("/sessions/start", json={"goal_minutes": 10})
            busy = await client.post("/voice/selftest", json={})
            assert busy.status_code == 409 and "idle service" in busy.json()["detail"]
            assert main_board.audio_payloads == []
            assert not service.voice.source.entered.is_set()

    asyncio.run(run())
