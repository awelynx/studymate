"""Local microphone input and fixed-intent recognition for reminder feedback."""

from array import array
import asyncio
from collections import deque
from collections.abc import AsyncIterator
from contextlib import aclosing
import ctypes
from ctypes.util import find_library
from dataclasses import dataclass
from functools import cache
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Protocol
from uuid import uuid4

import httpx

from .actions import TIMEOUT_SECONDS, Plan
from .action_types import DisplayParams
from .board_audio import BoardAudio, BoardMicError, BufferedAudio, FRAME_MS, RATE
from .service_types import VoiceHealth, VoiceSelftestClip, VoiceSelftestResult
from .speech_detection import Silero
from .voice_cache import REPLIES, SELFTEST_PHRASES, SELFTEST_VOICE, VoiceCache, configured_cache, phrases, samples_from_pcm

FRAME_SAMPLES = RATE * FRAME_MS // 1000
WINDOW_S = 6
PAUSE_S = 0.3
SILENCE_MS = 700
AMBIENT_PAUSE_MS = 300
INTENTS = {
    "accept": ("yes", "yeah", "yep", "okay", "ok", "sure", "sounds good", "good idea", "let's do it",
               "now is fine", "go ahead", "alright"),
    "wait": ("no", "not now", "later", "wait", "hold on", "give me a minute", "in a minute", "not yet", "maybe later"),
}
SHORT_REPLIES = frozenset(("yes", "yeah", "yep", "ok", "okay", "no"))
MODEL_REPO = "models--csukuangfj--sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8"
MODEL_FILES = ("encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx", "tokens.txt")


class AudioInput(Protocol):
    def frames(self) -> AsyncIterator[bytes]: ...


def words(text):
    return re.findall(r"[^\W_]+", text.casefold().replace("'", "").replace("’", ""))


def match_intent(tokens, *, max_words, short_reply_max_words):
    if len(tokens) > max_words:
        return "unknown", []
    normalized = " " + " ".join(tokens) + " "
    matches = {
        intent: [
            phrase for phrase in candidates
            if (phrase not in SHORT_REPLIES or len(tokens) <= short_reply_max_words)
            and " " + " ".join(words(phrase)) + " " in normalized
        ]
        for intent, candidates in INTENTS.items()
    }
    found = [intent for intent, matched in matches.items() if matched]
    return found[0] if len(found) == 1 else "unknown", [phrase for group in matches.values() for phrase in group]


def model_files():
    hf_home = Path(os.environ.get("HF_HOME", Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "huggingface"))
    root = Path(os.environ.get("HF_HUB_CACHE", hf_home / "hub")) / MODEL_REPO
    try:
        revision = (root / "refs/main").read_text().strip()
    except OSError:
        revision = ""
    candidates = (root / "snapshots").glob("*")
    for path in sorted(candidates, key=lambda item: item.name != revision):
        files = tuple(str(path / name) for name in MODEL_FILES)
        if all(Path(name).is_file() for name in files):
            return files
    return None


class Parakeet:
    def __init__(self, sherpa, files):
        encoder, decoder, joiner, tokens = files
        self.engine = sherpa.OfflineRecognizer.from_transducer(
            encoder=encoder, decoder=decoder, joiner=joiner, tokens=tokens,
            num_threads=4, sample_rate=RATE, feature_dim=80, model_type="nemo_transducer",
        )

    def recognize(self, pcm):
        return self.decode(pcm).text

    def decode(self, pcm):
        samples = array("f", (value / 32768 for value in samples_from_pcm(pcm)))
        stream = self.engine.create_stream()
        stream.accept_waveform(RATE, samples)
        self.engine.decode_stream(stream)
        return stream.result


@cache
def _microphone_authorization():
    av = ctypes.CDLL(find_library("AVFoundation"))
    objc = ctypes.CDLL(find_library("objc"))
    pointer = ctypes.c_void_p
    objc.objc_getClass.argtypes = objc.sel_registerName.argtypes = [ctypes.c_char_p]
    objc.objc_getClass.restype = objc.sel_registerName.restype = pointer
    device = objc.objc_getClass(b"AVCaptureDevice")
    selector = objc.sel_registerName(b"authorizationStatusForMediaType:")
    audio = pointer.in_dll(av, "AVMediaTypeAudio")
    send = ctypes.CFUNCTYPE(ctypes.c_long, pointer, pointer, pointer)(("objc_msgSend", objc))
    return lambda: send(device, selector, audio)


