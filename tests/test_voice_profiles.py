import asyncio
from contextlib import asynccontextmanager
import struct
from uuid import uuid4

import httpx

from studymate.agent import voice_cache, voice_dialogue, voice_profiles
from studymate.agent.http_service import create_app
from studymate.agent.service_types import ServiceSettings
from test_hardware_actions import TOKEN, main_board


def test_voice_profiles_list_switch_resume_and_fill_cache(main_board, tmp_path, monkeypatch):
    pcm = {
        "雷塞": struct.pack("<hhhh", 100, 100, -200, -200) * 200,
        "af_heart": struct.pack("<hhhh", 300, 300, -400, -400) * 200,
    }
    profiles = [
        {"type": "profile", "voice_id": "one", "name": "雷塞", "language": "en"},
        {"type": "profile", "voice_id": "two", "name": "Other", "language": "es"},
        {"type": "profile", "voice_id": "three", "name": "Other", "language": "en"},
        {"type": "openai_alias", "voice_id": "alloy", "name": "Alloy"},
    ]
    monkeypatch.setattr(voice_cache, "CACHE", tmp_path / "voice")

    class Studio:
        ready = False
        profile_id = None

        def __init__(self, settings):
            self.settings = settings
            self.name = settings.voice_name if settings.voice_provider != "kokoro" else settings.voice_kokoro_voice

        async def voices(self):
            return {"voices": profiles}

        async def start(self):
            if self.name not in pcm:
                raise RuntimeError("fixture synthesis failed")
            self.ready = True

        async def close(self):
            self.ready = False

        async def fingerprint(self):
            await allow_warm.wait()
            return self.name

        async def synthesize(self, text, **kwargs):
            assert self.ready
            return pcm[self.name]

    for module in (voice_dialogue, voice_profiles):
        monkeypatch.setattr(module, "VoiceSynth", Studio)
        monkeypatch.setattr(module, "KokoroSynth", Studio)
    monkeypatch.setattr(voice_profiles, "english_speakers", lambda _: {"af_heart": 3, "bf_emma": 21})
    settings = ServiceSettings(main_url=main_board.url, camera_url=None, main_action_token=TOKEN,
                               environment_source="device", personal_source="http",
                               voice_enabled=True, voice_volume=1, decision_model_dir="missing")

    @asynccontextmanager
    async def running():
        app = create_app(tmp_path / "voice.sqlite", settings=settings, force_fake=True, mode="live")
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client, httpx.AsyncClient(trust_env=False) as wire:
            service = app.state.service
            await service.devices.read(wire, service.devices.main, "status")
            yield client, service

    async def switch(client, provider, voice):
        return await client.post("/voice/voice", json={"provider": provider, "voice": voice})

    async def run():
        async with running() as (client, service):
            assert (await client.get("/health")).json()["voice"]["selection"] == {
                "provider": "voicestudio", "voice": "雷塞",
            }
            catalog = (await client.get("/voice/voices")).json()["voices"]
            assert {(item["voice"], item["label"], item["language"]) for item in catalog if item["provider"] != "openai"} == {
                ("雷塞", "雷塞", "en"), ("two", "Other", "es"), ("three", "Other", "en"),
                ("af_heart", "af_heart", "en-us"), ("bf_emma", "bf_emma", "en-gb"),
            }
            profiles[0]["language"] = "ja"
            assert next(item for item in (await client.get("/voice/voices")).json()["voices"] if item["voice"] == "雷塞")["language"] == "ja"
            for provider, voice, code in (
                ("voicestudio", "missing", "unknown_voice"),
                ("voicestudio", "two", "voice_unavailable"),
                ("uninstalled", "no-voice", "voice_provider_unavailable"),
            ):
                failed = await switch(client, provider, voice)
                assert failed.status_code == 409 and failed.json()["detail"]["code"] == code

            initial = await switch(client, "voicestudio", "雷塞")
            assert initial.status_code == 200
            allow_warm.set()
            await asyncio.wait_for(service.voice_profiles.warmer, 3)
            original_cache = service.voice.cache
            text = service.settings.action_map["short_rest"].voice
            assert original_cache.read(text) == pcm["雷塞"]
            allow_warm.clear()

            switched = await switch(client, "kokoro", "af_heart")
            assert switched.status_code == 200
            voice_changed = [event for event in service.store.events_after(0) if event.kind == "voice_changed"]
            reply = switched.json()
            event, = voice_changed
            assert (event.epoch, event.seq) == (reply.pop("epoch"), reply.pop("seq"))
            assert event.data == reply
            health = (await client.get("/health")).json()
            assert health["voice"]["selection"] == {"provider": "kokoro", "voice": "af_heart"}
            assert not health["voice"]["cache_ready"] and health["latest_event_seq"] >= voice_changed[0].seq
            assert not service.voice_profiles.warmer.done()
            plans = service.actions.plans("short_rest")
            assert all(item.result == "ok" for item in await service.actions.run_group(uuid4().hex, plans))
            assert main_board.audio_payloads[-1] == pcm["af_heart"]

            allow_warm.set()
            await asyncio.wait_for(service.voice_profiles.warmer, 3)
            assert service.voice.cache.read(text) == pcm["af_heart"]
            assert service.voice.cache.path != original_cache.path
            assert original_cache.read(text) == pcm["雷塞"]

        async with running() as (client, service):
            assert (await client.get("/health")).json()["voice"]["selection"]["voice"] == "af_heart"
            assert service.voice.cache.read(text) == pcm["af_heart"]
            assert (await switch(client, "voicestudio", "雷塞")).status_code == 200
            assert service.voice.cache.read(text) == pcm["雷塞"]

    allow_warm = asyncio.Event()
    asyncio.run(run())


def test_short_rest_uses_standard_prompt_even_with_expression(main_board, monkeypatch):
    from types import SimpleNamespace

    from test_hardware_actions import action_api

    async def run():
        async with action_api(main_board, voice=True) as (_, service, _, _):
            decision = SimpleNamespace(snapshot={"facial_expression": "tired"})
            plans = service.actions.decision_plans("short_rest", service.actions.plans("short_rest"), decision)
            assert plans == service.actions.plans("short_rest")
            assert service.voice_commands.phrase("decline") == "Okay. I'll check back later."

    asyncio.run(run())
