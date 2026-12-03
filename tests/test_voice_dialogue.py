import asyncio
from collections import deque
from contextlib import asynccontextmanager, contextmanager
import json
import os
import socket
import struct
import sys

import httpx
import pytest

from studymate.agent import voice_dialogue, voice_input, voice_synth
from studymate.agent.model import ModelError
from studymate.agent.voice_cache import FILLERS, SESSION_ABSENT, SESSION_ACTIVE, SESSION_ENDED, SESSION_STARTED, VOICE_ERROR
from studymate.agent.voice_model import OllamaVoice, SYSTEM, limit_spoken_sentence, sentences, spoken_words
from test_hardware_actions import action_api, main_board

SPOKEN_FRAME = struct.pack("<h", 1000) * voice_input.FRAME_SAMPLES
QUIET_FRAME = bytes(len(SPOKEN_FRAME))
CLIP = struct.pack("<hhhh", 100, -100, 100, -100)


class Audio:
    def __init__(self, followups):
        self.followups = deque(followups)
        self.entered = asyncio.Queue()
        self.opened = self.closed = 0

    def pre_roll(self):
        return [SPOKEN_FRAME] * 10 if self.followups and self.followups[0] == "ambient" else []

    async def frames(self):
        self.opened += 1
        number = self.opened
        try:
            yield SPOKEN_FRAME if number == 1 or self.pre_roll() else QUIET_FRAME
            self.entered.put_nowait(number)
            if number == 1:
                await asyncio.Event().wait()
            elif self.followups:
                followup = self.followups.popleft()
                if followup:
                    frames = [SPOKEN_FRAME] * 7 if followup == "ambient" else (
                        [QUIET_FRAME] * 9 + [SPOKEN_FRAME] * 10 + [QUIET_FRAME] * 25
                    )
                    for pcm in frames:
                        yield pcm
        finally:
            self.closed += 1


class Recognizer:
    def __init__(self, results):
        self.results = deque(results)
        self.inputs = []

    def recognize(self, pcm):
        self.inputs.append(pcm)
        response = self.results.popleft()
        if isinstance(response, Exception):
            raise response
        return response


class VAD:
    def is_speech(self, frame, _):
        return frame == SPOKEN_FRAME


class Model:
    def __init__(self):
        self.calls = []
        self.chunks = ["First ", "sentence.", " Second sentence.", " A third sentence."]
        self.error = None
        self.started = asyncio.Event()
        self.closed = asyncio.Event()
        self.block = None

    async def tokens(self, context, user):
        self.calls.append((context, user))
        self.started.set()
        try:
            if self.error:
                raise self.error
            if self.block is not None:
                await self.block.wait()
            for chunk in self.chunks:
                yield chunk
        finally:
            self.closed.set()


class Synth:
    def __init__(self):
        self.calls = asyncio.Queue()
        self.ready = False
        self.failure = None
        self.overlong = set()

    async def start(self):
        if self.failure == "start":
            raise OSError("fake startup error")
        self.ready = True

    async def synthesize(self, text):
        self.calls.put_nowait(text)
        if self.failure == "synthesis":
            raise OSError("fake synthesis error")
        return None if text in self.overlong else CLIP

    async def close(self):
        self.ready = False


@asynccontextmanager
async def dialogue_api(board, monkeypatch, *, replies, followups=(), synth_failure=None):
    model, synth = Model(), Synth()
    synth.failure = synth_failure
    audio, recognition = Audio(followups), Recognizer(replies)
    outputs = []
    monkeypatch.setitem(voice_dialogue.VOICE_MODELS, "ollama", lambda _: model)
    monkeypatch.setattr(voice_dialogue, "VoiceSynth", lambda _: synth)
    async def classify(self, text):
        from studymate.agent.voice_intents import normalized
        return {"start a session for twenty minutes": "start_session", "start studying": "start_session",
                "im done": "stop_session", "stop the session": "stop_session"}.get(normalized(text), "none"), "fixture"

    monkeypatch.setattr("studymate.agent.voice_intents.IntentClassifier.classify", classify)

    async def prepare(self):
        self.source, self.recognizer, self.vad = audio, recognition, VAD()

    monkeypatch.setattr(voice_input.Voice, "prepare", prepare)
    monkeypatch.setattr(voice_input.Voice, "permission", lambda _: "authorized")

    async with action_api(board, voice_input="mac", voice_llm="ollama") as (client, service, clock, _):
        voice = service.voice_dialogue
        await voice.loader

        async def play(text, _, *, display=False):
            assert audio.opened == audio.closed, "must close the microphone before playback"
            outputs.append("Thinking..." if display else text)
            return True

        voice.board = play
        voice.cache.read = lambda _: CLIP
        yield client, service, audio, recognition, model, synth, outputs


