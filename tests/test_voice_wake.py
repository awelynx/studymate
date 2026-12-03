import asyncio
from contextlib import asynccontextmanager
from importlib.metadata import PackageNotFoundError, version
import struct
from types import SimpleNamespace

import pytest

from studymate.agent import voice_dialogue, voice_wake
from studymate.agent.board_audio import FRAME_MS, WAKE_QUEUE_FRAMES
from studymate.agent.voice_wake_detector import BUFFER_MS, Match, Probe, SpeechProbes, WakeDetector, matched_word
from test_voice_dialogue import QUIET_FRAME, SPOKEN_FRAME, VAD, dialogue_api, main_board

KEYWORD = struct.pack("<h", 11) * 480
LEADING_QUESTION = struct.pack("<h", 1200) * 480


class Microphone:
    def __init__(self):
        self.input = asyncio.Queue()
        self.entered = asyncio.Queue()
        self.opens = self.closes = 0

    async def frames(self):
        self.opens += 1
        self.entered.put_nowait(self.opens)
        try:
            while True:
                yield await self.input.get()
        finally:
            self.closes += 1

    def send(self, *frames):
        for item in frames:
            self.input.put_nowait(item)


async def wait_until(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(0.005)


@asynccontextmanager
async def wake_api(board, monkeypatch, *, tail=b"", replies=()):
    microphone = Microphone()
    outputs, detections = [], []
    monkeypatch.setattr(voice_dialogue, "MAX_TURNS", 1)
    async with dialogue_api(board, monkeypatch, replies=replies) as data:
        client, service, _, recognition, _, _, _ = data
        service.voice.source = microphone
        wake = service.wake

        class Detector:
            def __init__(self):
                self.probes = self

            def push(self, frame):
                detections.append(frame)
                return frame if frame == KEYWORD else None

            def match(self, frame):
                assert frame == KEYWORD
                return Match(tail, 120)

        async def performed(plan, pcm=None):
            if pcm is not None:
                assert microphone.opens == microphone.closes
            outputs.append((plan, pcm))
            return True

        async def reply_to_board(*args, **kwargs):
            assert microphone.opens == microphone.closes
            return True

        monkeypatch.setattr(wake, "detector", Detector)
        monkeypatch.setattr(wake, "vad", VAD)
        monkeypatch.setattr(wake, "perform", performed)
        monkeypatch.setattr(service.voice_dialogue, "board", reply_to_board)
        yield client, service, microphone, outputs, detections, recognition


def test_wake_continues_one_breath_and_restores_runtime_switch(tmp_path, main_board, monkeypatch):
    async def run():
        monkeypatch.chdir(tmp_path)
        async with wake_api(main_board, monkeypatch, tail=LEADING_QUESTION, replies=["A question"]) as data:
            client, service, microphone, outputs, detections, recognition = data
            assert (await client.get("/health")).json()["voice"]["wake"] == {
                "enabled": False, "state": "paused", "reason": "disabled", "phrase": "hey minion", "today_count": 0,
            }
            assert (await client.post("/voice/wake", json={"enabled": True})).json()["enabled"]
            assert await asyncio.wait_for(microphone.entered.get(), 2) == 1
            assert (await client.get("/health")).json()["voice"]["wake"]["state"] == "listening"
            microphone.send(KEYWORD)
            await wait_until(lambda: service.voice_dialogue.current is not None)
            turn = (await client.get("/voice/turn")).json()
            assert turn["trigger"] == "wake"
            assert (await client.post("/voice/wake", json={"enabled": False})).json()["reason"] == "disabled"
            assert service.settings.voice_wake == "none"
            task = service.voice_dialogue.active
            microphone.send(*([SPOKEN_FRAME] * 10), *([QUIET_FRAME] * 24))
            await asyncio.wait_for(task, 3)
            assert recognition.inputs[0].startswith(LEADING_QUESTION + SPOKEN_FRAME)
            assert KEYWORD not in recognition.inputs[0]
            assert len(detections) == 1 and microphone.opens == 1
            assert outputs and all(plan.params["lines"][-1] == "Listening..." and pcm is None for plan, pcm in outputs)
            events = service.store.events_after(0)
            detected = [event.data for event in events if event.kind == "voice_wake"]
            assert len(detected) == 1
            assert detected[0]["voice_turn_id"] == turn["voice_turn_id"]
            assert detected[0]["today_count"] == 1 and "audio" not in detected[0] and "text" not in detected[0]
            assert (await client.get("/health")).json()["voice"]["wake"]["today_count"] == 1
            wake_started = detected[0]["phrase_ended_ms"]
            phases = [event for event in events if event.kind == "voice_turn"]
            assert wake_started == phases[0].ts_ms - 120
            assert all(event.data["timings"]["started_ms"] == wake_started for event in phases)
            history = (await client.get("/chat/history")).json()
            reply = next(event["data"] for event in history if event["kind"] == "chat_end")
            assert reply["trigger"] == "wake" and reply["timings"]["started_ms"] == wake_started
            assert not list(tmp_path.iterdir())

    asyncio.run(run())


def test_wake_chime_closes_mic_then_four_second_silence_ends_without_reply(main_board, monkeypatch):
    assert voice_wake.SPEECH_WAIT_SECONDS == 4
    monkeypatch.setattr(voice_wake, "SPEECH_WAIT_SECONDS", 0.05)

    async def run():
        async with wake_api(main_board, monkeypatch) as (client, service, microphone, outputs, detections, recognition):
            await client.post("/voice/wake", json={"enabled": True})
            await asyncio.wait_for(microphone.entered.get(), 2)
            microphone.send(KEYWORD, *([QUIET_FRAME] * 10))
            assert await asyncio.wait_for(microphone.entered.get(), 2) == 2
            task = service.voice_dialogue.active
            await asyncio.wait_for(task, 2)
            tones = [(plan, pcm) for plan, pcm in outputs if pcm is not None]
            assert len(tones) == 1
            assert len(tones[0][1]) / 64 == 150
            assert tones[0][0].params["volume"] == service.settings.chime_volume
            assert recognition.inputs == [] and detections == [KEYWORD]
            end = [event.data for event in service.store.events_after(0) if event.kind == "voice_turn"][-1]
            assert end["phase"] == "ended" and end["reason"] == "silence" and end["chat_turn_id"] is None
            assert end["timings"]["wake_chime_finished_ms"] >= end["timings"]["wake_chime_started_ms"]
            assert (await client.get("/chat/history")).json() == []
            assert (await client.get("/health")).json()["voice"]["wake"]["reason"] == "cooldown"

    asyncio.run(run())


def test_wake_does_not_probe_during_capture_playback_or_cooldown(main_board, monkeypatch):
    async def run():
        async with wake_api(main_board, monkeypatch) as (client, service, microphone, _, detections, _):
            await client.post("/voice/wake", json={"enabled": True})
            await asyncio.wait_for(microphone.entered.get(), 2)
            service.actions.active_groups = 1
            microphone.send(KEYWORD)
            await wait_until(lambda: microphone.closes == 1)
            assert service.wake.health().reason == "playback_active" and not detections
            response = await client.post("/voice/wake", json={"enabled": True})
            assert response.status_code == 200
            assert response.json() == (await client.get("/health")).json()["voice"]["wake"]
            service.actions.active_groups = 0
            service.wake.dialogue_finished()
            assert service.wake.health().reason == "cooldown"
            await asyncio.sleep(0.06)
            assert microphone.opens == 1
            service.wake.cooldown_until = 0
            hold = asyncio.create_task(asyncio.Event().wait())
            try:
                service.voice.task = hold
                assert service.wake.health().reason == "voice_window_active"  # selftest
                service.voice.decision_id = "reminder"
                assert service.wake.health().reason == "voice_window_active"
                await asyncio.sleep(0.06)
                assert microphone.opens == 1
                service.voice.task = service.voice.decision_id = None
                await asyncio.wait_for(microphone.entered.get(), 2)
                started = await client.post("/voice/turn/start")
                assert started.is_success and service.wake.health().reason == "dialogue_active"
                microphone.send(KEYWORD)
                await wait_until(lambda: microphone.closes == 2)
                assert not detections
                await client.post("/voice/turn/stop", json=started.json())
                await asyncio.wait_for(service.voice_dialogue.active, 2)
            finally:
                hold.cancel()
                await asyncio.gather(hold, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize(("missing", "code"), [
    ("recognizer", "wake_unavailable"), ("source", "voice_input_unavailable"),
])
def test_wake_rejects_enabling_without_input_and_can_disable(main_board, monkeypatch, missing, code):
    async def run():
        async with dialogue_api(main_board, monkeypatch, replies=[]) as (client, service, *_):
            setattr(service.voice, missing, None)
            response = await client.post("/voice/wake", json={"enabled": True})
            assert response.status_code == 409 and response.json() == {"detail": {"code": code}}
            assert not service.wake.enabled
            response = await client.post("/voice/wake", json={"enabled": False})
            assert response.status_code == 200 and response.json()["reason"] == "disabled"
            assert response.json() == (await client.get("/health")).json()["voice"]["wake"]

    asyncio.run(run())


def test_detector_limits_preroll_and_keeps_only_audio_after_token_end():
    assert BUFFER_MS + FRAME_MS * WAKE_QUEUE_FRAMES == 3000
    result = SimpleNamespace(tokens=[" So", " hey", " Min", "ion", " what"],
                             timestamps=[0, .10, .20, .4, .6], durations=[.10, .10, .1, .2, .1])
    probe = Probe(KEYWORD * 20 + LEADING_QUESTION * 10, False)
    detector = WakeDetector(SimpleNamespace(decode=lambda _: result), VAD(), "hey minion", names={"minion"})
    hit = detector.match(probe)
    assert hit.tail == LEADING_QUESTION * 10 and hit.phrase_end_ago_ms == 300


def test_greeting_and_name_are_adjacent_and_within_four_words():
    names = {"minion", "minion's"}
    phrase = ("hey", "minion")
    for greeting in ("hey", "hi", "hay", "a", "okay"):
        assert matched_word(["so", "listen", greeting, "minion's", "start"], phrase, names) == 3
    for text in ("one two three hey minion", "hey dear minion", "hi minnie", "okay mini", "minion hey"):
        assert matched_word(text.split(), phrase, names) is None
    assert matched_word("please listen now".split(), ("listen", "now"), names) == 2


def test_idle_vad_schedules_no_transcription_and_long_speech_cannot_restart_mid_sentence():
    probes = SpeechProbes(VAD())
    assert not any(probes.push(QUIET_FRAME) for _ in range(200))
    assert any(probes.push(SPOKEN_FRAME) for _ in range(40))
    for _ in range(200):
        probes.push(SPOKEN_FRAME)
    assert not any(probes.push(SPOKEN_FRAME) for _ in range(100))
    assert not any(probes.push(QUIET_FRAME) for _ in range(10))
    assert any(probes.push(SPOKEN_FRAME) for _ in range(40))


def test_voice_extra_loads_native_parakeet_runtime():
    try:
        version("sherpa-onnx")
    except PackageNotFoundError:
        pytest.skip("voice extra not installed")
    import sherpa_onnx

    assert callable(sherpa_onnx.OfflineRecognizer.from_transducer)
