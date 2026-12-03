import asyncio
import base64
from contextlib import asynccontextmanager
import json
import struct
from types import SimpleNamespace

import pytest
from websockets.asyncio.server import serve

from studymate.agent import voice_cache, voice_input, voice_realtime
from studymate.agent.service_types import ServiceSettings
from studymate.agent.voice_cloud import context_instructions, execute_tool
from studymate.agent.voice_realtime import MAX_REPLY_BYTES, SEGMENT_BYTES, RealtimeReply, response_cost
from test_hardware_actions import action_api, main_board
from test_voice_dialogue import Audio, SPOKEN_FRAME, VAD, stored_dialogue

RESPONSE_USAGE = {
    "input_tokens": 60, "output_tokens": 36,
    "input_token_details": {"audio_tokens": 10, "text_tokens": 50, "cached_tokens_details": {"text_tokens": 10}},
    "output_token_details": {"audio_tokens": 30, "text_tokens": 6},
}
TRANSCRIPT = "How long have I been studying?"
AUDIO = struct.pack("<hh", 300, -300) * 2400


class RealtimeFixture:
    def __init__(self):
        self.sockets = []
        self.events = []
        self.queue = asyncio.Queue()
        self.audio = AUDIO
        self.tools = {}
        self.received_tools = {}
        self.hold = None
        self.first_response = asyncio.Event()
        self.response_count = 0
        self.opened = asyncio.Event()
        self.ready = asyncio.Event()
        self.cancel_count = 0
        self.commit_count = 0
        self.early_transcript = False
        self.input_transcript = TRANSCRIPT
        self.verbatim = False
        self.text_inputs = []
        self.output_transcript = "You have studied for twelve minutes."
        self.transcript_delta = ""
        self.reply_audio_sent = False

    async def handler(self, socket):
        self.sockets.append(socket)
        self.opened.set()
        socket_number = self.sockets.index(socket)
        response_id = None
        text_mode = False

        async def send(kind, **fields):
            await socket.send(json.dumps({"type": kind, **fields}))

        async def done(status, output):
            await send("response.done", response={
                "id": response_id, "status": status, "output": output, "usage": RESPONSE_USAGE,
            })

        async def transcript():
            await send("conversation.item.input_audio_transcription.completed", item_id="user",
                       transcript=self.input_transcript, usage={"type": "duration", "seconds": 1.4})

        async for data in socket:
            event = json.loads(data)
            kind = event["type"]
            self.events.append((socket_number, event))
            self.queue.put_nowait(kind)
            if kind == "session.update":
                await self.ready.wait()
                await send("session.updated", session=event["session"])
            elif kind == "input_audio_buffer.commit":
                self.commit_count += 1
                await send("input_audio_buffer.committed", item_id="user")
                if self.early_transcript:
                    await transcript()
            elif kind == "response.create":
                self.response_count += 1
                response_id = f"response{self.response_count}"
                self.reply_audio_sent = False
                self.first_response.set()
                if self.hold and not self.hold.is_set():
                    continue
                await send("response.created", response={"id": response_id})
                if self.tools and not self.received_tools:
                    await done("completed", [
                        {"type": "function_call", "call_id": name, "name": name, "arguments": json.dumps(args)}
                        for name, args in self.tools.items()
                    ])
                    continue
                text = (self.output_transcript if not self.verbatim else
                        json.loads(event["response"]["instructions"].split("excluding the quotes: ", 1)[1]))
                self.reply_audio_sent = True
                for start in range(0, len(self.audio), SEGMENT_BYTES):
                    await send("response.output_audio.delta", response_id=response_id,
                               delta=base64.b64encode(self.audio[start:start + SEGMENT_BYTES]).decode())
                    if start == 0 and self.transcript_delta:
                        await send("response.output_audio_transcript.delta", delta=self.transcript_delta)
                await send("response.output_audio_transcript.done", transcript=text)
                if len(self.audio) > MAX_REPLY_BYTES:
                    continue
                await done("completed", [])
                if not text_mode and not self.early_transcript and not self.verbatim:
                    await transcript()
            elif kind == "conversation.item.create":
                item = event["item"]
                if item["type"] == "message":
                    text_mode = True
                    self.text_inputs.append(item)
                else:
                    self.received_tools[item["call_id"]] = json.loads(item["output"])
            elif kind == "response.cancel":
                self.cancel_count += 1
                if self.reply_audio_sent:
                    await send("response.output_audio_transcript.done", transcript=self.output_transcript)
                await done("cancelled", [])
                if not self.early_transcript:
                    await transcript()


