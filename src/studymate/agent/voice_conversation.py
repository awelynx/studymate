"""Shared lifecycle, storage, and audio gate for continuous voice conversations."""

import asyncio
from collections import deque
from contextlib import aclosing, suppress
from dataclasses import dataclass, field
import logging
import re
from typing import Protocol
from uuid import uuid4

from .action_types import InteractionModeSource
from .actions import Plan
from .board_audio import BufferedAudio, WAKE_QUEUE_FRAMES
from .chat import DialogueUnavailable
from .service_types import VoiceConversationStatus
from .voice_cache import MAX_BYTES
from .voice_conversation_local import LocalConversationEngine
from .voice_conversation_realtime import RealtimeConversationEngine
from .voice_effect import VoiceEffect
from .voice_wake import WAKE_TONE


LOG = logging.getLogger(__name__)


def failure_codes(error):
    if isinstance(error, BaseExceptionGroup):
        return [code for child in error.exceptions for code in failure_codes(child)]
    code = getattr(error, "code", str(error))
    return [code if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{2,63}", code) else type(error).__name__]


class ConversationEngine(Protocol):
    async def prepare(self): ...

    def capped(self) -> bool: ...

    async def run(self, conversation, tone_ended): ...


class TranscriptStream:
    def __init__(self, conversation):
        self.conversation = conversation
        self.pending = deque()
        self.empty = asyncio.Event()
        self.empty.set()
        self.next_at = 0.0
        self.timer = None

    def add(self, turn, role, phase, text, *, merge=True):
        key = (turn, role, phase)
        if merge and self.pending and self.pending[-1][:3] == key and phase != "final":
            previous = self.pending.pop()[3]
            if phase == "delta":
                text = previous + text
        self.pending.append((*key, text))
        self.empty.clear()
        if self.timer is None:
            self.publish()

    def publish(self):
        self.timer = None
        loop = self.conversation.loop
        now = loop.time()
        if now >= self.next_at:
            turn, role, phase, text = self.pending.popleft()
            self.conversation.event("voice_transcript", turn=turn, role=role, phase=phase, text=text)
            self.next_at = now + 0.1
        if self.pending:
            self.timer = loop.call_at(self.next_at, self.publish)
        else:
            self.empty.set()


@dataclass
class VoiceExchange:
    number: int
    id: str
    started_ms: int
    session_id: str | None
    item_id: str | None = None
    audio_start_ms: int | None = None
    chat_id: int | None = None
    user: str = ""
    assistant: str = ""
    spoken: str = ""
    response_text: str = ""
    audio: bytearray = field(default_factory=bytearray)
    transcribed: bool = False
    played_at: float | None = None
    pending_response: bool = False
    committed: bool = False
    routed: bool = False
    tool_rounds: int = 0
    calls: dict = field(default_factory=dict)
    endpoint_at: float | None = None
    speech_ended_at: float | None = None
    generation_started: float | None = None
    effect: VoiceEffect | None = None
    timings: dict = field(default_factory=dict)


class VoiceConversation:
    def __init__(self, service):
        self.service = service
        self.active = None
        self.closing = False
        self.start_gate = asyncio.Lock()

    def health(self):
        current = self.active
        settings = self.service.settings
        limits = {"idle_s": settings.voice_conversation_idle_s, "max_s": settings.voice_conversation_max_s}
        if current is None:
            return VoiceConversationStatus(active=False, engine=settings.voice_conversation_engine, **limits)
        return VoiceConversationStatus(active=True, conversation_id=current.id, state=current.phase,
                                       started_ms=current.started_ms, **current.configuration())

    def check_available(self):
        service = self.service
        voice = service.voice
        settings = service.settings
        if self.active is not None:
            raise DialogueUnavailable("conversation_active")
        if settings.voice_input not in ("board", "mac"):
            raise DialogueUnavailable("voice_input_unavailable")
        if voice.permission() in ("denied", "restricted"):
            raise DialogueUnavailable("microphone_permission_denied")
        if voice.source is None or self.closing:
            raise DialogueUnavailable("voice_input_unavailable")
        if service.voice_dialogue.active is not None or service.voice_dialogue.playing:
            raise DialogueUnavailable("voice_busy")
        if voice.task is not None:
            raise DialogueUnavailable("selftest_active" if voice.decision_id is None else "voice_window_active")
        if service.actions.active_groups or any(not job.done() for job in service.actions.tasks):
            raise DialogueUnavailable("voice_window_active")

    async def start(self, *, trigger: InteractionModeSource = "panel", show_listening=False):
        service = self.service
        async with self.start_gate:
            self.check_available()
            engine: ConversationEngine
            if service.settings.voice_conversation_engine == "local":
                engine = LocalConversationEngine(service)
            else:
                engine = RealtimeConversationEngine(service)
            await engine.prepare()
            self.check_available()
            current = Conversation(self, engine, show_listening=show_listening)
            with service.store.transaction():
                service.db.execute(
                    "INSERT INTO voice_conversations(conversation_id,started_ms,engine,idle_s,max_s) VALUES(?,?,?,?,?)",
                    (current.id, current.started_ms, current.engine_name, current.idle_s, current.max_s),
                )
                current.event("voice_conversation", phase="started", started_ms=current.started_ms, trigger=trigger,
                              **current.configuration())
            self.active = current
            current.task = asyncio.create_task(current.run())
            return self.health()

    async def stop(self):
        current = self.active
        if current is None:
            raise DialogueUnavailable("no_active_conversation")
        current.end("user_stop")
        await asyncio.shield(current.task)
        return dict(self.service.store.voice_conversation(current.id))

    async def close(self):
        self.closing = True
        async with self.start_gate:
            if current := self.active:
                current.end("error")
                await current.task

    def recover(self):
        store = self.service.store
        with store.transaction():
            now = store.clock()
            rows = self.service.db.execute(
                "UPDATE voice_conversations SET ended_ms=?,end_reason='error' WHERE ended_ms IS NULL "
                "RETURNING conversation_id,started_ms", (now,),
            ).fetchall()
            for row in rows:
                store.add_stream("voice_conversation", {**dict(row), "phase": "ended", "ended_ms": now,
                                                       "end_reason": "error"}, ts_ms=now)


class Conversation:
    def __init__(self, manager, engine, *, show_listening=False):
        self.manager = manager
        self.service = manager.service
        self.store = self.service.store
        self.settings = self.service.settings
        self.engine = engine
        self.engine_name = self.settings.voice_conversation_engine
        self.idle_s = self.settings.voice_conversation_idle_s
        self.max_s = self.settings.voice_conversation_max_s
        self.loop = asyncio.get_running_loop()
        self.id = uuid4().hex
        self.started_ms = self.store.clock()
        self.started_at = self.last_speech = self.loop.time()
        self.phase = "started"
        self.reason = None
        self.changed = asyncio.Event()
        self.transcripts = TranscriptStream(self)
        self.turn = None
        self.turns = 0
        self.task = None
        self.show_listening = show_listening
        self.listening_shown = False
        self.listening_task = None

    def event(self, kind, **data):
        self.store.add_stream(kind, {"conversation_id": self.id, **data}, session_id=self.service.session_id)

    def configuration(self):
        return {"engine": self.engine_name, "idle_s": self.idle_s, "max_s": self.max_s}

    def set_phase(self, phase):
        self.phase = phase
        self.event("voice_conversation", phase=phase, started_ms=self.started_ms)
        self.changed.set()
        self.sync_listening()

    def sync_listening(self):
        if self.show_listening and (self.listening_task is None or self.listening_task.done()):
            self.listening_task = asyncio.create_task(self.update_listening())

    async def update_listening(self):
        while True:
            desired = self.reason is None and self.phase in ("started", "listening")
            if desired == self.listening_shown:
                return
            params = {"expression": "listening"}
            if not desired:
                params["hold_s"] = 0
            await self.service.wake.perform(Plan("display", params, "Listening"))
            self.listening_shown = desired

    def listen(self):
        if self.reason is None:
            self.set_phase("listening")

    def begin_turn(self, **metadata):
        self.turns += 1
        self.turn = VoiceExchange(self.turns, uuid4().hex, self.store.clock(), self.service.session_id, **metadata)
        self.set_phase("user_speaking")
        return self.turn

    def speech_ended(self, turn, silence_ms, *, vad_ended_at=None):
        turn.endpoint_at = self.last_speech = self.loop.time()
        if vad_ended_at is None:
            vad_ended_at = turn.endpoint_at
        turn.speech_ended_at = max(self.started_at, vad_ended_at - silence_ms / 1000)
        elapsed_ms = silence_ms + round((turn.endpoint_at - vad_ended_at) * 1000)
        turn.timings["captured_ms"] = max(turn.started_ms, self.store.clock() - elapsed_ms)
        self.set_phase("thinking")

    def measure(self, turn, field, started_at):
        if started_at is not None and field not in turn.timings:
            turn.timings[field] = round((self.loop.time() - started_at) * 1000)

    def user_final(self, turn, text):
        turn.user = text
        turn.transcribed = True
        self.transcripts.add(turn.number, "user", "final", text)
        self.record_user(turn)

    def end(self, reason):
        if self.reason is None:
            self.reason = reason
            self.changed.set()
            self.sync_listening()

    async def wait_for_end(self):
        while self.reason is None:
            now = self.loop.time()
            maximum = self.started_at + self.max_s
            idle = self.last_speech + self.idle_s
            if now >= maximum:
                self.end("max_duration")
            elif self.engine.capped():
                self.end("cost_cap")
            elif self.phase != "user_speaking" and now >= idle:
                self.end("idle")
            else:
                self.changed.clear()
                with suppress(TimeoutError):
                    async with asyncio.timeout_at(maximum if self.phase == "user_speaking" else min(maximum, idle)):
                        await self.changed.wait()

    async def run(self):
        wake = self.service.wake
        try:
            await wake.suspend()
            async with self.service.voice.audio_gate:
                # A start accepted immediately before a stop still gets both acknowledgements.
                self.sync_listening()
                if self.listening_task is not None:
                    await self.listening_task
                await self.tone()
                audio = asyncio.create_task(self.engine.run(self, self.loop.time()))
                monitor = asyncio.create_task(self.wait_for_end())
                try:
                    await asyncio.wait((audio, monitor), return_when=asyncio.FIRST_COMPLETED)
                    if audio.done() and not audio.cancelled() and (error := audio.exception()) is not None:
                        LOG.warning("Voice conversation %s engine failed: %s", self.id, ", ".join(failure_codes(error)))
                finally:
                    for job in (audio, monitor):
                        job.cancel()
                    await asyncio.gather(audio, monitor, return_exceptions=True)
                    self.end("error")
                    await self.transcripts.empty.wait()
                    if self.turn is not None:
                        self.finish_turn("chat_error" if self.reason == "error" else "chat_cancel")
                    await self.tone()
        finally:
            self.end("error")
            if self.listening_task is not None:
                await self.listening_task
            ended_ms = self.store.clock()
            with self.store.transaction():
                self.service.db.execute("UPDATE voice_conversations SET ended_ms=?,end_reason=? WHERE conversation_id=?",
                                        (ended_ms, self.reason, self.id))
                self.event("voice_conversation", phase="ended", started_ms=self.started_ms,
                           ended_ms=ended_ms, end_reason=self.reason)
            self.manager.active = None
            wake.dialogue_finished()
            wake.start()

    async def tone(self):
        plan = Plan("voice", {"text": "", "volume": self.settings.chime_volume}, "Conversation chime")
        await self.play(self.service.wake.perform(plan, WAKE_TONE))

    @staticmethod
    async def play(playback):
        # Let a board request already playing finish before releasing the speaker or sounding the end tone.
        job = asyncio.create_task(playback)
        try:
            return await asyncio.shield(job)
        except asyncio.CancelledError:
            await asyncio.gather(job, return_exceptions=True)
            raise

    async def echo_guard(self, ended_at):
        remaining = ended_at + self.settings.voice_conversation_echo_guard_ms / 1000 - self.loop.time()
        if remaining > 0:
            await asyncio.sleep(remaining)

    async def frames(self):
        source = self.service.voice.source
        # A board PCM packet can publish multiple frames before the consumer runs.
        # Keep the short wake-sized buffer so those frames aren't dropped during speech.
        frames = source.frames(queue_limit=WAKE_QUEUE_FRAMES) if isinstance(source, BufferedAudio) else source.frames()
        actions = self.service.actions
        guard = self.settings.voice_conversation_echo_guard_ms / 1000
        async with aclosing(frames) as microphone:
            async for frame in microphone:
                if (self.reason is not None or self.phase not in ("listening", "user_speaking")
                        or actions.speaker_requests or self.loop.time() < actions.speaker_ended_at + guard):
                    yield None
                else:
                    yield frame
        raise OSError("microphone_capture_failed")

    async def play_pcm(self, turn, text, pcm, *, effect=None):
        if not pcm:
            raise OSError("synthesis_failed")
        effect = self.service.voice_effect if effect is None else effect
        pcm = await effect.apply(pcm)
        if self.reason is None and self.phase != "speaking":
            self.set_phase("speaking")

        async def play_chunk(start):
            end = start + MAX_BYTES
            if not await self.service.voice_dialogue.board(text, pcm[start:end]):
                raise OSError("playback_failed")
            if text and end >= len(pcm):
                turn.spoken = " ".join(piece for piece in (turn.spoken, text) if piece)
                self.persist_spoken(turn)

        for start in range(0, len(pcm), MAX_BYTES):
            if self.reason is not None:
                return
            if "playback_started_ms" not in turn.timings:
                turn.timings["playback_started_ms"] = self.store.clock()
                self.measure(turn, "first_audio_ms", turn.speech_ended_at)
            await self.play(play_chunk(start))

    def persist_spoken(self, turn):
        if turn.chat_id is not None and turn.spoken:
            self.service.db.execute("UPDATE chat_turns SET reply=? WHERE turn_id=? AND status='running'",
                                    (turn.spoken, turn.chat_id))

    def record_user(self, turn, *, force=False):
        if turn.chat_id is not None or not (turn.user.strip() or force):
            return
        turn.chat_id = self.service.chat.open_turn(turn.user, source="voice", conversation_id=self.id,
                                                   number=turn.number, started_ms=turn.started_ms,
                                                   session_at_start=turn.session_id)
        self.persist_spoken(turn)

    def finish_turn(self, kind):
        turn = self.turn
        self.record_user(turn, force=kind == "chat_end" and bool(turn.assistant))
        phase = {"chat_end": "ended", "chat_cancel": "cancelled", "chat_error": "error"}[kind]
        turn.timings["started_ms"] = turn.started_ms
        turn.timings["finished_ms"] = self.store.clock()
        for key in ("first_audio_ms", "recognition_elapsed_ms", "first_sentence_elapsed_ms", "first_synthesis_elapsed_ms"):
            turn.timings.setdefault(key, None)
        with self.store.transaction():
            if turn.chat_id is not None and self.service.db.execute(
                "SELECT 1 FROM chat_turns WHERE turn_id=?", (turn.chat_id,),
            ).fetchone():
                reply = turn.spoken or None
                data = {"reply": reply, "conversation_id": self.id, "turn": turn.number, "source": "voice",
                        "voice_turn_id": turn.id, "trigger": "conversation", "timings": turn.timings}
                if self.reason:
                    data["code"] = self.reason
                self.service.chat.finish(turn.chat_id, kind, data)
            self.event("voice_turn", voice_turn_id=turn.id, chain_id=self.id, round=turn.number,
                       trigger="conversation", phase=phase, chat_turn_id=turn.chat_id, reason=self.reason,
                       timings=turn.timings)
        self.turn = None

    async def complete(self, turn):
        if self.reason is not None or self.turn is not turn:
            return False
        await self.transcripts.empty.wait()
        if self.reason is not None or self.turn is not turn:
            return False
        self.finish_turn("chat_end")
        return True