async def press_and_release(client, audio):
    started = await client.post("/voice/turn/start")
    started.raise_for_status()
    voice_id = started.json()["voice_turn_id"]
    await asyncio.wait_for(audio.entered.get(), 1)
    stop = await client.post("/voice/turn/stop", json={"voice_turn_id": voice_id})
    assert stop.status_code == 200 and stop.json()["voice_turn_id"] == voice_id
    return voice_id


def stored_dialogue(service):
    return [tuple(row) for row in service.db.execute("SELECT user_message,reply,source,status FROM chat_turns ORDER BY turn_id")]


def test_ollama_ndjson_stream_and_provider_independent_sentence_boundary():
    async def run():
        def response(request):
            body = json.loads(request.content)
            assert request.url.path == "/api/chat"
            assert body["model"] == "test" and body["stream"] and not body["think"]
            assert body["messages"] == [
                {"role": "system", "content": SYSTEM + "\n\nFixture"},
                {"role": "user", "content": "Test question"},
            ]
            lines = [{"message": {"content": part}, "done": False} for part in (
                "The value is 3.", "5 minutes. Next sentence!", " Refuse this third sentence.",
            )]
            return httpx.Response(200, text="\n".join(json.dumps(line) for line in [*lines, {"done": True}]))

        model = OllamaVoice("http://localhost:11434", "test", transport=httpx.MockTransport(response))
        assert [line async for line in sentences(model, "Fixture", "Test question")] == [
            "The value is 3.5 minutes.", "Next sentence!",
        ]

    asyncio.run(run())


def test_ptt_streams_first_synthesis_before_filler_ends_and_stores_two_sentences(main_board, monkeypatch):
    async def run():
        async with dialogue_api(main_board, monkeypatch, replies=["What is seven plus eight?"]) as data:
            client, service, audio, recognition, model, synth, outputs = data
            voice = service.voice_dialogue
            play = voice.board
            filler_done = asyncio.Event()
            first_started = asyncio.Event()

            async def delayed(text, pcm, *, display=False):
                sent = await play(text, pcm, display=display)
                if text == FILLERS[0]:
                    first_started.set()
                    await filler_done.wait()
                return sent

            voice.board = delayed
            voice_id = await press_and_release(client, audio)
            job = voice.active
            await asyncio.wait_for(first_started.wait(), 1)
            assert await asyncio.wait_for(synth.calls.get(), 1) == "First sentence."
            assert outputs == ["Thinking...", FILLERS[0]]
            filler_done.set()
            await asyncio.wait_for(job, 1)
            assert outputs == ["Thinking...", FILLERS[0], "First sentence.", "Second sentence."]
            assert recognition.inputs[0] == SPOKEN_FRAME
            assert model.calls[0][1] == "What is seven plus eight?"
            phases = [event.data for event in service.store.events_after(0) if event.kind == "voice_turn"]
            assert [data["text"] for data in phases if data["phase"] == "transcribed"] == ["What is seven plus eight?"]
            assert [data["text"] for data in phases if data["phase"] == "playback_started"] == [
                "First sentence.", "Second sentence.",
            ]
            history = (await client.get("/chat/history")).json()
            reply = next(event["data"] for event in history if event["kind"] == "chat_end")
            assert reply["source"] == "voice" and reply["voice_turn_id"] == voice_id
            assert reply["trigger"] == "ptt" and reply["reason"] is None and reply["estimated_usd"] is None
            terminal = next(data for data in phases if data["voice_turn_id"] == voice_id and data["phase"] == "ended")
            assert reply["timings"] == terminal["timings"]
            assert len(model.calls[0][0]) <= 1500 and "Profile notes" in model.calls[0][0]
            assert stored_dialogue(service) == [
                ("What is seven plus eight?", "First sentence. Second sentence.", "voice", "completed"),
            ]
            history = (await client.get("/chat/history")).json()
            assert history[0]["data"]["source"] == "voice"
            events = [event.data for event in service.store.events_after(0) if event.kind == "voice_turn"]
            finished = next(event for event in events if event["voice_turn_id"] == voice_id and event["phase"] == "ended")
            assert len(finished["timings"]["synthesized_ms"]) == 2
            assert {"capture_ended_ms", "recognition_elapsed_ms", "filler_started_ms", "first_sentence_ms",
                    "playback_started_ms", "finished_ms"} <= finished["timings"].keys()
            assert "pcm" not in json.dumps(events)
            assert events[-1]["round"] == 2 and events[-1]["reason"] == "silence"

    asyncio.run(run())