def microphone_permission():
    try:
        status = _microphone_authorization()()
    except (AttributeError, OSError, TypeError, ValueError):
        return "unavailable"
    return {0: "not_determined", 1: "restricted", 2: "denied", 3: "authorized"}.get(status, "unavailable")


class MacAudio(BufferedAudio):
    def __init__(self, sounddevice):
        super().__init__()
        self.sounddevice = sounddevice

    async def pump(self):
        loop = asyncio.get_running_loop()

        def callback(indata, frames, timing, status):
            if frames == FRAME_SAMPLES:
                loop.call_soon_threadsafe(self.publish, bytes(indata))

        while True:
            try:
                with self.sounddevice.RawInputStream(
                    samplerate=RATE, blocksize=FRAME_SAMPLES, channels=1, dtype="int16", callback=callback,
                ):
                    await asyncio.Future()
            except self.sounddevice.PortAudioError:
                self.publish(OSError("microphone input unavailable"))
            if not self.persistent:
                return
            await asyncio.sleep(1)


@dataclass
class AudioLevels:
    peak: int = 0
    energy: int = 0
    samples: int = 0
    noise_energy: int = 0
    noise_samples: int = 0
    voice_energy: int = 0
    voice_samples: int = 0
    loudest_frame_power: float = 0

    def add(self, pcm, *, guard, voiced):
        samples = samples_from_pcm(pcm)
        energy = sum(sample * sample for sample in samples)
        self.peak = max(self.peak, -min(samples), max(samples))
        self.energy += energy
        self.samples += len(samples)
        if guard:
            self.noise_energy += energy
            self.noise_samples += len(samples)
        else:
            self.loudest_frame_power = max(self.loudest_frame_power, energy / len(samples))
            if voiced:
                self.voice_energy += energy
                self.voice_samples += len(samples)

    def report(self):
        rms_dbfs = round(10 * math.log10(self.energy / self.samples / 32768**2), 1) if self.energy else None
        noise = self.noise_energy / self.noise_samples if self.noise_samples else 0
        signal = self.voice_energy / self.voice_samples if self.voice_samples else self.loudest_frame_power
        snr = round(10 * math.log10(signal / noise - 1), 1) if noise and signal > noise else None
        return {"peak_pcm16": self.peak, "rms_dbfs": rms_dbfs, "snr_db": snr}


@dataclass
class Capture:
    speech_ms: int = 0
    ambient: bool = False
    guard_done: asyncio.Event | None = None
    levels: AudioLevels | None = None


@dataclass(frozen=True)
class VoiceWindow:
    id: str
    decision_id: str
    session_id: str
    started_ms: int


