"""Discover and apply saved local and Realtime voices, and play previews."""

import asyncio
from collections import Counter
from contextlib import aclosing
import logging
import time
from typing import get_args
from uuid import uuid4

import httpx

from .chat import DialogueUnavailable
from .service_types import RealtimeVoice, VoiceOption, VoiceOptions, VoicePreviewResult, VoiceSelection, VoiceSelectionResult
from .voice_cache import configured_cache, validate_pcm
from .voice_kokoro import KokoroSynth, english_speakers
from .voice_realtime import RealtimeError, render_texts, require_key
from .voice_synth import VoiceSynth

LOG = logging.getLogger(__name__)
PREVIEW_TEXT = "Ready when you are."


class VoiceProfiles:
    def __init__(self, service):
        self.service = service
        self.defaults = service.settings
        self.gate = asyncio.Lock()
        self.preview_gate = asyncio.Lock()
        self.warmer = None
        self.closing = False
        self.known = {"voicestudio": {}, "kokoro": {}}
        self.failed = set()
        row = service.db.execute("SELECT provider, voice, profile_id FROM voice_selection WHERE id=1").fetchone()
        cloud = service.db.execute("SELECT voice FROM voice_cloud_selection WHERE id=1").fetchone()
        self.persisted = row is not None
        self.profile_id = row["profile_id"] if row else None
        provider = self.defaults.voice_provider
        if row:
            self.local = VoiceSelection(provider=row["provider"], voice=row["voice"])
        elif provider == "kokoro":
            self.local = VoiceSelection(provider="kokoro", voice=self.defaults.voice_kokoro_voice)
        else:
            self.local = VoiceSelection(provider="voicestudio", voice=self.defaults.voice_name)
        self.current = self.local
        if cloud is not None or (row is None and provider == "openai"):
            self.current = VoiceSelection(provider="openai", voice=cloud["voice"] if cloud else self.defaults.voice_realtime_voice)
        # Preserve the configured fixed OpenAI cache for legacy deployments.
        self.settings = self.defaults if row is None else self.settings_for(self.local)

    @property
    def realtime_voice(self):
        return self.current.voice if self.current.provider == "openai" else self.defaults.voice_realtime_voice

    def settings_for(self, selection):
        field = "voice_name" if selection.provider == "voicestudio" else "voice_kokoro_voice"
        return self.defaults.model_copy(update={"voice_provider": selection.provider, field: selection.voice})

    @staticmethod
    def unavailable(option, reason):
        return option.model_copy(update={"available": False, "unavailable_reason": reason})

    def cloud_catalog(self):
        reason = None
        try:
            require_key()
        except RealtimeError:
            reason = "cloud_engine_disabled"
        if self.defaults.voice_conversation_engine != "openai_realtime":
            reason = "cloud_engine_disabled"
        return {name: (VoiceOption(provider="openai", voice=name, label=name, available=reason is None,
                                   unavailable_reason=reason), None)
                for name in get_args(RealtimeVoice)}

    async def studio_catalog(self):
        backend = VoiceSynth(self.defaults)
        try:
            response = await backend.voices()
            profiles = [item for item in response["voices"] if item["type"] == "profile"]
            counts = Counter(item["name"] for item in profiles)
            ids = {item["voice_id"] for item in profiles}
            entries = {}
            for item in profiles:
                label, profile_id = item["name"], item["voice_id"]
                unique = label and counts[label] == 1 and label not in ids and item.get("addressable_by_name", True)
                option = VoiceOption(provider="voicestudio", voice=label if unique else profile_id,
                                     label=label, language=item.get("language"), available=True)
                entries[option.voice] = option, profile_id
            return entries
        finally:
            await backend.close()

    async def kokoro_catalog(self):
        speakers = await asyncio.to_thread(english_speakers, self.defaults.voice_kokoro_model_dir)
        return {name: (VoiceOption(provider="kokoro", voice=name, label=name,
                                   language="en-gb" if name.startswith("b") else "en-us", available=True), None)
                for name in sorted(speakers)}

    async def catalog(self, provider):
        if provider == "openai":
            return self.cloud_catalog(), None
        reason = None
        try:
            entries = await (self.studio_catalog() if provider == "voicestudio" else self.kokoro_catalog())
            if provider == "kokoro" and not entries:
                reason = "model_missing"
        except Exception as error:
            LOG.debug("Could not read the %s voice catalog", provider, exc_info=True)
            entries = {}
            reason = "model_missing" if provider == "kokoro" or isinstance(error, ImportError) else "engine_unreachable"

        known = self.known[provider]
        if self.local.provider == provider and self.local.voice not in known:
            option = VoiceOption(**self.local.model_dump(), label=self.local.voice, available=True)
            known[self.local.voice] = option, self.profile_id
        if reason == "model_missing" and provider == "kokoro" and not known:
            default = self.defaults.voice_kokoro_voice
            known[default] = VoiceOption(provider=provider, voice=default, label=default, available=True), None
        known.update(entries)
        result = {}
        for name, (option, profile_id) in known.items():
            unavailable = reason
            if unavailable is None and name not in entries:
                unavailable = "voice_deleted"
            if unavailable is None and (provider, name, profile_id) in self.failed:
                unavailable = "synthesis_failed"
            result[name] = self.unavailable(option, unavailable) if unavailable else option, profile_id
        return result, reason

    async def list(self):
        catalogs = await asyncio.gather(*(self.catalog(provider) for provider in ("voicestudio", "kokoro", "openai")))
        return VoiceOptions(voices=[option for entries, _ in catalogs for option, _ in entries.values()])

    async def option(self, request):
        if self.closing or request.provider not in ("voicestudio", "kokoro", "openai"):
            raise DialogueUnavailable("voice_provider_unavailable")
        selection = VoiceSelection(**request.model_dump())
        entries, reason = await self.catalog(selection.provider)
        if reason:
            raise DialogueUnavailable("voice_provider_unavailable")
        match = entries.get(selection.voice)
        if match is None:
            raise DialogueUnavailable("unknown_voice")
        option, profile_id = match
        if option.unavailable_reason == "cloud_engine_disabled":
            raise DialogueUnavailable("cloud_engine_disabled")
        if option.unavailable_reason == "voice_deleted":
            raise DialogueUnavailable("unknown_voice")
        # A new request may recover a voice whose previous synthesis failed.
        return selection, option.model_copy(update={"available": True, "unavailable_reason": None}), profile_id

    async def prepare_local(self, selection, profile_id):
        settings = self.settings_for(selection)
        synth = (KokoroSynth if selection.provider == "kokoro" else VoiceSynth)(settings)
        if profile_id is not None:
            synth.profile_id = profile_id
        try:
            await synth.start()
            return settings, synth
        except BaseException:
            await synth.close()
            raise

    def selection_result(self, option, seq=None):
        store = self.service.store
        return VoiceSelectionResult(**option.model_dump(), epoch=store.epoch,
                                    seq=store.latest_event_seq() if seq is None else seq)

    def record_selection(self, option, selection):
        if self.current != selection:
            return self.service.store.add_stream("voice_changed", option.model_dump())
        return None

    async def switch(self, request):
        async with self.gate:
            selection, option, profile_id = await self.option(request)
            if selection.provider == "openai":
                with self.service.store.transaction():
                    self.service.db.execute("INSERT INTO voice_cloud_selection VALUES(1,?) "
                                            "ON CONFLICT(id) DO UPDATE SET voice=excluded.voice", (selection.voice,))
                    seq = self.record_selection(option, selection)
                self.current = selection
                return self.selection_result(option, seq)

            dialogue = self.service.voice_dialogue
            failure = selection.provider, selection.voice, profile_id
            same_local = self.persisted and self.local == selection and self.profile_id == profile_id
            replacement = old = None
            try:
                if same_local:
                    await dialogue.ensure_synth()
                else:
                    settings, replacement = await self.prepare_local(selection, profile_id)
            except Exception:
                self.failed.add(failure)
                raise DialogueUnavailable("voice_unavailable") from None
            self.failed.discard(failure)
            try:
                if not same_local:
                    await self.stop_warmer()
                async with dialogue.synth_gate:
                    with self.service.store.transaction():
                        self.service.db.execute(
                            "INSERT INTO voice_selection VALUES(1,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                            "provider=excluded.provider,voice=excluded.voice,profile_id=excluded.profile_id",
                            (selection.provider, selection.voice, profile_id),
                        )
                        self.service.db.execute("DELETE FROM voice_cloud_selection WHERE id=1")
                        seq = self.record_selection(option, selection)
                    self.current = self.local = selection
                    self.profile_id = profile_id
                    self.persisted = True
                    if replacement is not None:
                        self.settings = settings
                        self.service.voice.cache = configured_cache(settings)
                        old, dialogue.synth = dialogue.synth, replacement
                        dialogue.use_cache(self.service.voice.cache)
                    result = self.selection_result(option, seq)
                if self.warmer is None or self.warmer.done():
                    self.start()
                return result
            finally:
                if replacement is not None:
                    await (old if old is not None else replacement).close()

    def check_preview(self):
        service = self.service
        if error := service.actions.board_error():
            raise DialogueUnavailable(error)
        if "speaker" not in service.actions.initialized_targets():
            raise DialogueUnavailable("not_initialized")
        if service.voice_conversation.active is not None:
            raise DialogueUnavailable("conversation_active")
        if service.voice.audio_gate.locked() or service.voice_dialogue.active is not None:
            raise DialogueUnavailable("voice_busy")

    async def preview(self, request):
        async with self.preview_gate:
            self.check_preview()
            selection, _, profile_id = await self.option(request)
            effect = self.service.voice_effect
            failure = selection.provider, selection.voice, profile_id
            try:
                pcm = await self.preview_pcm(selection, profile_id)
                validate_pcm(pcm)
            except DialogueUnavailable:
                raise
            except Exception:
                if selection.provider != "openai":
                    self.failed.add(failure)
                raise DialogueUnavailable("synthesis_failed") from None
            self.failed.discard(failure)
            self.check_preview()
            actions = self.service.actions
            plan = actions.voice(PREVIEW_TEXT)
            receipts = await actions.run_group(uuid4().hex, [plan], voice_pcm=pcm, voice_effect=effect)
            receipt = receipts[0] if receipts else None
            if receipt is None or receipt.result != "ok":
                raise DialogueUnavailable((receipt.error if receipt else None) or "playback_failed")
            return VoicePreviewResult(**selection.model_dump(), action_id=receipt.action_id)

    async def preview_pcm(self, selection, profile_id):
        if selection.provider == "openai":
            service = self.service
            day = service.date_of(service.store.clock(), service.zone_name).isoformat()
            if service.store.voice_cloud_total(day) >= self.defaults.voice_cloud_daily_usd_cap:
                raise DialogueUnavailable("cloud_cap_reached")
            async with aclosing(render_texts(selection.voice, (PREVIEW_TEXT,))) as clips:
                _, pcm, cost, _ = await anext(clips)
            service.store.voice_cloud_cost(uuid4().hex, "preview", day, cost)
            return pcm
        async with self.gate:
            if selection == self.local and profile_id == self.profile_id:
                return await self.service.voice_dialogue.synthesize(PREVIEW_TEXT)
        _, synth = await self.prepare_local(selection, profile_id)
        try:
            return await synth.synthesize(PREVIEW_TEXT)
        finally:
            await synth.close()

    def start(self):
        if self.persisted and self.defaults.voice_enabled and not self.closing:
            self.warmer = asyncio.create_task(self.warm())

    async def warm(self):
        voice = self.service.voice
        if all(voice.cache.read(text) for text in voice.required_texts):
            return
        try:
            dialogue = self.service.voice_dialogue
            await dialogue.ensure_synth()
            synth = dialogue.synth
            fingerprint = await synth.fingerprint()
            cache = configured_cache(self.settings, build=True)
            steps = self.defaults.voice_steps if self.local.provider == "voicestudio" else None
            options = {"steps": steps} if steps is not None else {}
            for text in voice.required_texts:
                if cache.read(text):
                    continue
                started = time.monotonic()
                try:
                    pcm = await synth.synthesize(text, **options)
                    if pcm is not None:
                        cache.remember(text, pcm, fingerprint, steps, round(time.monotonic() - started, 3))
                        voice.cache = cache
                        dialogue.use_cache(cache)
                except (httpx.HTTPError, OSError, ValueError, RuntimeError):
                    LOG.warning("Could not cache a fixed %s voice clip", self.local.provider)
        except Exception:
            LOG.warning("Could not prepare the selected %s voice cache", self.local.provider)

    async def stop_warmer(self):
        if self.warmer is not None:
            self.warmer.cancel()
            await asyncio.gather(self.warmer, return_exceptions=True)
            self.warmer = None

    async def close(self):
        self.closing = True
        async with self.gate:
            await self.stop_warmer()