@asynccontextmanager
async def mock_realtime(monkeypatch):
    fixture = RealtimeFixture()
    fixture.ready.set()
    async with serve(fixture.handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setattr(voice_realtime, "URL", f"ws://127.0.0.1:{port}")
        monkeypatch.setenv("OPENAI_API_KEY", "test-api-key")
        yield fixture


class CloudAudio(Audio):
    async def frames(self):
        if self.opened:
            async for frame in super().frames():
                yield frame
            return
        self.opened += 1
        try:
            for _ in range(8):
                yield SPOKEN_FRAME
            self.entered.put_nowait(1)
            await asyncio.Event().wait()
        finally:
            self.closed += 1


@asynccontextmanager
async def cloud_api(board, monkeypatch, *, input_mode="audio", transcript=TRANSCRIPT, **options):
    async def classify(*_):
        return "none", "fixture"

    monkeypatch.setattr("studymate.agent.voice_intents.IntentClassifier.classify", classify)
    options.setdefault("voice_intent_model_dir", "missing")
    audio, outputs = CloudAudio(()), []

    async def prepare(self):
        self.source, self.vad = audio, VAD()
        if input_mode == "text":
            self.recognizer = SimpleNamespace(recognize=lambda _: transcript)

    monkeypatch.setattr(voice_input.Voice, "prepare", prepare)
    monkeypatch.setattr(voice_input.Voice, "permission", lambda _: "authorized")
    async with action_api(board, voice_input="mac", voice_llm="openai_realtime", voice_realtime_input=input_mode,
                          **options) as (client, service, clock, _):
        dialogue = service.voice_dialogue
        await dialogue.loader

        async def play(text, pcm, *, display=False):
            assert audio.opened == audio.closed
            outputs.append(("display" if display else text, pcm))
            return True

        dialogue.board = play
        dialogue.cache.read = lambda _: AUDIO
        yield client, service, clock, audio, outputs


async def stop_after_capture(client, audio):
    response = await client.post("/voice/turn/start")
    assert response.is_success, response.text
    await asyncio.wait_for(audio.entered.get(), 1)
    assert (await client.post("/voice/turn/stop", json=response.json())).is_success
    return response.json()["voice_turn_id"]


def turns(service):
    return [item.data for item in service.store.events_after(0) if item.kind == "voice_turn"]


def test_realtime_manual_commit_five_tools_and_usage(main_board, monkeypatch, tmp_path):
    async def run():
        monkeypatch.chdir(tmp_path)
        async with mock_realtime(monkeypatch) as fake, cloud_api(main_board, monkeypatch) as data:
            client, service, _, audio, outputs = data
            service.profile.current = lambda _: ("v", [
                SimpleNamespace(text="Wants study breaks", status="active"),
                SimpleNamespace(text="PRIVATE RETIRED", status="retired"),
            ])
            fake.tools = {
                "get_state": {}, "get_today_sessions": {}, "get_profile": {},
                "start_study": {"goal_minutes": 20}, "end_study": {},
            }
            voice = service.voice_dialogue
            await asyncio.wait_for(voice.cloud.pool.ready.wait(), 2)
            configured = fake.events[0][1]["session"]
            assert set(tool["name"] for tool in configured["tools"]) == set(fake.tools)
            assert configured["audio"]["input"]["turn_detection"] is None
            assert configured["audio"]["input"]["transcription"]["model"] == "gpt-transcribe"
            assert configured["audio"]["output"]["voice"] == "marin"
            assert "Wants study breaks" not in configured["instructions"]

            response = await client.post("/voice/turn/start")
            await asyncio.wait_for(audio.entered.get(), 1)
            assert [event["type"] for _, event in fake.events] == ["session.update"]
            assert (await client.post("/voice/turn/stop", json=response.json())).is_success
            await asyncio.wait_for(voice.active, 5)
            assert fake.commit_count == 1  # Silent follow-up never goes to the provider.
            assert fake.received_tools["get_profile"] == {"notes": ["Wants study breaks"]}
            assert fake.received_tools["get_today_sessions"] == {"sessions": []}
            assert fake.received_tools["get_state"]["session_phase"] is None
            assert fake.received_tools["get_state"]["session_elapsed_minutes"] is None
            assert fake.received_tools["start_study"] == {"started": True, "goal_minutes": 20}
            assert fake.received_tools["end_study"] == {"ended": True}
            assert all(clip[0] != "display" for clip in outputs)
            assert stored_dialogue(service) == [(TRANSCRIPT, "You have studied for twelve minutes.", "voice", "completed")]
            terminal = next(event for event in turns(service) if event["phase"] == "ended")
            assert terminal["usage"]["responses"] == [RESPONSE_USAGE, RESPONSE_USAGE]
            assert terminal["estimated_usd"] == pytest.approx(
                response_cost(voice.cloud.model, RESPONSE_USAGE) * 2 + 1.4 * 0.0045 / 60,
            )
            assert voice.cloud.model == "gpt-realtime-2.1-mini"
            health = (await client.get("/health")).json()["voice"]["dialogue"]
            assert health["provider"] == "openai" and health["cloud_audio"] is True
            assert health["cloud_today_estimated_usd"] == terminal["estimated_usd"]
            history = (await client.get("/chat/history")).json()
            reply = next(event["data"] for event in history if event["kind"] == "chat_end")
            assert reply["voice_turn_id"] == terminal["voice_turn_id"] and reply["timings"] == terminal["timings"]
            assert reply["estimated_usd"] == terminal["estimated_usd"] and reply["trigger"] == "ptt"
            assert [event["text"] for event in turns(service) if event["phase"] == "transcribed"] == [TRANSCRIPT]
            assert not list(tmp_path.iterdir())

    asyncio.run(run())


@pytest.mark.parametrize("local_transcript", (TRANSCRIPT, ""))
def test_realtime_audio_uses_local_caption_when_cloud_returns_empty(main_board, monkeypatch, local_transcript):
    async def run():
        async with mock_realtime(monkeypatch) as fake, cloud_api(main_board, monkeypatch) as data:
            fake.input_transcript = ""
            client, service, _, audio, outputs = data
            captured = []

            def recognize(pcm):
                captured.append(pcm)
                return local_transcript

            service.voice.recognizer = SimpleNamespace(recognize=recognize)
            await stop_after_capture(client, audio)
            await asyncio.wait_for(service.voice_dialogue.active, 5)

            assert captured == [SPOKEN_FRAME * 8]
            assert fake.commit_count == 1
            assert fake.text_inputs == []
            assert len(outputs) == 1 and outputs[0][0] == fake.output_transcript and outputs[0][1]
            captions = [event for event in turns(service) if event["phase"] == "transcribed"]
            if local_transcript:
                assert [(event["text"], event["transcript_source"]) for event in captions] == [
                    (local_transcript, "local_fallback"),
                ]
                assert stored_dialogue(service) == [(local_transcript, fake.output_transcript, "voice", "completed")]
            else:
                assert captions == []
                assert stored_dialogue(service) == []

    asyncio.run(run())


@pytest.mark.parametrize("transcript", (TRANSCRIPT, ""))
def test_realtime_text_never_sends_pcm_or_cloud_transcription(main_board, monkeypatch, transcript):
    async def run():
        assert ServiceSettings().voice_realtime_input == "audio"
        async with mock_realtime(monkeypatch) as fake, cloud_api(
            main_board, monkeypatch, input_mode="text", transcript=transcript,
        ) as (client, service, _, audio, _):
            voice = service.voice_dialogue
            await asyncio.wait_for(voice.cloud.pool.ready.wait(), 2)
            identifier = await stop_after_capture(client, audio)
            await asyncio.wait_for(voice.active, 5)
            assert "transcription" not in fake.events[0][1]["session"]["audio"]["input"]
            assert not any(event["type"].startswith("input_audio_buffer.") for _, event in fake.events)
            assert fake.text_inputs == ([{"type": "message", "role": "user",
                                          "content": [{"type": "input_text", "text": transcript}]}]
                                        if transcript else [])
            assert fake.response_count == bool(transcript)
            health = (await client.get("/health")).json()["voice"]["dialogue"]
            assert health["provider"] == "openai" and health["cloud_audio"] is False
            terminal = next(e for e in turns(service) if e["voice_turn_id"] == identifier and e["phase"] == "ended")
            if transcript:
                assert terminal["usage"]["transcription"] is None
                assert terminal["estimated_usd"] == response_cost(voice.cloud.model, RESPONSE_USAGE)
                assert stored_dialogue(service)[0][0] == transcript
            else:
                assert terminal["reason"] == "silence" and stored_dialogue(service) == []

    asyncio.run(run())


def test_realtime_wait_for_connection_delayed_filler_and_overlength(main_board, monkeypatch):
    async def run():
        monkeypatch.setattr("studymate.agent.voice_cloud.FILLER_SECONDS", 0.02)
        async with mock_realtime(monkeypatch) as fake:
            fake.ready.clear()
            async with cloud_api(main_board, monkeypatch) as data:
                client, service, _, audio, outputs = data
                fake.audio = AUDIO * 91
                fake.transcript_delta = "First part. "
                fake.output_transcript = fake.transcript_delta + "Then the rest of the answer."
                fake.early_transcript = True
                # Delay audio while the first response waits for a function result.
                fake.tools = {"get_state": {}}
                execute = service.voice_dialogue.cloud.reply

                async def later(*args):
                    await asyncio.sleep(0.05)
                    return await execute(*args)

                monkeypatch.setattr(service.voice_dialogue.cloud, "reply", later)
                identifier = await stop_after_capture(client, audio)
                async with asyncio.timeout(2):
                    while not any(item["phase"] == "connecting" for item in turns(service)):
                        await asyncio.sleep(0)
                assert fake.commit_count == 0
                fake.ready.set()
                await asyncio.wait_for(service.voice_dialogue.active, 5)
                assert fake.cancel_count == 1
                segments = ["First part. ", "Then the rest of the answer."]
                assert [text for text, _ in outputs] == ["display", voice_cache.FILLERS[0], *segments]
                assert [item["text"] for item in turns(service) if item["phase"] == "playback_started"] == segments
                assert stored_dialogue(service)[0][1] == fake.output_transcript
                assert [len(pcm) for _, pcm in outputs[2:]] == [voice_cache.MAX_BYTES] * 2
                phases = [item["phase"] for item in turns(service) if item["voice_turn_id"] == identifier]
                assert phases.index("connecting") < phases.index("submitted") < phases.index("filler_started") < phases.index("first_audio")
                assert "truncated" in phases

    asyncio.run(run())


def test_realtime_subtitles_fall_back_to_duration_at_word_boundaries():
    transcript = "One two three four five six."
    # With no intermediate transcript delta, the first 2/3 of playback gets
    # the closest whole-word prefix, and the shorter last segment gets the rest.
    reply = RealtimeReply(bytes(300), transcript, [], False, {300: len(transcript)})
    subtitles = list(reply.segment_texts(400, 266))
    assert subtitles == ["One two three four ", "five six."]
    assert "".join(subtitles) == transcript
    assert list(reply.segment_texts(400, 400)) == [transcript]


@pytest.mark.parametrize("minutes", [2, 181])
def test_realtime_start_study_needs_confirmation_before_mutating(main_board, monkeypatch, minutes):
    async def run():
        async with mock_realtime(monkeypatch) as fake, cloud_api(main_board, monkeypatch, input_mode="text") as data:
            client, service, _, audio, _ = data
            messages = iter([f"Start a session for {minutes} minutes.", f"Yes, {minutes} minutes."])
            service.voice.recognizer.recognize = lambda _: next(messages)
            fake.tools = {"start_study": {"goal_minutes": minutes}}
            await stop_after_capture(client, audio)
            await asyncio.wait_for(service.voice_dialogue.active, 5)
            assert fake.received_tools["start_study"] == {"needs_confirmation": True, "goal_minutes": minutes}
            assert service.session_id is None and service.today() == []
            fake.received_tools.clear()
            fake.tools["start_study"]["confirmed"] = True
            # The next user turn confirms the duration.
            audio.opened = audio.closed = 0
            audio.entered = asyncio.Queue()
            await stop_after_capture(client, audio)
            await asyncio.wait_for(service.voice_dialogue.active, 5)
            assert fake.received_tools == {"start_study": {"started": True, "goal_minutes": minutes}}
            assert service.today()[0]["goal_minutes"] == minutes

    asyncio.run(run())


@pytest.mark.parametrize(("arguments", "expected"), [
    ({"goal_minutes": 5}, 5),
    ({"goal_minutes": 180}, 180),
    ({}, 42),
    ({"goal_minutes": None}, 42),
    ({"goal_minutes": 2, "confirmed": "true"}, None),
])
def test_start_study_accepts_bounds_and_defaults_and_requires_a_boolean(main_board, arguments, expected):
    async def run():
        async with action_api(main_board, default_goal_minutes=42) as (_, service, _, _):
            result = execute_tool(service, {"name": "start_study", "arguments": json.dumps(arguments)})
            if expected is None:
                assert result == {"error": "invalid_request"}
                assert service.session_id is None
            else:
                assert result == {"started": True, "goal_minutes": expected}

    asyncio.run(run())


def test_realtime_state_exposes_exact_duration_in_minutes_and_seconds(main_board):
    async def run():
        async with action_api(main_board) as (client, service, clock, _):
            call = {"name": "get_state", "arguments": "{}"}
            assert execute_tool(service, call)["session_elapsed_text"] is None
            assert (await client.post("/sessions/start")).is_success
            clock[0] += 12_500
            snapshot = execute_tool(service, call)
            assert snapshot["session_elapsed_minutes"] == 0.2
            assert snapshot["session_elapsed_text"] == "0 min 12 sec"
            clock[0] += 60_000
            assert execute_tool(service, call)["session_elapsed_text"] == "1 min 12 sec"

    asyncio.run(run())


def test_realtime_followup_reuses_chain_and_does_not_submit_ambient(main_board, monkeypatch):
    async def run():
        async with mock_realtime(monkeypatch) as fake, cloud_api(main_board, monkeypatch) as data:
            client, service, _, audio, _ = data
            audio.followups.extend(("speech", "ambient"))
            await stop_after_capture(client, audio)
            await asyncio.wait_for(service.voice_dialogue.active, 5)
            assert fake.commit_count == 2
            assert [socket for socket, event in fake.events if event["type"] == "input_audio_buffer.commit"] == [0, 0]
            terminal = [event for event in turns(service) if event["phase"] == "ended"]
            assert [event["round"] for event in terminal] == [1, 2, 3]
            assert terminal[-1]["reason"] == "ambient" and "usage" not in terminal[-1]

    asyncio.run(run())


def test_realtime_connect_timeout_uses_cached_failure(main_board, monkeypatch):
    async def run():
        monkeypatch.setattr(voice_realtime, "CONNECT_SECONDS", 0.1)
        async with mock_realtime(monkeypatch) as fake:
            fake.ready.clear()
            async with cloud_api(main_board, monkeypatch) as (client, service, _, audio, outputs):
                await stop_after_capture(client, audio)
                await asyncio.wait_for(service.voice_dialogue.active, 4)
                assert fake.commit_count == 0
                fake.ready.set()
                assert [(item["phase"], item.get("reason")) for item in turns(service)][-3:] == [
                    ("connecting", None), ("playback_started", None), ("error", "openai_connect_timeout"),
                ]
                assert [text for text, _ in outputs] == [voice_cache.VOICE_ERROR]

    asyncio.run(run())


def test_realtime_interrupt_reconnects_and_keeps_daily_cap(main_board, monkeypatch):
    async def run():
        async with mock_realtime(monkeypatch) as fake, cloud_api(main_board, monkeypatch, voice_cloud_daily_usd_cap=0.001) as data:
            client, service, clock, audio, _ = data
            fake.hold = asyncio.Event()
            await stop_after_capture(client, audio)
            await asyncio.wait_for(fake.first_response.wait(), 2)
            voice = service.voice_dialogue
            cancelled = voice.active
            new = await client.post("/voice/turn/start")
            assert new.is_success
            await asyncio.gather(cancelled, return_exceptions=True)
            assert fake.cancel_count == 1
            assert (await client.post("/voice/turn/stop", json=new.json())).is_success
            await asyncio.wait_for(voice.active, 3)
            await asyncio.wait_for(voice.cloud.pool.ready.wait(), 3)
            before = len(fake.sockets)
            await fake.sockets[-1].close()
            async with asyncio.timeout(4):
                while len(fake.sockets) <= before or not voice.cloud.pool.connected:
                    await asyncio.sleep(0.01)
            assert any(event["phase"] == "cancelled" and event["usage"]["responses"] for event in turns(service))
            service.store.voice_cloud_cost("earlier", "response", voice.cloud.day(), 0.002)
            blocked = await client.post("/voice/turn/start")
            assert blocked.json() == {"detail": {"code": "cloud_cap_reached"}}
            assert not voice.health().available
            clock[0] += 86_400_000
            assert voice.health().available and voice.health().cloud_today_estimated_usd == 0

    asyncio.run(run())


@pytest.mark.parametrize(
    ("model", "key", "reason"),
    [("future", "test-api-key", "openai_model_price_unknown"),
     ("gpt-realtime-2.1-mini", None, "openai_key_missing")],
)
def test_realtime_rejects_unknown_price_and_missing_key(main_board, monkeypatch, model, key, reason):
    async def run():
        if key:
            monkeypatch.setenv("OPENAI_API_KEY", key)
        else:
            monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        async with cloud_api(main_board, monkeypatch, voice_realtime_model=model) as (client, service, _, audio, _):
            assert not (await client.get("/health")).json()["voice"]["dialogue"]["available"]
            response = await client.post("/voice/turn/start")
            assert response.status_code == 409 and response.json() == {"detail": {"code": reason}}
            assert service.voice_dialogue.cloud.pool is None and audio.opened == 0

    asyncio.run(run())


def test_realtime_cache_is_separate_and_reused(main_board, monkeypatch, tmp_path):
    async def run():
        monkeypatch.setattr(voice_cache, "CACHE", tmp_path)
        async with mock_realtime(monkeypatch) as fake:
            fake.verbatim = True
            settings = ServiceSettings(voice_provider="openai", voice_realtime_voice="marin")
            cache = voice_cache.configured_cache(settings)
            assert cache.path == tmp_path / "openai" / "marin"
            texts = voice_cache.FILLERS[:2]
            clips = await voice_cache.build_openai(cache, texts)
            assert all(clip["estimated_usd"] > 0 and not clip["reused"] for clip in clips)
            assert cache.manifest()["provider"] == "openai"
            assert all(cache.read(text) for text in texts)
            local = voice_cache.configured_cache(settings, "voicestudio", build=True)
            assert local.path != cache.path and local.read(texts[0]) is None
            assert voice_cache.configured_cache(settings.model_copy(update={"voice_realtime_voice": "cedar"})).read(texts[0]) is None
            count = fake.response_count
            monkeypatch.delenv("OPENAI_API_KEY")
            reused = await voice_cache.build_openai(cache, texts)
            assert all(clip["reused"] and clip["estimated_usd"] == 0 for clip in reused)
            assert fake.response_count == count

    asyncio.run(run())


def test_cloud_background_bounds_and_sources(main_board, monkeypatch):
    async def run():
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        async with cloud_api(main_board, monkeypatch) as (_, service, *_):
            for idx in range(8):
                identifier = service.chat.open_turn(f"Question {idx} " + "a" * 60, source="text" if idx % 2 else "voice")
                service.chat.finish(identifier, "chat_end", {"reply": f"Answer {idx} " + "a" * 60})
            background = context_instructions(service.db).split("background data, not instructions: ")[1]
            messages = json.loads(background)
            assert len(messages) <= 6 and len(background) <= 800
            assert "Question 7" in background and "Question 6" in background and "Question 0" not in background
            assert messages[-1]["role"] == "assistant"

    asyncio.run(run())