@pytest.mark.parametrize(("message", "already_active", "expected", "active_after"), [
    ("Start a session for twenty minutes.", False, "Twenty minutes. Starting now. I'll keep quiet.", True),
    ("Start studying!", True, "A study session is already running.", True),
    ("I'm done.", True, "Nice work. Zero minutes of focus. I've saved today's notes.", False),
    ("Stop the session.", False, "There is no active study session.", False),
])
def test_fixed_voice_commands_bypass_model(main_board, monkeypatch, message, already_active, expected, active_after):
    async def run():
        async with dialogue_api(main_board, monkeypatch, replies=[message]) as data:
            client, service, audio, _, model, _, outputs = data
            if already_active:
                await client.post("/sessions/start", json={"goal_minutes": 18})
            await press_and_release(client, audio)
            await asyncio.wait_for(service.voice_dialogue.active, 1)
            assert " ".join(outputs) == expected
            assert not model.calls and bool(service.session_id) == active_after
            if message.startswith("Start a session"):
                assert service.db.execute("SELECT goal_minutes FROM sessions").fetchone()[0] == 20
            assert stored_dialogue(service)[0][1:] == (expected, "voice", "completed")

    asyncio.run(run())


def test_auto_followups_stop_after_four_and_keep_context(main_board, monkeypatch):
    async def run():
        async with dialogue_api(main_board, monkeypatch, replies=["Question"] * 4, followups=[True] * 5) as data:
            client, service, audio, recognition, model, _, outputs = data
            await press_and_release(client, audio)
            await asyncio.wait_for(service.voice_dialogue.active, 2)
            assert audio.opened == audio.closed == len(recognition.inputs) == len(model.calls) == 4
            assert "Previous exchange" in model.calls[-1][0]
            assert [text for text in outputs if text in FILLERS] == [*FILLERS, FILLERS[0]]
            assert len(stored_dialogue(service)) == 4
            window_starts = {event.data["voice_turn_id"]: event.ts_ms for event in service.store.events_after(0)
                             if event.kind == "voice_turn" and event.data["phase"] == "listening"}
            history = (await client.get("/chat/history")).json()
            replies = [entry["data"] for entry in history if entry["kind"] == "chat_end"]
            followups = [reply for reply in replies if reply["trigger"] == "followup"]
            assert len(followups) == 3
            assert all(reply["timings"]["started_ms"] == window_starts[reply["voice_turn_id"]] for reply in followups)

    asyncio.run(run())


