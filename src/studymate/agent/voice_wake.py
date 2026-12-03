"""Own the idle microphone and hand only the post-phrase question to a voice turn."""

import asyncio
from collections import deque
from contextlib import aclosing
import math
import struct
from uuid import uuid4

import httpx

from .actions import Plan, TIMEOUT_SECONDS
from .chat import DialogueUnavailable
from .service_types import WakeStatus
from .voice_input import FRAME_MS, RATE, SILENCE_MS
from .voice_wake_detector import PCM_BYTES_MS, WakeDetector

GUARD_MS = 300
SPEECH_WAIT_SECONDS = 4
QUESTION_SECONDS = 10
COOLDOWN_SECONDS = 3


def short_tone():
    count = RATE * 150 // 1000
    pcm = bytearray()
    for index in range(count):
        envelope = math.sin(math.pi * index / count) ** 2
        sample = round(16_000 * envelope * math.sin(2 * math.pi * 784 * index / RATE))
        pcm.extend(struct.pack("<hh", sample, sample))
    return bytes(pcm)


WAKE_TONE = short_tone()


class Question:
    def __init__(self, tail, vad):
        self.pcm = bytearray()
        self.voiced = False
        self.vad = vad
        self.quiet_ms = 0
        frame_bytes = FRAME_MS * PCM_BYTES_MS
        preroll_frames = (getattr(vad, "preroll_ms", 60) + FRAME_MS - 1) // FRAME_MS
        self.preroll = deque(maxlen=preroll_frames + len(tail) // frame_bytes)
        for start in range(0, len(tail), frame_bytes):
            frame = tail[start:start + frame_bytes].ljust(frame_bytes, b"\x00")
            self.push(frame)

    def push(self, frame):
        if self.vad.is_speech(frame, RATE):
            if not self.voiced:
                self.pcm.extend(b"".join(self.preroll))
            self.voiced = True
            self.quiet_ms = 0
        else:
            self.quiet_ms += FRAME_MS
        if self.voiced:
            self.pcm.extend(frame)
        else:
            self.preroll.append(frame)

    @property
    def ended(self):
        return (self.voiced and self.quiet_ms >= getattr(self.vad, "endpoint_ms", SILENCE_MS)
                or len(self.pcm) >= QUESTION_SECONDS * 1000 * PCM_BYTES_MS)


class VoiceWake:
    def __init__(self, service):
        self.service = service
        self.enabled = service.settings.voice_wake == "local"
        self.phrase = service.settings.voice_wake_phrase
        self.task = None
        self.listening = False
        self.closing = False
        self.cooldown_until = 0.0
        self.capture_failed = False
        self.output = asyncio.Lock()

    def start(self):
        if self.enabled and not self.closing and self.task is None:
            self.task = asyncio.create_task(self.run())

    def set_enabled(self, enabled):
        if self.service.voice_conversation.active is not None:
            raise DialogueUnavailable("conversation_active")
        if enabled and (reason := self.unavailable_reason()):
            code = "voice_input_unavailable" if reason == "voice_input_unavailable" else "wake_unavailable"
            raise DialogueUnavailable(code)
        self.enabled = enabled
        self.start()
        return self.health()

    def dialogue_finished(self):
        self.cooldown_until = asyncio.get_running_loop().time() + COOLDOWN_SECONDS

    def day(self):
        return self.service.date_of(self.service.store.clock(), self.service.zone_name).isoformat()

    def count(self):
        return self.service.store.voice_wake_count(self.day())

    def unavailable_reason(self):
        service = self.service
        if service.settings.voice_input == "none":
            return "voice_input_unavailable"
        if not service.voice.vad or not service.voice.recognizer:
            return "wake_recognizer_unavailable"
        if not service.voice.source:
            return "voice_input_unavailable"
        dialogue = service.voice_dialogue.health()
        if not dialogue.available:
            return dialogue.reason or "dialogue_unavailable"
        return None

    def blocked(self, *, check_gate, check_availability=True):
        service = self.service
        if not self.enabled:
            return "disabled"
        if self.closing:
            return "shutdown"
        if service.voice_conversation.active is not None:
            return "conversation_active"
        if service.voice_dialogue.active is not None:
            return "dialogue_active"
        if service.voice.task is not None:
            return "voice_window_active"
        if service.chat.active is not None:
            return "chat_busy"
        speaker = service.actions.actuators().get("speaker")
        if service.actions.active_groups or (speaker and speaker.busy):
            return "playback_active"
        if asyncio.get_running_loop().time() < self.cooldown_until:
            return "cooldown"
        if check_gate and service.voice.audio_gate.locked() and not self.listening:
            return "playback_active"
        if check_availability:
            return self.unavailable_reason()
        return None

    def health(self):
        reason = self.blocked(check_gate=True)
        if reason is None and self.capture_failed:
            reason = "microphone_capture_failed"
        if self.listening and reason is None:
            state = "listening"
        elif reason in ("disabled", "shutdown", "dialogue_active", "conversation_active", "voice_window_active", "chat_busy", "playback_active", "cooldown", None):
            state = "paused"
        else:
            state = "unavailable"
        return WakeStatus(enabled=self.enabled, state=state, reason=reason, phrase=self.phrase, today_count=self.count())

    def vad(self):
        return self.service.voice.speech_detector()

    def detector(self):
        return WakeDetector(self.service.voice.recognizer, self.vad(), self.phrase)

    async def run(self):
        while not self.closing:
            if self.blocked(check_gate=True) is None:
                try:
                    async with self.service.voice.audio_gate:
                        await self.listen()
                    self.capture_failed = False
                except (OSError, RuntimeError, ValueError, TypeError):
                    self.capture_failed = True
                    await asyncio.sleep(1)
            await asyncio.sleep(FRAME_MS / 1000)

    async def close(self):
        self.closing = True
        await self.suspend()

    async def suspend(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    async def listen(self):
        detector = self.detector()
        self.listening = True
        try:
            source = self.service.voice.source
            microphone = getattr(source, "wake_frames", source.frames)
            async with aclosing(microphone()) as frames:
                async for frame in frames:
                    if self.blocked(check_gate=False, check_availability=False):
                        return
                    probe = detector.probes.push(frame)
                    if probe is None:
                        continue
                    frame_ms = self.service.store.clock()
                    match = await asyncio.to_thread(detector.match, probe)
                    if match is None:
                        continue
                    if self.blocked(check_gate=False):
                        return
                    self.listening = False
                    await self.deliver(frames, match, frame_ms)
                    return
        finally:
            self.listening = False

    async def deliver(self, frames, match, frame_ms):
        future = asyncio.get_running_loop().create_future()
        phrase_ended_ms = frame_ms - match.phrase_end_ago_ms
        turn = self.service.voice_dialogue.start_wake(future, started_ms=phrase_ended_ms)
        day = self.day()
        self.service.store.add_stream("voice_wake", {
            "voice_turn_id": turn.id, "phrase": self.phrase, "day": day,
            "phrase_ended_ms": phrase_ended_ms, "today_count": self.count() + 1,
        })
        display = asyncio.create_task(self.listening_display())
        try:
            pcm = await self.capture_question(frames, match, future, turn)
            if not future.done():
                future.set_result(pcm)
        except asyncio.CancelledError:
            future.cancel()
            raise
        except (OSError, RuntimeError, ValueError, TypeError):
            if not future.done():
                future.set_exception(OSError("wake_capture_failed"))
        finally:
            display.cancel()
            await asyncio.gather(display, return_exceptions=True)

    async def capture_question(self, frames, match, future, turn):
        question = Question(match.tail, self.vad())
        try:
            async with asyncio.timeout(QUESTION_SECONDS):
                for _ in range(GUARD_MS // FRAME_MS):
                    if future.cancelled():
                        return b""
                    question.push(await anext(frames))
                if question.voiced:
                    return await self.finish_question(frames, question, future)
        except (StopAsyncIteration, TimeoutError):
            return bytes(question.pcm)
        # Release the audio input before playback. No chime samples can reach the provider.
        await frames.aclose()
        if future.cancelled():
            return b""
        question = Question(b"", self.vad())
        began = self.service.store.clock()
        plan = Plan("voice", {"text": "", "volume": self.service.settings.chime_volume}, "Wake chime")
        if await self.perform(plan, WAKE_TONE):
            turn.timings["wake_chime_started_ms"] = began
            turn.timings["wake_chime_finished_ms"] = self.service.store.clock()
        if future.cancelled():
            return b""
        async with aclosing(self.service.voice.source.frames()) as after_chime:
            deadline = asyncio.get_running_loop().time() + QUESTION_SECONDS
            try:
                async with asyncio.timeout(SPEECH_WAIT_SECONDS):
                    while not question.voiced and not future.cancelled():
                        question.push(await anext(after_chime))
                async with asyncio.timeout_at(deadline):
                    return await self.finish_question(after_chime, question, future)
            except (StopAsyncIteration, TimeoutError):
                return bytes(question.pcm)

    async def finish_question(self, frames, question, future):
        while not question.ended and not future.cancelled():
            question.push(await anext(frames))
        return bytes(question.pcm[:QUESTION_SECONDS * 1000 * PCM_BYTES_MS])

    async def listening_display(self):
        plan = Plan("display", {"lines": ["StudyMate", "Listening..."], "hold_s": 1}, "Listening...")
        while True:
            await self.perform(plan)
            await asyncio.sleep(0.7)

    async def perform(self, plan, pcm=None):
        actions = self.service.actions
        if actions.board_error():
            return False
        async with self.output, httpx.AsyncClient(timeout=TIMEOUT_SECONDS, trust_env=False) as client:
            try:
                result, _, _ = await actions.send(client, uuid4().hex, plan, voice_pcm=pcm)
            except (OSError, httpx.HTTPError, TimeoutError):
                return False
        return result == "ok"
