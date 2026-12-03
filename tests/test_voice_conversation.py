import asyncio
from base64 import b64encode
from contextlib import aclosing, asynccontextmanager
from datetime import datetime, timezone
import json
import sqlite3
import struct
from threading import Lock
from types import SimpleNamespace

import httpx
import pytest
from websockets.asyncio.server import serve

from studymate.agent import voice_input, voice_realtime
from studymate.agent.board_audio import BufferedAudio
from studymate.agent.http_service import subscribe
from studymate.agent.model import FakeProvider
from studymate.agent.policy import Decision
from studymate.agent.service import StudyService
from studymate.agent.service_store import ServiceStore
from studymate.agent.service_types import ServiceSettings
from studymate.agent.voice_cache import scale_pcm
from studymate.agent.voice_conversation_local import LocalConversationEngine
from studymate.agent.voice_conversation import Conversation, failure_codes
from studymate.agent.voice_intents import IntentClassifier, normalized
from studymate.agent.voice_kokoro import KokoroStudio, KokoroSynth
from studymate.agent.voice_model import OllamaVoice
from studymate.agent.voice_synth import VoiceSynth
from studymate.agent.voice_wake import WAKE_TONE
from test_hardware_actions import action_api, main_board

START = "/voice/conversation/start"
STOP = "/voice/conversation/stop"
HISTORY = "/voice/conversations"
VOICE = struct.pack("<h", 1000) * 480
QUIET = bytes(len(VOICE))
REPLY_PCM = struct.pack("<hh", 100, -100) * 2400


class Microphone:
    def __init__(self):
        self.queue = asyncio.Queue()
        self.read = 0
        self.captures = []
        self.transcripts = iter(("First question", "Second question", "Third question"))

    async def frames(self):
        while True:
            frame = await self.queue.get()
            self.read += 1
            if isinstance(frame, Exception):
                raise frame
            yield frame

    def recognize(self, pcm):
        self.captures.append(pcm)
        return next(self.transcripts)

    def speak(self):
        for frame in (VOICE, VOICE, QUIET):
            self.queue.put_nowait(frame)


class VAD:
    preroll_ms = 30
    endpoint_ms = 30

    def is_speech(self, frame, rate):
        assert rate == 16_000
        return any(frame)


async def eventually(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.005)


class Realtime:
    def __init__(self):
        self.socket = None
        self.configs = []
        self.events = []
        self.replies = []
        self.complete = True

    async def handler(self, socket):
        async for message in socket:
            event = json.loads(message)
            if event["type"] == "session.update":
                session = event["session"]
                self.configs.append(session)
                if session["audio"]["input"]["turn_detection"]:
                    self.socket = socket
                await socket.send(json.dumps({"type": "session.updated", "session": session}))
            elif socket is self.socket:
                self.events.append(event)
                if event["type"] in ("response.create", "response.cancel") and self.complete:
                    await self.reply(len(self.replies) + 1, cancelled=event["type"] == "response.cancel")

    async def send(self, kind, **fields):
        await self.socket.send(json.dumps({"type": kind, **fields}))

    async def speak(self, number, *, final=True):
        item = {"item_id": f"item-{number}"}
        await self.send("input_audio_buffer.speech_started", audio_start_ms=100, **item)
        await self.send("input_audio_buffer.speech_stopped", audio_end_ms=750, **item)
        for token in ("Question", f" {number}"):
            await self.send("conversation.item.input_audio_transcription.delta", delta=token, **item)
        if final:
            await self.send("conversation.item.input_audio_transcription.completed", transcript=f"Question {number}",
                            usage={"type": "duration", "seconds": 0.5}, **item)
        await self.send("input_audio_buffer.committed", **item)

    async def reply(self, number, *, cancelled=False):
        self.replies.append(number)
        if not cancelled:
            await self.send("response.output_audio.delta", delta=b64encode(REPLY_PCM).decode())
            for char in f"Answer {number}.":
                await self.send("response.output_audio_transcript.delta", delta=char)
            await self.send("response.output_audio_transcript.done", transcript=f"Answer {number}.")
        await self.send("response.done", response={"id": f"response-{number}",
                        "status": "cancelled" if cancelled else "completed", "output": [],
                        "usage": {"input_tokens": 60, "output_tokens": 40}})