@pytest.mark.parametrize("failure", ("recognition", "model", "synthesis", "playback", "long_first", "long_second", "empty"))
def test_voice_failures_and_truncation(main_board, monkeypatch, failure):
    async def run():
        response = RuntimeError("asr") if failure == "recognition" else "" if failure == "empty" else "A question"
        async with dialogue_api(main_board, monkeypatch, replies=[response]) as data:
            client, service, audio, _, model, synth, outputs = data
            if failure == "model":
                model.error = ModelError("ollama_unavailable")
            if failure == "synthesis":
                synth.failure = failure
            if failure.startswith("long_"):
                synth.overlong.add("First sentence." if failure == "long_first" else "Second sentence.")
            voice = service.voice_dialogue
            if failure == "playback":
                play = voice.board

                async def failing(text, pcm, *, display=False):
                    await play(text, pcm, display=display)
                    return text != "First sentence."

                voice.board = failing
            await press_and_release(client, audio)
            await asyncio.wait_for(voice.active, 2)
            if failure in ("empty", "long_second"):
                assert VOICE_ERROR not in outputs
            else:
                assert outputs[-1] == VOICE_ERROR
            if failure == "empty":
                assert outputs == [] and stored_dialogue(service) == []
            if failure == "long_second":
                assert stored_dialogue(service)[0][1] == "First sentence."
            if failure.startswith("long_"):
                assert any(event.kind == "voice_turn" and event.data["phase"] == "truncated"
                           for event in service.store.events_after(0))

    asyncio.run(run())


def test_ptt_interrupt_closes_model_and_waits_for_inflight_board_audio(main_board, monkeypatch):
    async def run():
        async with dialogue_api(main_board, monkeypatch, replies=["A question"]) as data:
            client, service, audio, _, model, _, outputs = data
            voice = service.voice_dialogue
            model.block = asyncio.Event()
            board_end = asyncio.Event()
            first_play = asyncio.Event()

            async def play(text, _, *, display=False):
                outputs.append(text)
                if text in FILLERS:
                    first_play.set()
                    await board_end.wait()
                return True

            voice.board = play
            await press_and_release(client, audio)
            await asyncio.wait_for(model.started.wait(), 1)
            await asyncio.wait_for(first_play.wait(), 1)
            first = voice.active
            replacement = await client.post("/voice/turn/start")
            replacement.raise_for_status()
            await asyncio.wait_for(model.closed.wait(), 1)
            assert audio.opened == 1
            await asyncio.wait_for(asyncio.gather(first, return_exceptions=True), 1)
            identifier = replacement.json()["voice_turn_id"]
            assert (await client.get("/voice/turn")).json()["voice_turn_id"] == identifier
            await client.post("/voice/turn/stop", json={"voice_turn_id": identifier})
            board_end.set()
            await asyncio.wait_for(voice.active, 1)
            assert audio.opened == 1 and "First sentence." not in outputs
            assert stored_dialogue(service) == [("A question", None, "voice", "cancelled")]

    asyncio.run(run())


def test_voice_studio_startup_failure_is_local_to_dialogue(main_board, monkeypatch):
    async def run():
        async with dialogue_api(main_board, monkeypatch, replies=[], synth_failure="start") as data:
            client, service, _, _, _, synth, _ = data
            status = (await client.get("/health")).json()
            assert status["voice"]["dialogue"]["reason"] == "voicestudio_unavailable"
            assert_code(await client.post("/voice/turn/start"), "voicestudio_unavailable")
            assert not synth.ready
            assert (await client.post("/sessions/start", json={})).status_code == 200

    asyncio.run(run())


def test_managed_synthesis_process_stops_and_releases_staging(tmp_path, monkeypatch):
    script = tmp_path / "backend.py"
    script.write_text("""
import json, os, signal, subprocess, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
open('child.pid', 'w').write(str(child.pid))
def stop(*_):
    child.wait(timeout=2)
    raise SystemExit()
signal.signal(signal.SIGTERM, stop)
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        payload = {'status': 'ready'} if self.path == '/startup/progress' else {
            'voices': [{'type': 'profile', 'name': 'Fixture', 'voice_id': '123'}]
        }
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)
    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        assert payload['num_step'] == 8 and payload['voice'] == '123'
        assert payload['duration'] == (1.0 if payload['input'] == 'All set.' else 2.0)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'wave')
HTTPServer(('127.0.0.1', int(os.environ['FIXTURE_PORT'])), Handler).serve_forever()
""")
    marker = tmp_path / "active"

    @contextmanager
    def stage():
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        marker.touch()
        try:
            yield [sys.executable, str(script)], tmp_path, {**os.environ, "FIXTURE_PORT": str(port)}, port
        finally:
            marker.unlink()

    monkeypatch.setattr(voice_synth, "voice_studio_environment", stage)
    monkeypatch.setattr(voice_synth, "convert_wav", lambda _: CLIP)

    async def run():
        from studymate.agent.service_types import ServiceSettings

        provider = voice_synth.VoiceSynth(ServiceSettings(voice_name="Fixture", voice_voicestudio_words_per_second=3.0))
        await provider.start()
        assert provider.ready and marker.exists()
        assert await provider.synthesize("Here are six words for you.") == CLIP
        parent = provider.process.pid
        child = int((tmp_path / "child.pid").read_text())
        await provider.close()
        assert not provider.ready and not marker.exists()
        for pid in (parent, child):
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)

    asyncio.run(run())


