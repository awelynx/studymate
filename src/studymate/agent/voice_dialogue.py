"""Push-to-talk, conversational turns and half-duplex speech playback."""

import asyncio
from contextlib import aclosing, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
import time
from uuid import uuid4

import httpx

from .actions import Plan, TIMEOUT_SECONDS
from .board_audio import BoardMicError
from .chat import DialogueUnavailable
from .service_types import ActiveVoiceTurn, VoiceDialogueHealth, VoiceTurnId
from .voice_cache import FILLERS, VOICE_ERROR, VoiceCache
from .voice_cloud import CloudDialogue
from .voice_commands import IntentState
from .voice_input import WINDOW_S, Capture
from .voice_kokoro import KokoroSynth
from .voice_model import VOICE_MODELS, limit_spoken_sentence, sentences, take_sentence
from .voice_realtime import RealtimeError
from .voice_synth import VoiceSynth
from .voice_session import UNVERIFIED, spoken_action_claims

PTT_SECONDS = 20
MAX_TURNS = 4
LOG = logging.getLogger(__name__)


def timestamp(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(timespec="minutes") if ms is not None else "ongoing"


def context_for(service, previous):
    snap = service.snapshot(include_perception=False)
    state = snap.state
    current = f"Current status: {snap.phase or 'no session'}. Recognised state: {state.get('state', 'unknown')}."
    if snap.session_id:
        active_minutes = state.get("continuous_ms", 0) / 60_000
        goal = state.get("goal_ms")
        current += f" Started {timestamp(snap.started_ms)}. Elapsed study: {active_minutes:.1f} minutes."
        if goal is not None:
            current += f" Goal: {goal / 60_000:g} minutes."
        if snap.note:
            current += f" Note: {snap.note[:100]}."
    for key, label, units in (("co2_ppm", "CO2", "ppm"), ("temperature_c", "temperature", "C"),
                              ("humidity_pct", "humidity", "%")):
        if state.get(key) is not None:
            current += f" {label}: {state[key]} {units}."
    today = "; ".join(
        f"{timestamp(item['started_ms'])} to {timestamp(item['ended_ms'])}, goal {item['goal_minutes']} minutes"
        for item in service.today()[-4:]
    )
    recent = ""
    if snap.session_id:
        decisions = service.decisions(snap.session_id)
        for decision in reversed(decisions):
            if decision.emitted:
                recent = f" Last suggestion: {decision.variant or decision.action}. Answer: {decision.feedback or 'none'}."
                break
    _, profile = service.profile.context(snap.session_id)
    base = f"{current}\nToday's sessions (UTC): {today or 'none'}.{recent}\n"
    prior = f"Previous exchange: {previous[0][:140]} / {previous[1][:140]}.\n" if previous else ""
    return (base + prior + "Profile notes: " + (profile or "none"))[:1500]


@dataclass
class Turn:
    id: str
    chain_id: str
    round: int
    trigger: str
    chat_id: int | None = None
    timings: dict = field(default_factory=dict)
    spoken: list[str] = field(default_factory=list)
    cloud: dict | None = None
    wake_pcm: asyncio.Future | None = None


class TurnFailure(Exception):
    pass


class VoiceDialogue:
    def __init__(self, service):
        self.service = service
        self.settings = service.settings
        backend = VOICE_MODELS.get(self.settings.voice_llm)
        self.model = backend(self.settings) if backend else None
        self.cloud = CloudDialogue(self) if self.settings.voice_llm == "openai_realtime" else None
        profiles = service.voice_profiles
        self.synth = (KokoroSynth if profiles.settings.voice_provider == "kokoro" else VoiceSynth)(profiles.settings)
        if profiles.profile_id is not None:
            self.synth.profile_id = profiles.profile_id
        self.synth_gate = asyncio.Lock()
        self.intent_state = IntentState()
        self.use_cache(service.voice.cache)
        self.active = self.press_id = self.release = self.loader = None
        self.current: ActiveVoiceTurn | None = None
        self.chains = set()
        self.playing = set()
        self.reason = "disabled" if self.settings.voice_llm == "none" else "starting"
        self.filler = 0
        self.closing = False

    @property
    def synth_unavailable(self):
        provider = self.service.voice_profiles.local.provider
        return "kokoro_unavailable" if provider == "kokoro" else "voicestudio_unavailable"

    def use_cache(self, cache):
        self.cache = cache if cache.provider == "openai" else VoiceCache(
            cache.name, cache.path / "dialogue", provider=cache.provider, words_per_second=cache.words_per_second,
        )

    def start_service(self):
        if self.cloud:
            self.cloud.start()
        if self.cloud or self.model is not None:
            self.loader = asyncio.create_task(self.load())

    async def load(self):
        try:
            if self.settings.voice_input == "none":
                self.reason = "voice_input_unavailable"
                return
            if self.service.voice.loader is not None:
                await self.service.voice.loader
            recognizer_needed = self.cloud is None or not self.cloud.audio_input
            if not self.service.voice.source or (recognizer_needed and not self.service.voice.recognizer):
                self.reason = "voice_input_unavailable"
                return
            await self.service.voice_commands.classifier.prepare()
            if not self.cloud:
                await self.ensure_synth()
            self.reason = None
        except Exception:
            self.reason = "voice_input_unavailable" if self.cloud else self.synth_unavailable

    def health(self):
        reason = self.reason
        if self.cloud and (cloud_reason := self.cloud.reason()):
            reason = cloud_reason
        elif self.settings.voice_llm != "none" and self.service.voice.permission() in ("denied", "restricted"):
            reason = "microphone_permission_denied"
        elif reason is None and not self.cloud and not self.synth.ready:
            reason = self.synth_unavailable
        return VoiceDialogueHealth(
            backend=self.settings.voice_llm, model=self.cloud.model if self.cloud else self.settings.voice_llm_model if self.model else None,
            available=reason is None and not self.closing, reason=reason, active=self.current,
            provider="openai" if self.cloud else "local", cloud_audio=bool(self.cloud and self.cloud.audio_input),
            cloud_today_estimated_usd=self.cloud.spent() if self.cloud else None,
            cloud_daily_usd_cap=self.settings.voice_cloud_daily_usd_cap if self.cloud else None,
        )

    async def close(self):
        if self.closing:
            return
        self.closing = True
        for task in (self.active, self.loader):
            if task is not None:
                task.cancel()
        jobs = list(self.chains)
        if self.loader is not None:
            jobs.append(self.loader)
        await asyncio.gather(*jobs, return_exceptions=True)
        for task in list(self.playing):
            task.cancel()
        await asyncio.gather(*self.playing, return_exceptions=True)
        await self.synth.close()
        if self.cloud:
            await self.cloud.close()

    def emit(self, turn, phase, *, ts_ms=None, **fields):
        now = self.service.store.clock() if ts_ms is None else ts_ms
        self.service.store.add_stream(
            "voice_turn",
            {"voice_turn_id": turn.id, "chain_id": turn.chain_id, "round": turn.round, "trigger": turn.trigger,
             "phase": phase, "chat_turn_id": turn.chat_id, "timings": turn.timings, **fields},
            session_id=self.service.session_id, ts_ms=now,
        )
        if phase == "started" or (self.current is not None and self.current.voice_turn_id == turn.id):
            deadline = now + int(WINDOW_S * 1000) if turn.trigger == "followup" and phase == "listening" else None
            self.current = None if phase in ("ended", "cancelled", "error") else ActiveVoiceTurn(
                voice_turn_id=turn.id, chain_id=turn.chain_id, round=turn.round, trigger=turn.trigger,
                phase=phase, phase_ts_ms=now, followup_deadline_ms=deadline,
            )

    def mark(self, turn, name, phase, **fields):
        now = self.service.store.clock()
        turn.timings[name] = now
        self.emit(turn, phase, ts_ms=now, **fields)

    def start(self):
        if self.service.voice_conversation.active is not None:
            raise DialogueUnavailable("conversation_active")
        started_ms = self.service.store.clock()
        if self.service.chat.active is not None:
            raise DialogueUnavailable("chat_busy")
        microphone = self.service.voice
        status = self.health()
        if not status.available:
            reason = status.reason
            if reason == "disabled":
                reason = "voice_dialogue_disabled"
            elif reason == "starting":
                reason = self.synth_unavailable if not self.cloud and microphone.source and microphone.recognizer else "voice_input_unavailable"
            raise DialogueUnavailable(reason or self.synth_unavailable)
        if microphone.task is not None and microphone.decision_id is None:
            raise DialogueUnavailable("selftest_active")
        microphone.cancel(microphone.decision_id)
        interrupted = tuple(self.chains)
        if self.active is not None:
            self.active.cancel()
        self.press_id = uuid4().hex
        self.release = asyncio.Event()
        initial = Turn(self.press_id, self.press_id, 1, "ptt", timings={"started_ms": started_ms})
        self.schedule(initial, self.release, interrupted)
        return VoiceTurnId(voice_turn_id=self.press_id)

    def start_wake(self, pcm, *, started_ms):
        if self.service.voice_conversation.active is not None:
            raise DialogueUnavailable("conversation_active")
        identifier = uuid4().hex
        initial = Turn(identifier, identifier, 1, "wake", timings={"started_ms": started_ms}, wake_pcm=pcm)
        self.schedule(initial, None, ())
        return initial

    def schedule(self, initial, release, interrupted):
        self.emit(initial, "started")
        self.active = asyncio.create_task(self.chain(initial, release, interrupted))
        self.chains.add(self.active)
        self.active.add_done_callback(lambda task: self.chain_finished(initial, task))

    def stop(self, voice_turn_id=None):
        if self.service.voice_conversation.active is not None:
            raise DialogueUnavailable("conversation_active")
        if (self.release is None or self.release.is_set()
                or (voice_turn_id is not None and voice_turn_id != self.press_id)):
            raise DialogueUnavailable("no_active_turn")
        self.release.set()
        return VoiceTurnId(voice_turn_id=self.press_id)

    def chain_finished(self, initial, task):
        self.chains.discard(task)
        # A press can be cancelled before its coroutine reaches one_turn.
        if "finished_ms" not in initial.timings:
            self.mark(initial, "finished_ms", "cancelled", reason=None)
        if self.active is task:
            self.active = self.press_id = self.release = None
            self.service.wake.dialogue_finished()

    async def chain(self, initial, release, interrupted):
        if interrupted:
            await asyncio.shield(asyncio.gather(*interrupted, return_exceptions=True))
        try:
            previous = await self.one_turn(initial, release, None)
            for index in range(2, MAX_TURNS + 1):
                if previous is None or (self.cloud and self.cloud.capped()):
                    return
                turn = Turn(uuid4().hex, initial.chain_id, index, "followup")
                previous = await self.one_turn(turn, None, previous)
        finally:
            if self.cloud and self.cloud.pool:
                await self.cloud.pool.recycle()

    async def push_to_talk(self, release):
        pcm = bytearray()

        async def read_frames():
            async with aclosing(self.service.voice.source.frames()) as frames:
                async for frame in frames:
                    pcm.extend(frame)
                    if len(pcm) >= PTT_SECONDS * 32_000:
                        return

        if not release.is_set():
            reader = asyncio.create_task(read_frames())
            stop = asyncio.create_task(release.wait())
            try:
                done, _ = await asyncio.wait((reader, stop), timeout=PTT_SECONDS, return_when=asyncio.FIRST_COMPLETED)
                if reader in done:
                    reader.result()
            finally:
                reader.cancel()
                stop.cancel()
                await asyncio.gather(reader, stop, return_exceptions=True)
        return bytes(pcm)

    async def capture(self, turn, release):
        if turn.wake_pcm is not None:
            self.emit(turn, "listening")
            pcm = await turn.wake_pcm
            self.mark(turn, "capture_ended_ms", "captured")
            return pcm, "silence"
        voice = self.service.voice
        async with voice.audio_gate:
            opened_ms = self.service.store.clock()
            if turn.trigger == "followup":
                turn.timings["started_ms"] = opened_ms
                self.emit(turn, "started", ts_ms=opened_ms)
            self.emit(turn, "listening", ts_ms=opened_ms)
            if release is not None:
                try:
                    pcm = await self.push_to_talk(release)
                finally:
                    if self.release is release:
                        self.press_id = self.release = None
            else:
                capture = Capture()
                pcm = await voice.record(capture)
                if capture.ambient or not capture.speech_ms:
                    self.mark(turn, "capture_ended_ms", "captured")
                    return None, "ambient" if capture.ambient else "silence"
        self.mark(turn, "capture_ended_ms", "captured")
        return pcm, "silence"

    async def recognize(self, turn, pcm):
        voice = self.service.voice
        start = time.monotonic()
        try:
            transcript = (await asyncio.to_thread(voice.recognizer.recognize, pcm)).strip()
        except Exception:
            raise TurnFailure("recognition_failed") from None
        turn.timings["recognition_elapsed_ms"] = round((time.monotonic() - start) * 1000)
        return transcript

    async def board(self, text, raw, *, display=False):
        action = self.service.actions
        kind = "display" if display else "voice"
        params = {"lines": ["StudyMate", "Thinking..."], "hold_s": 6} if display else {
            "text": text, "volume": self.settings.voice_volume,
        }
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS, trust_env=False) as client:
            plan = Plan(kind, params, text, transform_voice=False)
            result, error, _ = await action.send(client, uuid4().hex, plan, voice_pcm=raw)
        if result != "ok":
            LOG.warning("Main-board %s request failed: %s", kind, error or result)
        return result == "ok"

    async def speak(self, turn, text, raw, stage, *, effect=None):
        if raw is None:
            raise TurnFailure("voice_clip_missing")
        effect = self.service.voice_effect if effect is None else effect
        raw = await effect.apply(raw)

        started = False

        async def playback():
            nonlocal started
            async with self.service.voice.audio_gate:
                if stage == "filler":
                    with suppress(Exception):
                        await self.board("", None, display=True)
                    self.mark(turn, "filler_started_ms", "filler_started")
                elif stage in ("answer", "error"):
                    now = self.service.store.clock()
                    turn.timings.setdefault("playback_started_ms", now)
                    self.emit(turn, "playback_started", ts_ms=now, text=text)
                started = True
                try:
                    if not await self.board(text, raw):
                        raise TurnFailure("playback_failed")
                except Exception:
                    raise TurnFailure("playback_failed") from None

        playing = asyncio.create_task(playback())
        self.playing.add(playing)
        playing.add_done_callback(self.playing.discard)
        # Keep the board audio gate held through the receipt even if the dialogue is interrupted.
        try:
            await asyncio.shield(playing)
        except asyncio.CancelledError:
            if not started:
                playing.cancel()
                await asyncio.gather(playing, return_exceptions=True)
            elif not playing.done():
                playing.add_done_callback(lambda job: job.exception() if not job.cancelled() else None)
            raise

    async def ensure_synth(self):
        async with self.synth_gate:
            if not self.synth.ready:
                await self.synth.start()

    async def synthesize_live(self, text, *, segmented=False, steps=None):
        async with self.synth_gate:
            if not self.synth.ready:
                await self.synth.start()
            options = {"segmented": True} if segmented else {}
            if steps is not None and self.service.voice_profiles.local.provider != "kokoro":
                options["steps"] = steps
            return await self.synth.synthesize(text, **options)

    async def synthesize(self, text):
        if pcm := self.cache.read(text) or self.service.voice.cache.read(text):
            return pcm
        return await self.synthesize_live(text)

    async def speak_intent(self, turn, reply):
        while reply:
            sentence, reply = take_sentence(reply, final=True)
            if sentence:
                effect = self.service.voice_effect
                try:
                    pcm = await self.synthesize(sentence)
                except Exception:
                    raise TurnFailure("synthesis_failed") from None
                await self.speak(turn, sentence, pcm, "answer", effect=effect)
                turn.spoken.append(sentence)
        await self.service.voice_commands.play_cue(self.intent_state)

    async def prepare_replies(self, turn, context, transcript, queue):
        try:
            async with aclosing(sentences(self.model, context, transcript)) as stream:
                async for sentence in stream:
                    if "first_sentence_ms" not in turn.timings:
                        self.mark(turn, "first_sentence_ms", "first_sentence")
                    spoken = limit_spoken_sentence(sentence)
                    if spoken != sentence:
                        self.emit(turn, "truncated")
                    if spoken is None:
                        break
                    if spoken_action_claims(spoken):
                        spoken = UNVERIFIED
                    effect = self.service.voice_effect
                    try:
                        pcm = await self.synthesize_live(spoken)
                    except Exception:
                        raise TurnFailure("synthesis_failed") from None
                    if pcm is None:
                        self.emit(turn, "truncated")
                        break
                    turn.timings.setdefault("synthesized_ms", []).append(self.service.store.clock())
                    self.emit(turn, "synthesized")
                    queue.put_nowait((spoken, pcm, effect))
        except Exception as error:
            queue.put_nowait(error if isinstance(error, TurnFailure) else TurnFailure("model_failed"))
        finally:
            queue.put_nowait(None)

    async def generated(self, turn, transcript, previous):
        filler = FILLERS[self.filler % len(FILLERS)]
        self.filler += 1
        context = context_for(self.service, previous)
        queue = asyncio.Queue()
        padding = asyncio.create_task(self.speak(turn, filler, self.cache.read(filler), "filler"))
        producer = asyncio.create_task(self.prepare_replies(turn, context, transcript, queue))
        try:
            await padding
            while (reply := await queue.get()) is not None:
                if isinstance(reply, Exception):
                    raise reply
                sentence, pcm, effect = reply
                await self.speak(turn, sentence, pcm, "answer", effect=effect)
                turn.spoken.append(sentence)
            if not turn.spoken:
                raise TurnFailure("no_playable_sentence")
        finally:
            padding.cancel()
            producer.cancel()
            await asyncio.gather(padding, producer, return_exceptions=True)

    async def one_turn(self, turn, release, previous):
        final = "ended"
        reason = None
        transcript = None
        try:
            pcm, reason = await self.capture(turn, release)
            if not pcm:
                return None
            if self.cloud:
                if (self.cloud.audio_input and self.service.voice.recognizer is not None
                        and self.service.voice_commands.classifier.neighbors is not None):
                    transcript = await self.recognize(turn, pcm)
                    if reply := await self.service.voice_commands.reply(transcript, self.intent_state):
                        self.cloud.record_transcript(turn, transcript)
                        reason = None
                        await self.speak_intent(turn, reply)
                        return transcript, " ".join(turn.spoken)
                outcome = await self.cloud.run_turn(turn, pcm)
                if outcome is not None:
                    reason = None
                return outcome
            transcript = await self.recognize(turn, pcm)
            if not transcript:
                return None
            reason = None
            turn.chat_id = self.service.chat.open_turn(transcript, source="voice")
            self.emit(turn, "transcribed", text=transcript)
            if reply := await self.service.voice_commands.reply(transcript, self.intent_state):
                await self.speak_intent(turn, reply)
            else:
                await self.generated(turn, transcript, previous)
            return transcript, " ".join(turn.spoken)
        except asyncio.CancelledError:
            final = "cancelled"
            raise
        except Exception as error:
            final, reason = "error", str(error) if isinstance(error, (TurnFailure, RealtimeError, BoardMicError)) else "voice_turn_failed"
            with suppress(Exception):
                await self.speak(turn, VOICE_ERROR, self.cache.read(VOICE_ERROR), "error")
                turn.spoken.append(VOICE_ERROR)
            return None
        finally:
            turn.timings["finished_ms"] = self.service.store.clock()
            if turn.chat_id is not None:
                chat_phase = {"ended": "chat_end", "cancelled": "chat_cancel", "error": "chat_error"}[final]
                with self.service.store.transaction():
                    reply = " ".join(turn.spoken) or None
                    self.service.chat.finish(turn.chat_id, chat_phase, {
                        "reply": reply, "source": "voice", "code": reason, "reason": reason,
                        "voice_turn_id": turn.id, "trigger": turn.trigger, "timings": turn.timings,
                        "estimated_usd": turn.cloud.get("estimated_usd") if turn.cloud else None,
                    })
            if "started_ms" in turn.timings:
                self.emit(turn, final, ts_ms=turn.timings["finished_ms"], reason=reason, **(turn.cloud or {}))