@asynccontextmanager
async def realtime_fixture(monkeypatch, *, key=True):
    fake = Realtime()
    if key:
        monkeypatch.setenv("OPENAI_API_KEY", "fixture-api-key")
    else:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    async with serve(fake.handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setattr(voice_realtime, "URL", f"ws://127.0.0.1:{port}")
        yield fake


@asynccontextmanager
async def conversation_api(board, monkeypatch, *, input_source="mac", backend="none", mode="baseline", **settings):
    mic = Microphone()

    async def prepare(self):
        self.source, self.vad, self.recognizer = mic, VAD(), mic

    monkeypatch.setattr(voice_input.Voice, "prepare", prepare)
    monkeypatch.setattr(voice_input.Voice, "permission", lambda _: "authorized")
    async def classify(self, text):
        name = {
            "start a two minute session": "start_session", "yes please": "accept", "end the session": "stop_session",
            "start the twenty five minutes session": "start_session", "pause the current study session": "pause",
            "please resume my study session": "resume", "could you end the current study session": "stop_session",
        }.get(normalized(text), "none")
        return name, "fixture"

    monkeypatch.setattr(IntentClassifier, "classify", classify)
    options = {"voice_conversation_echo_guard_ms": 0, "voice_intent_model_dir": "missing",
               "voice_conversation_tail_ms": 0, **settings}
    async with action_api(board, mode=mode, voice_input=input_source, voice_llm=backend, **options) as data:
        client, service, clock, _ = data
        if service.voice.loader is not None:
            await service.voice.loader
        yield client, service, clock, mic


def assert_conflict(response, code):
    assert response.status_code == 409
    assert response.json() == {"detail": {"code": code}}


def test_conversation_keeps_multiple_microphone_frames_from_one_board_packet():
    class BurstMic(BufferedAudio):
        async def pump(self):
            self.publish(VOICE)
            self.publish(QUIET)
            await asyncio.Event().wait()

    async def run():
        source = BurstMic()
        loop = asyncio.get_running_loop()
        runtime = SimpleNamespace(
            service=SimpleNamespace(voice=SimpleNamespace(source=source),
                                    actions=SimpleNamespace(speaker_requests=0, speaker_ended_at=float("-inf"))),
            loop=loop, settings=ServiceSettings(), reason=None, phase="user_speaking",
        )
        async with asyncio.timeout(1), aclosing(Conversation.frames(runtime)) as frames:
            assert await anext(frames) == VOICE
            assert await anext(frames) == QUIET

    asyncio.run(run())


def test_kokoro_passes_full_sentence_phonemes_to_the_offline_engine():
    studio = object.__new__(KokoroStudio)
    text = "That's Pamiers."
    ipa = "ðæts pˈæmɪɹz."

    def phonemize(sentences, *, strip):
        assert sentences == [text] and strip
        return [ipa]

    def generate(sentence, config):
        assert sentence == text and config.sid == 3
        assert config.phoneme_codepoints == [[ord(char) for char in ipa]]
        return SimpleNamespace(samples=[0.25, -0.25], sample_rate=24000)

    studio.phonemizer = SimpleNamespace(phonemize=phonemize)
    studio.engine = SimpleNamespace(generate=generate)
    studio.generation_config = SimpleNamespace
    studio.lock = Lock()
    assert studio.synthesize(3, text).startswith(b"RIFF")


def test_realtime_multiturn_echo_gate_history_and_sse(main_board, monkeypatch):
    async def run():
        async with realtime_fixture(monkeypatch) as remote, conversation_api(
            main_board, monkeypatch, backend="openai_realtime", input_source="board",
            voice_conversation_engine="openai_realtime", voice_conversation_echo_guard_ms=400,
        ) as (client, service, clock, mic):
            playback_start = asyncio.Event()
            release = asyncio.Event()
            board = service.voice_dialogue.board
            published_at = []
            add_stream = service.store.add_stream

            def observe(kind, data, **kwargs):
                if kind == "voice_transcript":
                    published_at.append(asyncio.get_running_loop().time())
                return add_stream(kind, data, **kwargs)

            service.store.add_stream = observe

            async def hold(text, pcm):
                playback_start.set()
                await release.wait()
                return await board(text, pcm)

            service.voice_dialogue.board = hold
            study = (await client.post("/sessions/start")).raise_for_status().json()["session_id"]
            before = (await client.get("/health")).json()["latest_event_seq"]
            started = (await client.post(START)).raise_for_status().json()
            assert started == {"active": True, "conversation_id": started["conversation_id"], "state": "started",
                               "started_ms": clock[0], "engine": "openai_realtime", "idle_s": 60.0, "max_s": 600.0}
            current = service.voice_conversation.active
            identifier = current.id
            assert_conflict(await client.post(START), "conversation_active")
            assert_conflict(await client.post("/voice/turn/start"), "conversation_active")
            assert_conflict(await client.post("/voice/turn/stop"), "conversation_active")
            for enabled in (True, False):
                assert_conflict(await client.post("/voice/wake", json={"enabled": enabled}), "conversation_active")
            await eventually(lambda: current.phase == "listening")
            mic.queue.put_nowait(VOICE)
            await eventually(lambda: any(event["type"] == "input_audio_buffer.append" for event in remote.events))
            configured = [config for config in remote.configs if config["audio"]["input"]["turn_detection"]]
            assert len(configured) == 1
            session = configured[0]
            assert session["audio"]["input"]["turn_detection"] == {
                "type": "server_vad", "threshold": 0.25, "silence_duration_ms": 480,
                "create_response": False, "interrupt_response": False,
            }
            assert session["audio"]["output"]["voice"] == "marin"
            assert len(session["tools"]) == 5

            await remote.speak(1)
            await asyncio.wait_for(playback_start.wait(), 2)
            assert (await client.get("/health")).json()["voice"]["conversation"]["state"] == "speaking"
            mic.queue.put_nowait(VOICE)
            await eventually(lambda: mic.read == 2)
            release.set()
            await eventually(lambda: len(main_board.audio_payloads) == 2)
            # A board receipt is completed before the 400 ms guard is armed.
            await eventually(lambda: not service.actions.speaker_requests)
            await asyncio.sleep(0.1)
            mic.queue.put_nowait(VOICE)
            await eventually(lambda: mic.read == 3)
            assert current.phase == "speaking"
            assert sum(event["type"] == "input_audio_buffer.append" for event in remote.events) == 1
            await eventually(lambda: current.phase == "listening")
            mic.queue.put_nowait(QUIET)
            await eventually(lambda: sum(event["type"] == "input_audio_buffer.append" for event in remote.events) == 2)
            clock[0] += 1000
            await remote.speak(2)
            await eventually(lambda: current.turn is None and current.turns == 2 and current.phase == "listening")

            stop = (await client.post(STOP)).raise_for_status().json()
            assert stop["end_reason"] == "user_stop" and stop["turn_count"] == 2
            assert stop["cost_usd_estimate"] == pytest.approx(2 * (0.5 * 0.0045 / 60 + (60 * 0.60 + 40 * 2.40) / 1e6))
            assert_conflict(await client.post(STOP), "no_active_conversation")
            assert (await client.get("/health")).json()["voice"]["conversation"] == {
                "active": False, "conversation_id": None, "started_ms": None, "state": None,
                "engine": "openai_realtime", "idle_s": 60.0, "max_s": 600.0,
            }
            assert main_board.audio_payloads[0] == main_board.audio_payloads[-1] == scale_pcm(WAKE_TONE, 0.2)
            assert len(main_board.audio_payloads) == 4
            assert len([config for config in remote.configs if config["audio"]["input"]["turn_detection"]]) == 1
            assert not any(event["type"] == "input_audio_buffer.commit" for event in remote.events)

            service.settings.voice_conversation_engine = "local"
            detail = (await client.get(f"{HISTORY}/{identifier}")).raise_for_status().json()
            assert stop["engine"] == detail["engine"] == "openai_realtime"
            assert [(t["turn"], t["user_message"], t["reply"], t["status"]) for t in detail["turns"]] == [
                (1, "Question 1", "Answer 1.", "completed"), (2, "Question 2", "Answer 2.", "completed"),
            ]
            assert all(t["timings"]["first_audio_ms"] is not None for t in detail["turns"])
            assert [tuple(row) for row in service.db.execute("SELECT source,session_id FROM chat_turns JOIN chat_turn_sessions USING(turn_id)")] == [
                ("voice", study), ("voice", study),
            ]
            page = (await client.get(HISTORY, params={"limit": 1})).raise_for_status().json()
            assert page == {"as_of_seq": detail["as_of_seq"], "conversations": [stop]}
            assert (await client.get(HISTORY + "/missing")).status_code == 404
            assert (await client.get(HISTORY, params={"limit": 0})).status_code == 422

            events = []
            async with aclosing(subscribe(service, before)) as stream:
                async with asyncio.timeout(2):
                    async for packet in stream:
                        event = json.loads(packet.splitlines()[2].removeprefix("data: "))
                        assert packet.startswith(f"id: {event['seq']}\nevent: {event['kind']}\n")
                        if event["data"].get("conversation_id") != identifier:
                            continue
                        events.append(event)
                        if event["kind"] == "voice_conversation" and event["data"]["phase"] == "ended":
                            break
            assert [event["seq"] for event in events] == sorted({event["seq"] for event in events})
            assert all(right - left >= 0.099 for left, right in zip(published_at, published_at[1:]))
            assert [event["data"]["phase"] for event in events if event["kind"] == "voice_conversation"] == [
                "started", "listening", "user_speaking", "thinking", "speaking", "listening",
                "user_speaking", "thinking", "speaking", "listening", "ended",
            ]
            for turn in (1, 2):
                captions = [event["data"] for event in events if event["kind"] == "voice_transcript"
                            and event["data"]["turn"] == turn]
                user = [event for event in captions if event["role"] == "user"]
                assert user[-1]["phase"] == "final" and user[-1]["text"] == f"Question {turn}"
                assert user[:-1] and all(event["phase"] == "partial" for event in user[:-1])
                assert "".join(event["text"] for event in captions if event["phase"] == "delta") == f"Answer {turn}."
                assert captions[-1]["text"] == f"Answer {turn}." and len(captions) < len(f"Answer {turn}.")
    asyncio.run(run())


@pytest.mark.parametrize(("backend", "source", "key", "cap", "code"), [
    ("openai_realtime", "none", True, 2, "voice_input_unavailable"),
    ("none", "mac", False, 2, "openai_key_missing"),
    ("openai_realtime", "mac", False, 2, "openai_key_missing"),
    ("openai_realtime", "mac", True, 0, "cloud_cap_reached"),
])
def test_realtime_start_requirements(main_board, monkeypatch, backend, source, key, cap, code):
    async def run():
        async with realtime_fixture(monkeypatch, key=key), conversation_api(
            main_board, monkeypatch, backend=backend, input_source=source, voice_cloud_daily_usd_cap=cap,
            voice_conversation_engine="openai_realtime",
        ) as (client, _, _, _):
            assert_conflict(await client.post(START), code)
            assert (await client.get(HISTORY)).json()["conversations"] == []
            assert not main_board.audio_payloads
    asyncio.run(run())


@pytest.mark.parametrize(("trigger", "expected", "turn_status"), [
    ("idle", "idle", None), ("length", "max_duration", None), ("usage", "cost_cap", "cancelled"),
    ("socket", "error", "error"), ("microphone", "error", None), ("partial_stop", "user_stop", "cancelled"),
])
def test_realtime_endings(main_board, monkeypatch, trigger, expected, turn_status):
    async def run():
        idle = 0.16 if trigger == "idle" else 5
        length = 0.17 if trigger == "length" else 5
        cap = 0.0001 if trigger == "usage" else 2
        async with realtime_fixture(monkeypatch) as remote, conversation_api(
            main_board, monkeypatch, backend="openai_realtime", voice_conversation_engine="openai_realtime",
            voice_conversation_idle_s=idle, voice_conversation_max_s=length, voice_cloud_daily_usd_cap=cap,
        ) as (client, service, _, mic):
            settings = (await client.post(START)).raise_for_status().json()
            current = service.voice_conversation.active
            await eventually(lambda: current.phase == "listening")
            if trigger in ("socket", "usage", "partial_stop"):
                remote.complete = trigger == "usage"
                await remote.speak(1, final=trigger != "partial_stop")
                await eventually(lambda: any(event["type"] == "response.create" for event in remote.events))
                if trigger == "socket":
                    await remote.socket.close()
                if trigger == "partial_stop":
                    remote.complete = True
                    assert (await client.post(STOP)).is_success
            elif trigger == "microphone":
                mic.queue.put_nowait(OSError("fixture mic stopped"))
            await asyncio.wait_for(asyncio.shield(current.task), 3)
            detail = (await client.get(f"{HISTORY}/{settings['conversation_id']}")).raise_for_status().json()
            assert detail["end_reason"] == expected
            assert len(main_board.audio_payloads) == 2
            assert [turn["status"] for turn in detail["turns"]] == ([turn_status] if turn_status else [])
            if turn_status:
                assert detail["turns"][0]["user_message"] == "Question 1"
    asyncio.run(run())


def test_legacy_chat_turn_migration_and_interrupted_conversation(tmp_path):
    path = tmp_path / "old.sqlite"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE chat_turns(turn_id INTEGER PRIMARY KEY AUTOINCREMENT,user_message TEXT NOT NULL,
                                    started_ms INTEGER NOT NULL,reply TEXT,status TEXT NOT NULL);
            INSERT INTO chat_turns VALUES(1,'Original message',5,'Original reply','completed');
            CREATE TABLE voice_conversations(conversation_id TEXT PRIMARY KEY,started_ms INTEGER NOT NULL,
                ended_ms INTEGER,end_reason TEXT,turn_count INTEGER NOT NULL DEFAULT 0,cost_usd_estimate REAL NOT NULL DEFAULT 0);
            INSERT INTO voice_conversations VALUES('old-cloud',3,4,'user_stop',0,0.1);
        """)
    with ServiceStore(path, clock=lambda: 20) as store:
        assert tuple(store.db.execute("SELECT source,conversation_id FROM chat_turns").fetchone()) == ("text", None)
        history = store.voice_conversation("old-cloud")
        assert (history["engine"], history["idle_s"], history["max_s"]) == ("openai_realtime", None, None)
        cursor = store.add_stream("voice_conversation", {"conversation_id": "old-cloud", "phase": "started"})
        event, = store.events_after(cursor - 1)
        assert all(event.data[field] is None for field in ("engine", "idle_s", "max_s"))
        store.db.execute("INSERT INTO voice_conversations(conversation_id,started_ms) VALUES('aborted',10)")
        store.db.execute("INSERT INTO chat_turns(user_message,started_ms,status,source,conversation_id) "
                         "VALUES('Heard text',12,'running','voice','aborted')")
    with ServiceStore(path, clock=lambda: 20) as store:
        StudyService(store, ServiceSettings(decision_model_dir="missing"), FakeProvider())
        assert tuple(store.db.execute("SELECT ended_ms,end_reason,turn_count FROM voice_conversations "
                                      "WHERE conversation_id='aborted'").fetchone()) == (20, "error", 1)
        assert [tuple(row) for row in store.db.execute("SELECT user_message,reply,status FROM chat_turns ORDER BY turn_id")] == [
            ("Original message", "Original reply", "completed"), ("Heard text", None, "error"),
        ]
        assert [event.kind for event in store.events_after(0)][-2:] == ["chat_error", "voice_conversation"]


class OllamaReply(httpx.AsyncByteStream):
    def __init__(self, messages, hold=None):
        self.messages = messages
        self.hold = hold

    async def __aiter__(self):
        for index, message in enumerate(self.messages):
            if index == 1 and self.hold is not None:
                await self.hold.wait()
            yield (json.dumps({"message": message, "done": False}) + "\n").encode()
        yield b'{"done":true}\n'


@pytest.fixture
def local_engine(monkeypatch):
    def install(handler):
        class FakeEngine(LocalConversationEngine):
            def __init__(self, service):
                super().__init__(service)
                self.model = OllamaVoice(service.settings.voice_llm_url, service.settings.voice_llm_model,
                                         transport=httpx.MockTransport(handler))

        async def synthesize(self, sentence, *, segmented=False):
            assert sentence and segmented
            return REPLY_PCM

        monkeypatch.setattr("studymate.agent.voice_conversation.LocalConversationEngine", FakeEngine)
        monkeypatch.setattr(VoiceSynth, "ready", property(lambda self: True))
        monkeypatch.setattr(VoiceSynth, "synthesize", synthesize)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    return install


def test_local_sentence_streaming_context_tools_and_timings(main_board, monkeypatch, local_engine):
    def tool(name, arguments):
        return {"type": "function", "function": {"name": name, "arguments": arguments}}

    async def run():
        hold = asyncio.Event()
        played = asyncio.Event()
        requests = []

        def ollama(request):
            assert request.url.host == "127.0.0.1"
            payload = json.loads(request.content)
            assert payload["model"] == "qwen3.5:9b"
            if request.url.path == "/api/show":
                return httpx.Response(200, json={"capabilities": ["completion", "tools"]})
            requests.append(payload)
            assert {entry["function"]["name"] for entry in payload["tools"]} == {
                "get_state", "get_today_sessions", "get_profile",
            }
            messages = payload["messages"]
            current = [m["content"] for m in messages if m["role"] == "user"][-1]
            if current == "First question" and messages[-1]["role"] == "user":
                calls = [tool(name, {}) for name in ("get_state", "get_profile", "get_today_sessions")]
                return httpx.Response(200, stream=OllamaReply([{"tool_calls": calls}]))
            if current == "First question":
                results = {m["tool_name"]: json.loads(m["content"]) for m in messages if m["role"] == "tool"}
                assert results["get_state"]["session_phase"] is None
                assert set(results) == {"get_state", "get_profile", "get_today_sessions"}
                return httpx.Response(200, stream=OllamaReply(
                    [{"content": "No active session."}, {"content": " Ask when ready."}], hold=hold,
                ))
            if current == "Second question":
                assert [m["content"] for m in messages[1:]] == ["First question", "No active session. Ask when ready.", "Second question"]
                return httpx.Response(200, stream=OllamaReply([{"content": "Next topic."}]))
            assert [m["content"] for m in messages[1:]] == ["Second question", "Next topic.", "Third question"]
            return httpx.Response(200, stream=OllamaReply([{"content": "Ready."}]))

        local_engine(ollama)
        async with conversation_api(main_board, monkeypatch, voice_conversation_history_max_chars=50) as (
            client, service, clock, mic,
        ):
            assert service.settings.voice_conversation_engine == "local"
            board = service.voice_dialogue.board

            async def playback(text, pcm):
                if text == "No active session.":
                    played.set()
                return await board(text, pcm)

            service.voice_dialogue.board = playback
            initial = (await client.post(START)).raise_for_status().json()
            current = service.voice_conversation.active
            await eventually(lambda: current.phase == "listening")
            mic.speak()
            await asyncio.wait_for(played.wait(), 2)
            assert not hold.is_set() and service.session_id is None
            await eventually(lambda: service.db.execute("SELECT reply FROM chat_turns").fetchone()[0] is not None)
            detail = (await client.get(f"{HISTORY}/{initial['conversation_id']}")).raise_for_status().json()
            assert detail["engine"] == "local" and detail["turns"][0]["status"] == "running"
            assert detail["turns"][0]["reply"] == "No active session."
            assert initial["engine"] == "local" and initial["idle_s"] == 60 and initial["max_s"] == 600
            mic.queue.put_nowait(VOICE)
            await eventually(lambda: mic.read == 4)
            hold.set()
            await eventually(lambda: current.phase == "listening" and current.turns == 1)
            for number in (2, 3):
                clock[0] += 1000
                mic.speak()
                await eventually(lambda: current.phase == "listening" and current.turns == number)
            assert len(mic.captures) == 3 and all(pcm == VOICE + VOICE + QUIET for pcm in mic.captures)
            assert [message["content"] for message in requests[2]["messages"][1:]] == [
                "First question", "No active session. Ask when ready.", "Second question",
            ]
            assert service.session_id is None and not service.today()
            assert (await client.post(STOP)).raise_for_status().json()["cost_usd_estimate"] == 0
            assert len(main_board.audio_payloads) == 6
            detail = (await client.get(f"{HISTORY}/{initial['conversation_id']}")).raise_for_status().json()
            assert [entry["reply"] for entry in detail["turns"]] == ["No active session. Ask when ready.", "Next topic.", "Ready."]
            events = service.store.events_after(0)
            assert all(event.data["conversation_id"] == initial["conversation_id"]
                       for event in events if event.kind in ("chat_start", "chat_end"))
            captions = [e.data for e in events if e.kind == "voice_transcript" and e.data["turn"] == 1]
            assert [(e["role"], e["phase"], e["text"]) for e in captions] == [
                ("user", "final", "First question"), ("assistant", "delta", "No active session."),
                ("assistant", "delta", " Ask when ready."), ("assistant", "final", "No active session. Ask when ready."),
            ]
            finished = [e.data for e in events if e.kind == "voice_turn" and e.data["trigger"] == "conversation"]
            for turn, event in zip(detail["turns"], finished, strict=True):
                timings = turn["timings"]
                assert event["phase"] == "ended" and event["timings"] == timings
                for key in ("first_audio_ms", "recognition_elapsed_ms", "first_sentence_elapsed_ms", "first_synthesis_elapsed_ms"):
                    assert timings[key] is not None and timings[key] >= 0
                assert timings["first_audio_ms"] >= timings["recognition_elapsed_ms"]
    asyncio.run(run())


def test_local_vad_keeps_configured_preroll_and_exact_tail(main_board, monkeypatch, local_engine):
    async def run():
        local_engine(lambda request: httpx.Response(200, json={"capabilities": ["tools"]})
                     if request.url.path == "/api/show" else httpx.Response(200, stream=OllamaReply([{"content": "Ready."}])))
        defaults = ServiceSettings()
        settings = {key: getattr(defaults, key) for key in ("voice_conversation_preroll_ms", "voice_conversation_tail_ms")}
        async with conversation_api(main_board, monkeypatch, **settings) as (client, service, _, mic):
            silence_values = []

            class Detector:
                endpoint_ms = 30

                def is_speech(self, frame, rate):
                    return frame == VOICE

            def detector(*, silence_ms):
                silence_values.append(silence_ms)
                return Detector()

            monkeypatch.setattr(service.voice, "speech_detector", detector)
            await client.post(START)
            current = service.voice_conversation.active
            await eventually(lambda: current.phase == "listening")
            pre = [struct.pack("<h", i) * 480 for i in range(25)]
            tail = [struct.pack("<h", i) * 480 for i in range(10, 17)]
            for frame in (*pre, VOICE, QUIET, *tail[:-1]):
                await mic.queue.put(frame)
            await eventually(lambda: mic.read == 33)
            assert current.phase == "user_speaking" and not mic.captures
            await mic.queue.put(tail[-1])
            await eventually(lambda: current.turns == 1 and current.phase == "listening")
            assert silence_values == [700]
            assert mic.captures == [b"".join(pre[-20:]) + VOICE + QUIET + b"".join(tail)[:6400]]
            assert (await client.post(STOP)).raise_for_status().json()["end_reason"] == "user_stop"

    asyncio.run(run())


def test_conversation_diagnostics_omit_exception_text():
    group = ExceptionGroup("outer", [OSError("playback_failed"), ValueError("unexpected input details")])
    assert failure_codes(group) == ["playback_failed", "ValueError"]


def test_local_model_without_tools_and_existing_voice_occupancy(main_board, monkeypatch, local_engine):
    async def run():
        local_engine(lambda request: httpx.Response(200, json={"capabilities": ["completion"]}))
        async with conversation_api(main_board, monkeypatch) as (client, service, _, _):
            job = asyncio.create_task(asyncio.Event().wait())
            try:
                service.voice_dialogue.active = job
                assert_conflict(await client.post(START), "voice_busy")
                service.voice_dialogue.active = None
                service.voice.task = job
                assert_conflict(await client.post(START), "selftest_active")
                service.voice.decision_id = "fixture-reminder"
                assert_conflict(await client.post(START), "voice_window_active")
                service.voice.task = service.voice.decision_id = None
                assert_conflict(await client.post(START), "ollama_tools_unsupported")
                assert not main_board.audio_payloads
            finally:
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)
    asyncio.run(run())


def test_reminders_are_deferred_and_later_evaluated_fresh(main_board, monkeypatch, local_engine):
    async def run():
        local_engine(lambda request: httpx.Response(200, json={"capabilities": ["tools"]}))
        async with conversation_api(main_board, monkeypatch, mode="live") as (client, service, clock, _):
            study = (await client.post("/sessions/start")).raise_for_status().json()["session_id"]
            calls = []

            def choose(snapshot, at_ms, candidate):
                calls.append(at_ms)
                decision = (Decision("silent", None, None, "Fresh policy result", "fixture_silent")
                            if len(calls) > 1 else Decision("suggest_break", "short_rest", 1.0, "Old decision"))
                return decision, {"backend": "rules", "hard_rule": decision.rule}

            monkeypatch.setattr(service.decision_engine, "evaluate", choose)
            await client.post(START)
            clock[0] += 1500
            event = {"source": "studymate_perception", "schema_version": 1, "activity": "pause",
                     "timestamp": datetime.fromtimestamp(clock[0] / 1000, timezone.utc).isoformat(),
                     "online": True, "decision_ready": True, "transition_pending": False, "state_duration_seconds": 11}
            assert (await client.post("/events", json=event)).json()["status"] == "accepted"
            service.step(clock[0])
            [deferred] = service.decisions(study)
            assert deferred.action == "deferred" and deferred.reason == "conversation_active" and not deferred.emitted
            assert service.voice.task is None and not any(post[1] in {"display", "gesture", "sound"} for post in main_board.posts)
            await client.post(STOP)
            clock[0] += 1000
            service.step(clock[0], poll_sources=False)
            rows = service.decisions(study)
            assert len(calls) == 2 and len(rows) == 2
            assert rows[-1].action == "silent" and rows[-1].decision_id != deferred.decision_id
            assert not any(post[1] in {"display", "gesture", "sound"} for post in main_board.posts)
    asyncio.run(run())


def test_study_intents_bypass_generation_and_false_claims_are_never_spoken(
    main_board, monkeypatch, local_engine,
):
    async def run():
        current_service = None
        phases = []

        def ollama(request):
            if request.url.path == "/api/show":
                return httpx.Response(200, json={"capabilities": ["completion", "tools"]})
            payload = json.loads(request.content)
            turn = payload["messages"][-1]["content"]
            session = current_service.agent.memory.session
            phases.append(session.phase if session is not None else None)
            if turn == "What is my study status?":
                assert "start_study" not in {entry["function"]["name"] for entry in payload["tools"]}
                return httpx.Response(200, stream=OllamaReply([{
                    "content": "I couldn't start your session, but I have ended it.",
                    "tool_calls": [{"type": "function", "function": {"name": "start_study",
                                                                     "arguments": {"goal_minutes": 85}}}],
                }]))
            if payload["messages"][-1]["role"] == "tool":
                assert json.loads(turn) == {"error": "explicit_study_command_required"}
                return httpx.Response(200, stream=OllamaReply([{"content": "Your session has resumed."}]))
            raise AssertionError("Template replies must not call the reply model")

        local_engine(ollama)
        async with conversation_api(main_board, monkeypatch, voice_conversation_first_sentence_words=8) as (
            client, service, _, mic,
        ):
            current_service = service
            mic.transcripts = iter(("Start a two minute session.", "Yes, please.", "End the session.",
                                    "Start the twenty five minutes session.",
                                    "Pause the current study session.", "Please resume my study session.",
                                    "Could you end the current study session?", "What is my study status?"))
            spoken = []

            async def play(text, pcm):
                spoken.append(text)
                return True

            service.voice_dialogue.board = play
            identifier = (await client.post(START)).raise_for_status().json()["conversation_id"]
            active = service.voice_conversation.active
            await eventually(lambda: active.phase == "listening")
            for number in range(1, 9):
                mic.speak()
                await eventually(lambda: active.phase == "listening" and active.turns == number)
            await client.post(STOP)
            assert phases == [None, None]
            detail = (await client.get(f"{HISTORY}/{identifier}")).raise_for_status().json()
            replies = [turn["reply"] for turn in detail["turns"]]
            assert replies == ["Did you mean two minutes?", "Two minutes. Starting now. I'll keep quiet.",
                               "Nice work. Zero minutes of focus. I've saved today's notes.",
                               "Starting your twenty-five minutes now. I'll let you focus.",
                               "Your study session is paused.", "Your study session has resumed.",
                               "Well done. You focused for zero minutes. Your study notes are saved.",
                               "I couldn't verify that study-session change."]
            assert " ".join(spoken) == " ".join(replies)
            assert [study["goal_minutes"] for study in service.today()] == [2, 25]
    asyncio.run(run())


@pytest.mark.parametrize("provider", ["voicestudio", "kokoro"])
def test_selectable_synthesis_and_conversation_voice_studio_steps(main_board, monkeypatch, local_engine, provider):
    async def run():
        calls = []

        def ollama(request):
            if request.url.path == "/api/show":
                return httpx.Response(200, json={"capabilities": ["tools"]})
            data = json.loads(request.content)
            assert "at most 8 words in the first sentence" in data["messages"][0]["content"]
            return httpx.Response(200, stream=OllamaReply([{"content": "Paris."}]))

        local_engine(ollama)

        class Studio:
            def __init__(self, directory):
                assert directory == "data/local/voice/models/kokoro-multi-lang-v1_0"

            def synthesize(self, sid, text):
                calls.append((sid, text))
                return b"wav"

        async def clone(synth, text, *, segmented=False, steps=None):
            assert segmented
            calls.append((steps, text))
            return REPLY_PCM

        monkeypatch.setattr("studymate.agent.voice_conversation_local.LocalConversationEngine", LocalConversationEngine)
        fake_ollama = httpx.MockTransport(ollama)
        monkeypatch.setattr("studymate.agent.voice_conversation_local.OllamaVoice",
                            lambda url, name: OllamaVoice(url, name, transport=fake_ollama))
        monkeypatch.setattr("studymate.agent.voice_kokoro.KokoroStudio", Studio)
        monkeypatch.setattr("studymate.agent.voice_kokoro.convert_wav", lambda data: REPLY_PCM)
        monkeypatch.setattr(VoiceSynth, "synthesize", clone)
        async with conversation_api(main_board, monkeypatch, voice_provider=provider,
                                    voice_conversation_voicestudio_steps=6,
                                    voice_conversation_first_sentence_words=8) as (client, service, _, mic):
            assert isinstance(service.voice_dialogue.synth, KokoroSynth) == (provider == "kokoro")
            assert (await client.post(START)).is_success
            active = service.voice_conversation.active
            await eventually(lambda: active.phase == "listening")
            mic.speak()
            await eventually(lambda: active.phase == "listening" and active.turns == 1)
            await client.post(STOP)
            expected = [(3, "All set."), (3, "Paris.")] if provider == "kokoro" else [(6, "Paris.")]
            assert calls == expected
    asyncio.run(run())


@pytest.mark.parametrize("phase", ["synthesis", "playback"])
def test_switching_effect_during_a_sentence_only_affects_the_next(main_board, monkeypatch, local_engine, phase):
    from studymate.agent import service as service_module

    old_audio = struct.pack("<hhhh", 100, 100, -100, -100) * 200
    new_audio = struct.pack("<hhhh", 200, 200, -200, -200) * 200

    class Effect:
        def __init__(self, settings, preset=None):
            self.preset = settings.voice_effect_preset if preset is None else preset

        async def apply(self, pcm):
            return old_audio if self.preset == "off" else new_audio

    monkeypatch.setattr(service_module, "VoiceEffect", Effect)

    def ollama(request):
        if request.url.path == "/api/show":
            return httpx.Response(200, json={"capabilities": ["completion", "tools"]})
        return httpx.Response(200, stream=OllamaReply([{"content": "First sentence. Second sentence."}]))

    local_engine(ollama)

    async def run():
        started, release = asyncio.Event(), asyncio.Event()
        synthesized = []

        async def synthesize(_, sentence, *, segmented=False):
            assert segmented
            synthesized.append(sentence)
            if phase == "synthesis" and sentence == "First sentence.":
                started.set()
                await release.wait()
            return REPLY_PCM

        monkeypatch.setattr(VoiceSynth, "synthesize", synthesize)
        async with conversation_api(main_board, monkeypatch, voice_volume=1.0) as (client, service, _, mic):
            board = service.voice_dialogue.board

            async def play(sentence, data):
                if phase == "playback" and sentence == "First sentence.":
                    started.set()
                    await release.wait()
                return await board(sentence, data)

            service.voice_dialogue.board = play
            conversation = (await client.post(START)).raise_for_status().json()
            current = service.voice_conversation.active
            await eventually(lambda: current.phase == "listening")
            mic.speak()
            await asyncio.wait_for(started.wait(), 2)
            changed = (await client.post("/voice/effect", json={"preset": "light"})).raise_for_status().json()
            assert changed["preset"] == "light"
            release.set()
            await eventually(lambda: current.phase == "listening" and current.turns == 1)
            assert synthesized == ["First sentence.", "Second sentence."]
            assert main_board.audio_payloads[1:] == [old_audio, new_audio]
            assert (await client.get(f"{HISTORY}/{conversation['conversation_id']}")).json()["turns"][0]["reply"] == (
                "First sentence. Second sentence."
            )

    asyncio.run(run())


def test_voice_mode_intents_use_shared_event_and_oled_feedback(main_board, monkeypatch, local_engine):
    from studymate.agent import voice_cache

    def ollama(request):
        assert request.url.path == "/api/show"
        return httpx.Response(200, json={"capabilities": ["completion", "tools"]})

    local_engine(ollama)

    async def run():
        async with conversation_api(main_board, monkeypatch, interaction_mode="focus", voice=True) as (client, service, _, mic):
            async def classify(_, text):
                return ("mode_buddy" if "Buddy" in text else "mode_focus"), "fixture"

            monkeypatch.setattr(IntentClassifier, "classify", classify)
            mic.transcripts = iter(("Buddy, please.", "Focus, please."))
            service.voice.cache.read = lambda text: REPLY_PCM if text in voice_cache.BUDDY_MODE_PHRASES else None
            current_id = (await client.post(START)).raise_for_status().json()["conversation_id"]
            current = service.voice_conversation.active
            await eventually(lambda: current.phase == "listening")
            for index, mode in enumerate(("buddy", "focus"), start=1):
                mic.speak()
                await eventually(lambda: current.phase == "listening" and current.turns == index)
                await asyncio.gather(*tuple(service.actions.tasks))
                assert (await client.get("/health")).json()["interaction_mode"] == mode
                assert any(post[1] == "display" and post[2].get("expression") == mode for post in main_board.posts)
            modes = [event for event in service.store.events_after(0) if event.kind == "interaction_mode_changed"]
            assert [event.data for event in modes] == [
                {"interaction_mode": "buddy", "source": "voice"}, {"interaction_mode": "focus", "source": "voice"},
            ]
            turns = (await client.get(f"{HISTORY}/{current_id}")).json()["turns"]
            assert [turn["reply"] for turn in turns] == [
                "Buddy mode is on. I'm here if you need me.", "Focus mode is on. I'll keep quiet.",
            ]
            assert sum(post[1] == "sound" for post in main_board.posts) == 2
            assert not any(row[0] in voice_cache.BUDDY_MODE_PHRASES for row in service.db.execute(
                "SELECT detail FROM hardware_actions WHERE kind='voice'",
            ))

    asyncio.run(run())


def test_realtime_selected_voice_and_configuration_are_saved_per_conversation(main_board, monkeypatch, tmp_path):
    from studymate.agent import voice_profiles

    async def studio(self):
        return {}

    monkeypatch.setattr(voice_profiles.VoiceProfiles, "studio_catalog", studio)
    monkeypatch.setattr(voice_profiles, "english_speakers", lambda _: {})
    path = tmp_path / "realtime.sqlite"

    async def run():
        async with realtime_fixture(monkeypatch) as remote, conversation_api(
            main_board, monkeypatch, db=path, voice_conversation_engine="openai_realtime",
            voice_conversation_idle_s=32, voice_conversation_max_s=573,
        ) as (client, service, _, __):
            params = {"provider": "openai", "voice": "cedar"}
            choices = (await client.get("/voice/voices")).raise_for_status().json()["voices"]
            assert all(voice["available"] and voice["unavailable_reason"] is None
                       for voice in choices if voice["provider"] == "openai")
            changed = (await client.post("/voice/voice", json=params)).raise_for_status().json()
            history_mode = (await client.post(START)).raise_for_status().json()
            assert (await client.get("/health")).json()["voice"]["selection"] == params
            await eventually(lambda: len(remote.configs) == 1)
            assert remote.configs[0]["audio"]["output"]["voice"] == "cedar"
            identifier = history_mode["conversation_id"]
            initial = next(event for event in service.store.events_after(0)
                           if event.kind == "voice_conversation" and event.data["phase"] == "started")
            assert initial.epoch == changed["epoch"] and initial.seq > changed["seq"]
            config = {"engine": "openai_realtime", "idle_s": 32.0, "max_s": 573.0}
            assert all(initial.data[field] == value for field, value in config.items())

            # OpenAI keeps the voice for the life of the established session.
            await client.post("/voice/voice", json={**params, "voice": "alloy"})
            assert len(remote.configs) == 1
            stopped = (await client.post(STOP)).raise_for_status().json()
            assert all(stopped[field] == value for field, value in config.items())
            await client.post(START)
            await eventually(lambda: len(remote.configs) == 2)
            assert remote.configs[1]["audio"]["output"]["voice"] == "alloy"
            await client.post(STOP)

        monkeypatch.delenv("OPENAI_API_KEY")
        async with conversation_api(main_board, monkeypatch, db=path) as (client, _, __, ___):
            detail = (await client.get(f"{HISTORY}/{identifier}")).raise_for_status().json()
            assert all(detail[field] == value for field, value in config.items())
            records = (await client.get(HISTORY)).json()["conversations"]
            assert all(record["idle_s"] == 32.0 and record["max_s"] == 573.0 for record in records)
            assert (await client.get("/health")).json()["voice"]["selection"] == {"provider": "openai", "voice": "alloy"}
            disabled = (await client.post("/voice/voice", json=params)).json()
            assert disabled["detail"]["code"] == "cloud_engine_disabled"

    asyncio.run(run())