async def collect(source: AudioInput, vad, capture: Capture, ambient_ms: int, ambient_speech_ms: int,
                  *, ambient_vad=None):
    history = getattr(source, "pre_roll", tuple)()
    ambient_vad = ambient_vad or vad
    history_frames = ambient_ms // FRAME_MS
    prior_speech = 0
    for index, frame in enumerate(history):
        voiced = ambient_vad.is_speech(frame, RATE)
        if index >= len(history) - history_frames:
            prior_speech = prior_speech + FRAME_MS if voiced else 0
            if capture.levels is not None:
                capture.levels.add(frame, guard=True, voiced=voiced)
    ambient = prior_speech >= ambient_speech_ms
    ambient_pause = 0
    pcm = bytearray()
    preroll = deque(maxlen=math.ceil(getattr(vad, "preroll_ms", 120) / FRAME_MS))
    endpoint_ms = getattr(vad, "endpoint_ms", SILENCE_MS)
    elapsed = silence = 0
    async with aclosing(source.frames()) as frames:
        try:
            async with asyncio.timeout(WINDOW_S):
                async for frame in frames:
                    voiced = vad.is_speech(frame, RATE)
                    if capture.levels is not None:
                        capture.levels.add(frame, guard=False, voiced=voiced)
                    elapsed += FRAME_MS
                    if ambient:
                        speaking = voiced if ambient_vad is vad else ambient_vad.is_speech(frame, RATE)
                        ambient_pause = 0 if speaking else ambient_pause + FRAME_MS
                        if ambient_pause >= AMBIENT_PAUSE_MS:
                            ambient = False
                            reset = getattr(vad, "reset", None)
                            if reset is not None:
                                reset()
                        if elapsed >= WINDOW_S * 1000:
                            break
                        continue
                    if capture.guard_done is not None:
                        capture.guard_done.set()
                    if voiced:
                        if not capture.speech_ms:
                            pcm.extend(b"".join(preroll))
                        capture.speech_ms += FRAME_MS
                        silence = 0
                    elif capture.speech_ms:
                        silence += FRAME_MS
                    if capture.speech_ms:
                        pcm.extend(frame)
                    else:
                        preroll.append(frame)
                    if silence >= endpoint_ms or elapsed >= WINDOW_S * 1000:
                        break
        except TimeoutError:
            pass
    capture.ambient = ambient and elapsed > ambient_pause
    if capture.ambient:
        capture.speech_ms = prior_speech
    return bytes(pcm)


@dataclass(frozen=True)
class Reply:
    transcript: str
    word_count: int
    intent: str | None
    keywords: list[str]
    recognition_ms: int