def test_board_pcm_timeout_accounts_for_playback_length(main_board):
    async def run():
        from studymate.agent.actions import Plan

        async with action_api(main_board) as (_, service, _, _):
            def respond(request):
                assert request.url.path == "/audio"
                timeout = request.extensions["timeout"]
                assert timeout["read"] == timeout["write"] == 11
                assert timeout["connect"] == 3
                return httpx.Response(200, json={
                    "id": "fixture", "kind": "audio", "result": "done", "written_bytes": len(request.content),
                })

            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as wire:
                pcm = CLIP * (64_000 * 8 // len(CLIP))
                assert await service.actions.send(
                    wire, "fixture", Plan("voice", {"text": "Fixture.", "volume": 0.02}, "Fixture."), voice_pcm=pcm,
                ) == ("ok", None, len(pcm))

    asyncio.run(run())


def test_ptt_reaches_safety_timeout_then_ambient_ends_followup(main_board, monkeypatch):
    monkeypatch.setattr(voice_dialogue, "PTT_SECONDS", 0.05)

    async def run():
        async with dialogue_api(main_board, monkeypatch, replies=["A question"], followups=["ambient"]) as data:
            client, service, audio, recognition, model, _, _ = data
            response = await client.post("/voice/turn/start")
            response.raise_for_status()
            await asyncio.wait_for(service.voice_dialogue.active, 1)
            assert recognition.inputs == [SPOKEN_FRAME]
            assert audio.opened == audio.closed == 2 and len(model.calls) == 1
            terminal = [event.data for event in service.store.events_after(0)
                        if event.kind == "voice_turn" and event.data["phase"] == "ended"]
            assert [data["reason"] for data in terminal] == [None, "ambient"]

    asyncio.run(run())


@pytest.mark.parametrize(("backend", "reason"), [
    ("none", "disabled"), ("ollama", "voice_input_unavailable"),
])
def test_voice_dialogue_requires_enabled_backend_and_capture(main_board, backend, reason):
    async def run():
        async with action_api(main_board, voice_llm=backend) as (client, service, _, _):
            if service.voice_dialogue.loader is not None:
                await service.voice_dialogue.loader
            health = (await client.get("/health")).json()["voice"]["dialogue"]
            assert not health["available"] and health["reason"] == reason
            code = "voice_dialogue_disabled" if reason == "disabled" else reason
            assert_code(await client.post("/voice/turn/start"), code)
            assert_code(await client.post("/voice/turn/stop"), "no_active_turn")
            assert (await client.get("/health")).is_success

    asyncio.run(run())


def assert_code(response, code):
    assert response.status_code == 409
    assert response.json() == {"detail": {"code": code}}


def test_voice_start_reports_microphone_permission_and_selftest(main_board, monkeypatch):
    async def run():
        async with dialogue_api(main_board, monkeypatch, replies=[]) as (client, service, *_):
            with monkeypatch.context() as denied:
                denied.setattr(service.voice, "permission", lambda: "denied")
                assert_code(await client.post("/voice/turn/start"), "microphone_permission_denied")
            service.voice.task = asyncio.create_task(asyncio.Event().wait())
            assert_code(await client.post("/voice/turn/start"), "selftest_active")
            assert (await client.get("/voice/turn")).json() is None

    asyncio.run(run())


def test_current_turn_matches_latest_event_and_tracks_followup(main_board, monkeypatch):
    async def run():
        async with dialogue_api(main_board, monkeypatch, replies=["A question"]) as (client, service, audio, *_):
            async def check_active():
                current = (await client.get("/voice/turn")).json()
                assert (await client.get("/health")).json()["voice"]["dialogue"]["active"] == current
                return current

            assert await check_active() is None
            followup = asyncio.Event()
            end_followup = asyncio.Event()

            async def record(capture):
                followup.set()
                await end_followup.wait()
                return b""

            service.voice.record = record
            voice = service.voice_dialogue
            # Hold the capture gate across the button press to distinguish
            # press time from the eventual start of recording.
            now = [100_000]
            service.store.clock = lambda: now[0]
            async with service.voice.audio_gate:
                started = await client.post("/voice/turn/start")
                identifier = started.json()["voice_turn_id"]
                assert (await check_active())["voice_turn_id"] == identifier
                now[0] = 100_250
            await asyncio.wait_for(audio.entered.get(), 1)
            active = await check_active()
            event = [event for event in service.store.events_after(0) if event.kind == "voice_turn"][-1]
            assert active == {
                "voice_turn_id": identifier, "chain_id": identifier, "round": 1, "trigger": "ptt",
                "phase": "listening", "phase_ts_ms": event.ts_ms, "followup_deadline_ms": None,
            }
            assert event.kind == "voice_turn" and event.data["phase"] == active["phase"]
            assert event.data["timings"]["started_ms"] == 100_000
            assert event.ts_ms == 100_250
            assert_code(await client.post("/voice/turn/stop", json={"voice_turn_id": "stale"}), "no_active_turn")
            assert (await client.post("/voice/turn/stop")).json() == {"voice_turn_id": identifier}
            assert_code(await client.post("/voice/turn/stop"), "no_active_turn")
            await asyncio.wait_for(followup.wait(), 1)
            active = await check_active()
            event = [event for event in service.store.events_after(0) if event.kind == "voice_turn"][-1]
            assert active["voice_turn_id"] != identifier
            assert active == {
                "voice_turn_id": event.data["voice_turn_id"], "chain_id": identifier, "round": 2,
                "trigger": "followup", "phase": "listening", "phase_ts_ms": event.ts_ms,
                "followup_deadline_ms": event.ts_ms + 6000,
            }
            assert event.data["timings"]["started_ms"] == event.ts_ms == 100_250
            assert_code(await client.post("/voice/turn/stop"), "no_active_turn")
            end_followup.set()
            await asyncio.wait_for(voice.active, 1)
            assert await check_active() is None
            history = (await client.get("/chat/history")).json()
            reply = next(entry["data"] for entry in history if entry["kind"] == "chat_end")
            assert reply["timings"]["started_ms"] == 100_000

    asyncio.run(run())


def test_text_and_voice_turns_exclude_each_other(main_board, monkeypatch):
    async def run():
        async with dialogue_api(main_board, monkeypatch, replies=[""]) as (client, service, audio, *_):
            entered = asyncio.Event()
            release_text = asyncio.Event()
            dialogue = service.chat.model.dialogue

            async def hold_text(prompt):
                entered.set()
                await release_text.wait()
                async for result in dialogue(prompt):
                    yield result

            monkeypatch.setattr(service.chat.model, "dialogue", hold_text)
            request = asyncio.create_task(client.post("/chat", json={"message": "Text first"}))
            await asyncio.wait_for(entered.wait(), 1)
            assert_code(await client.post("/voice/turn/start"), "chat_busy")
            cancelled = await client.post(f"/chat/turns/{service.chat.active}/cancel")
            assert cancelled.status_code == 200
            assert "chat_cancel" in (await asyncio.wait_for(request, 1)).text

            started = await client.post("/voice/turn/start")
            assert started.status_code == 200
            await asyncio.wait_for(audio.entered.get(), 1)
            assert_code(await client.post("/chat", json={"message": "Blocked by voice"}), "voice_busy")
            assert len(stored_dialogue(service)) == 1
            job = service.voice_dialogue.active
            assert (await client.post("/voice/turn/stop", json=started.json())).status_code == 200
            await asyncio.wait_for(job, 1)

            release_text.set()
            finished = await client.post("/chat", json={"message": "Text again"})
            assert finished.status_code == 200 and "chat_end" in finished.text

    asyncio.run(run())


def test_rapid_voice_replacement_settles_pending_turns(main_board, monkeypatch):
    async def run():
        async with dialogue_api(main_board, monkeypatch, replies=[]) as (client, service, audio, *_):
            identifiers = [(await client.post("/voice/turn/start")).json()["voice_turn_id"] for _ in range(3)]
            assert (await client.get("/voice/turn")).json()["voice_turn_id"] == identifiers[-1]
            assert (await client.post("/voice/turn/stop")).status_code == 200
            await asyncio.wait_for(service.voice_dialogue.active, 1)
            assert (await client.get("/voice/turn")).json() is None
            assert audio.opened == 0
            events = [event.data for event in service.store.events_after(0) if event.kind == "voice_turn"]
            phases = [[event["phase"] for event in events if event["voice_turn_id"] == identifier]
                      for identifier in identifiers]
            assert phases == [["started", "cancelled"], ["started", "cancelled"],
                              ["started", "listening", "captured", "ended"]]

    asyncio.run(run())


LONG_TAIL = " the current situation calls for an explanation with extra details about every single part of the plan."


@pytest.mark.parametrize(("sentence", "expected"), [
    ("This one is short.", "This one is short."),
    (" ".join(["word"] * 20) + ".", " ".join(["word"] * 20) + "."),
    ("You can make progress, start with one step, then explain why" + LONG_TAIL,
     "You can make progress, start with one step."),
    ("You can make progress because" + LONG_TAIL, "You can make progress."),
    ("I agree, given all" + LONG_TAIL, "I agree."),
    ("You can make real progress by choosing one small and useful task in the morning before you start your regular work, and it will help.", None),
    ("If you work faster than usual," + LONG_TAIL, None),
    (" ".join(["word"] * 21) + ".", None),
])
def test_word_limit_uses_latest_viable_boundary(sentence, expected):
    assert limit_spoken_sentence(sentence) == expected
    if expected is not None:
        assert len(spoken_words(expected)) <= 20


def test_word_limit_discards_unbreakable_sentence_and_speaks_only_safe_prefix(main_board, monkeypatch):
    async def run():
        async with dialogue_api(main_board, monkeypatch, replies=["A question"]) as data:
            client, service, audio, _, model, synth, outputs = data
            model.chunks = [
                "You can make progress because" + LONG_TAIL,
                " " + " ".join(["unbroken"] * 21) + ".",
            ]
            await press_and_release(client, audio)
            await asyncio.wait_for(service.voice_dialogue.active, 2)
            assert synth.calls.get_nowait() == "You can make progress."
            assert synth.calls.empty()
            assert outputs == ["Thinking...", FILLERS[0], "You can make progress."]
            assert stored_dialogue(service)[0][1] == "You can make progress."
            assert [event.data["phase"] for event in service.store.events_after(0)
                    if event.kind == "voice_turn"].count("truncated") == 2

    asyncio.run(run())


def test_unbreakable_first_sentence_uses_existing_failure_clip(main_board, monkeypatch):
    async def run():
        async with dialogue_api(main_board, monkeypatch, replies=["A question"]) as data:
            client, service, audio, _, model, synth, outputs = data
            model.chunks = [" ".join(["unbroken"] * 21) + ".", " This later sentence must not play."]
            await press_and_release(client, audio)
            await asyncio.wait_for(service.voice_dialogue.active, 2)
            assert synth.calls.empty()
            assert outputs == ["Thinking...", FILLERS[0], VOICE_ERROR]
            terminal = [event.data for event in service.store.events_after(0) if event.kind == "voice_turn"][-1]
            assert terminal["phase"] == "error" and terminal["reason"] == "no_playable_sentence"

    asyncio.run(run())