class Voice:
    def __init__(self, service):
        self.service = service
        self.settings = service.settings
        self.store = service.store
        self.cache = configured_cache(service.voice_profiles.settings)
        self.selftest_cache = VoiceCache(SELFTEST_VOICE, configured_cache(self.settings, "voicestudio").path / "selftest")
        self.required_texts = phrases(self.settings)
        self.source = self.vad = self.recognizer = None
        self.input_reason = "disabled" if self.settings.voice_input == "none" else None
        self.loader = self.task = self.stop = self.decision_id = None
        self.closing = False
        self.audio_gate = asyncio.Lock()

    def permission(self):
        return microphone_permission() if self.settings.voice_input == "mac" and sys.platform == "darwin" else "unavailable"

    def start(self):
        for row in self.store.unfinished_voice_windows():
            data = json.loads(row["payload"])
            window = VoiceWindow(data["window_id"], data["decision_id"], row["session_id"], data["started_ms"])
            self.event("ended", window, ended_ms=self.store.clock(), speech_detected=False,
                       speech_ms=None, word_count=None, reason="error", error="Voice window interrupted.")
        if self.settings.voice_input != "none":
            self.loader = asyncio.create_task(self.prepare())

    async def prepare(self):
        if self.settings.voice_input == "mac" and sys.platform != "darwin":
            self.input_reason = "unsupported_platform"
            return
        try:
            if self.settings.voice_input == "mac":
                import sounddevice

                self.source = MacAudio(sounddevice)
            else:
                if self.settings.voice_board_agc:
                    import webrtcvad  # noqa: F401

                self.source = BoardAudio(self.service)
            import sherpa_onnx
        except (ImportError, OSError):
            self.input_reason = "missing_voice_dependencies"
            return
        if not Path(self.settings.voice_vad_model).is_file():
            self.input_reason = "silero_model_missing"
            return
        try:
            self.vad = await asyncio.to_thread(Silero, sherpa_onnx, self.settings)
        except (RuntimeError, ValueError, OSError, TypeError):
            self.input_reason = "silero_load_failed"
            return
        files = model_files()
        if files is None:
            self.input_reason = "parakeet_cache_missing"
            return
        try:
            self.recognizer = await asyncio.to_thread(Parakeet, sherpa_onnx, files)
        except (RuntimeError, ValueError, OSError, TypeError):
            self.input_reason = "parakeet_load_failed"
            return
        if self.service.agent.mode == "live" and self.permission() not in ("denied", "restricted"):
            self.source.set_persistent(True)

    def health(self):
        manifest = self.cache.manifest()
        ready = sum(self.cache.read(text, manifest) is not None for text in self.required_texts) if manifest else 0
        permission = self.permission()
        board = self.source if isinstance(self.source, BoardAudio) else None
        reason = (board.error if board else None) or self.input_reason
        if permission in ("denied", "restricted"):
            reason = "microphone_permission_denied"
        elif reason is None and self.service.agent.mode == "baseline":
            reason = "baseline"
        elif reason is None and self.recognizer is None:
            reason = "loading"
        return VoiceHealth(
            dialogue=self.service.voice_dialogue.health(), wake=self.service.wake.health(),
            conversation=self.service.voice_conversation.health(),
            selection=self.service.voice_profiles.current,
            playback_enabled=self.settings.voice_enabled, cache_ready=ready == len(self.required_texts),
            clips_ready=ready, clips_required=len(self.required_texts), input=self.settings.voice_input,
            board_mic_connected=board.connected if board else None,
            recognition_model_ready=self.recognizer is not None, microphone_permission=permission, input_reason=reason,
        )

    def pending(self, decision_id):
        decision = self.service.decision(decision_id)
        return decision is not None and not decision.feedback_answered

    def offer(self, decision_id, name, receipts):
        if (self.closing or self.settings.voice_input == "none" or not self.source or not self.recognizer
                or self.permission() in ("denied", "restricted")
                or self.service.voice_conversation.active is not None
                or self.service.voice_dialogue.active is not None or self.service.agent.mode != "live" or self.task is not None
                or not any(receipt.result == "ok" for receipt in receipts)
                or not self.pending(decision_id)):
            return
        self.stop = asyncio.Event()
        self.decision_id = decision_id
        self.task = asyncio.create_task(self.run(decision_id, name))

    def cancel(self, decision_id):
        if decision_id == self.decision_id and self.stop is not None:
            self.stop.set()

    async def close(self):
        if self.closing:
            return
        self.closing = True
        for task in (self.loader, self.task):
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        if isinstance(self.source, BufferedAudio):
            await self.source.close()

    def speech_detector(self, *, silence_ms=None):
        return self.vad.detector(silence_ms=silence_ms) if isinstance(self.vad, Silero) else self.vad

    async def record(self, capture):
        ambient = (self.vad.detector(ambient=True)
                   if isinstance(self.vad, Silero) and self.settings.voice_ambient_ms else None)
        return await collect(self.source, self.speech_detector(), capture, self.settings.voice_ambient_ms,
                             self.settings.voice_ambient_speech_ms, ambient_vad=ambient)

    def contains_speech(self, pcm):
        frame_bytes = FRAME_SAMPLES * 2
        vad = self.speech_detector()
        return vad is not None and any(
            vad.is_speech(pcm[start:start + frame_bytes], RATE)
            for start in range(0, len(pcm) - frame_bytes + 1, frame_bytes)
        )

    async def listen_for_feedback(self, capture):
        stop = asyncio.create_task(self.stop.wait())
        take = asyncio.create_task(self.record(capture))
        try:
            await asyncio.wait((take, stop), return_when=asyncio.FIRST_COMPLETED)
            if stop.done():
                return b""
            return take.result()
        finally:
            take.cancel()
            stop.cancel()
            await asyncio.gather(take, stop, return_exceptions=True)

    def event(self, phase, window, *, transcript=None, **metadata):
        if self.store.db.execute("SELECT 1 FROM sessions WHERE session_id=?", (window.session_id,)).fetchone() is None:
            return
        data = {"phase": phase, "window_id": window.id, "decision_id": window.decision_id,
                "started_ms": window.started_ms, **metadata}
        seq = self.store.add_stream("voice_window", data, session_id=window.session_id)
        if transcript is not None:
            self.store.add_live_transcript(seq, transcript)

    async def display(self, decision_id, lines, hold_s):
        params = DisplayParams(lines=lines, hold_s=hold_s).model_dump()
        await self.service.actions.run_group(uuid4().hex, [Plan("display", params, "\n".join(lines))], decision_id)

    async def respond(self, decision_id, name, intent):
        plans = []
        if intent != "unknown":
            line = "OK" if intent == "accept" else "Later"
            params = DisplayParams(lines=[line]).model_dump()
            plans.append(Plan("display", params, line))
        ventilation_accepted = name == "ventilate" and intent == "accept"
        if self.settings.voice_enabled:
            if ventilation_accepted or intent == "wait":
                text = self.service.voice_commands.phrase("accept" if ventilation_accepted else "decline")
                plans.append(self.service.actions.voice(text))
            else:
                text = REPLIES[intent]
                plans.append(Plan("voice", {"text": text, "volume": self.settings.voice_volume}, text))
        if ventilation_accepted:
            plans.append(Plan("display", {"expression": "happy", "hold_s": 1}, "happy"))
        if plans:
            await self.service.actions.run_group(uuid4().hex, plans, decision_id)

    async def interpret(self, pcm, capture):
        start = time.monotonic()
        transcript = await asyncio.to_thread(self.recognizer.recognize, pcm)
        tokens = words(transcript)
        if not tokens:
            intent, keywords = None, []
        elif capture.speech_ms > self.settings.voice_max_speech_ms:
            intent, keywords = "unknown", []
        else:
            intent, keywords = match_intent(
                tokens, max_words=self.settings.voice_max_words,
                short_reply_max_words=self.settings.voice_single_word_max_words,
            )
            classifier = self.service.voice_commands.classifier
            if intent == "unknown" and classifier.neighbors is not None:
                recognized, _ = await classifier.classify(transcript)
                intent = {"accept": "accept", "decline": "wait"}.get(recognized, "unknown")
        return Reply(transcript, len(tokens), intent, keywords, round((time.monotonic() - start) * 1000))

    async def selftest(self, volume):
        if (self.closing or self.task is not None or self.service.voice_dialogue.active is not None
                or self.service.voice_conversation.active is not None
                or self.service.session_id or self.service.actions.active_groups):
            raise ValueError("Voice selftest requires an idle service")
        if not self.source or not self.recognizer or self.permission() in ("denied", "restricted"):
            raise ValueError("Voice selftest requires an authorized microphone and ready recognizer")
        if issue := self.service.actions.board_error():
            raise ValueError(f"Voice selftest board unavailable ({issue})")
        if "speaker" not in self.service.actions.initialized_targets():
            raise ValueError("Voice selftest requires an initialized board speaker")
        clips = [(text, expected, self.selftest_cache.read(text)) for text, expected in SELFTEST_PHRASES]
        if any(pcm is None for _, _, pcm in clips):
            raise ValueError("Run sm voice build --provider voicestudio to prepare the Demo Voice selftest clips")

        self.task = asyncio.create_task(self.run_selftest(clips, volume))
        try:
            return await self.task
        finally:
            self.task = None

    async def run_selftest(self, clips, volume):
        results = []
        async with self.audio_gate, httpx.AsyncClient(timeout=TIMEOUT_SECONDS, trust_env=False) as client:
            for text, expected, raw in clips:
                results.append(await self.selftest_clip(client, text, expected, raw, volume))
        return VoiceSelftestResult(passed=all(clip.passed for clip in results), clips=results)

    async def selftest_clip(self, client, text, expected, raw, volume):
        capture = Capture(guard_done=asyncio.Event(), levels=AudioLevels())
        recording = asyncio.create_task(self.record(capture))
        guard = asyncio.create_task(capture.guard_done.wait())
        playback_ended = None
        error = None
        reply = None
        try:
            await asyncio.wait((recording, guard), return_when=asyncio.FIRST_COMPLETED)
            if capture.guard_done.is_set() and not recording.done():
                plan = Plan("voice", {"text": text, "volume": volume}, text, transform_voice=False)
                result, error, _ = await self.service.actions.send(client, uuid4().hex, plan, voice_pcm=raw)
                if result == "ok":
                    playback_ended = time.monotonic()
                else:
                    error = error or "Selftest playback failed."
            pcm = await recording if error is None else b""
            if capture.speech_ms and not capture.ambient and playback_ended is not None:
                reply = await self.interpret(pcm, capture)
            if not capture.ambient and playback_ended is None and error is None:
                error = "The microphone stopped before playback."
        except BoardMicError as issue:
            error = str(issue)
        except Exception:
            error = "Selftest capture or recognition failed."
        finally:
            guard.cancel()
            recording.cancel()
            await asyncio.gather(guard, recording, return_exceptions=True)
        intent = reply.intent if reply else None
        if error:
            reason = "error"
        elif capture.ambient:
            reason = "ambient"
        elif intent is None:
            reason = "silence"
        else:
            reason = "unknown" if intent == "unknown" else "answered"
        return VoiceSelftestClip(
            expected=expected, intent=intent, passed=reason == "answered" and intent == expected, reason=reason,
            word_count=reply.word_count if reply else None, speech_ms=capture.speech_ms,
            after_playback_ms=round((time.monotonic() - playback_ended) * 1000) if playback_ended is not None else None,
            error=error, **capture.levels.report(),
        )

    async def finish_window(self, window):
        capture = Capture()
        word_count = None
        reason = "error"
        error = "Voice window interrupted."
        try:
            try:
                pcm = await self.listen_for_feedback(capture)
            except BoardMicError as issue:
                error = str(issue)
                if self.stop.is_set():
                    reason = "panel"
                return None
            except Exception:
                self.input_reason = "microphone_capture_failed"
                error = "Microphone capture failed."
                if self.stop.is_set():
                    reason = "panel"
                return None
            finally:
                ended = self.store.clock()
            self.input_reason = None
            if self.stop.is_set():
                reason = "panel"
                return None
            if capture.ambient:
                reason = "ambient"
                return None
            if not capture.speech_ms:
                reason = "silence"
                return None
            try:
                reply = await self.interpret(pcm, capture)
            except Exception:
                self.input_reason = "recognition_failed"
                error = "Speech recognition failed."
                if self.stop.is_set():
                    reason = "panel"
                return None
            if self.stop.is_set() or not self.pending(window.decision_id):
                reason = "panel"
                return None
            word_count = reply.word_count
            if reply.intent is None:
                reason = "silence"
                return None
            reason = "unknown" if reply.intent == "unknown" else "answered"
        finally:
            metadata = {"error": error} if reason == "error" else {}
            self.event("ended", window, ended_ms=ended, speech_detected=bool(capture.speech_ms),
                       word_count=word_count, speech_ms=capture.speech_ms, reason=reason, **metadata)

        if reason == "answered":
            self.service.feedback(reply.intent, decision_id=window.decision_id, correct_state=None, source="voice",
                                  word_count=word_count, speech_ms=capture.speech_ms)
        self.event("result", window, transcript=reply.transcript, ended_ms=ended, speech_detected=True,
                   intent=reply.intent, keywords=reply.keywords, recognition_ms=reply.recognition_ms,
                   word_count=word_count, speech_ms=capture.speech_ms)
        return reply.intent

    async def run(self, decision_id, name):
        show = None
        try:
            try:
                await asyncio.wait_for(self.stop.wait(), PAUSE_S)
                return
            except TimeoutError:
                pass
            if not self.pending(decision_id):
                return
            decision = self.service.decision(decision_id)
            display = self.settings.action_map[name].display
            top = display.lines[0] if display and display.lines else ""
            async with self.audio_gate:
                if self.stop.is_set() or not self.pending(decision_id):
                    return
                window = VoiceWindow(uuid4().hex, decision_id, decision.session_id, self.store.clock())
                self.event("started", window)
                show = asyncio.create_task(
                    self.display(decision_id, [top, "Listening..."], display.hold_s if display else WINDOW_S),
                )
                intent = await self.finish_window(window)
            if intent is None:
                return
            await show
            await self.respond(decision_id, name, intent)
        except asyncio.CancelledError:
            if show is not None:
                show.cancel()
                await asyncio.gather(show, return_exceptions=True)
                show = None
            raise
        finally:
            try:
                if show is not None:
                    await show
            finally:
                self.task = self.decision_id = self.stop = None
