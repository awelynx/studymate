import asyncio
from contextlib import aclosing, asynccontextmanager
import struct

import httpx

from studymate.agent import service as service_module, voice_profiles
from studymate.agent.http_service import create_app, subscribe
from studymate.agent.service_types import ServiceSettings, VoiceOption
from studymate.agent.voice_cache import scale_pcm

from test_hardware_actions import action_api, main_board


def test_effect_persistence_and_epoch_matched_stream(tmp_path, monkeypatch):
    class Effect:
        def __init__(self, settings, preset=None):
            self.preset = settings.voice_effect_preset if preset is None else preset

    db = tmp_path / "effect.sqlite"
    monkeypatch.setattr(service_module, "VoiceEffect", Effect)

    @asynccontextmanager
    async def start():
        app = create_app(db, settings=ServiceSettings(main_url=None, camera_url=None), force_fake=True)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            yield client, app.state.service

    async def run():
        async with start() as (client, service):
            initial = (await client.get("/voice/effect")).raise_for_status().json()
            health = (await client.get("/health")).raise_for_status().json()
            assert initial == {"preset": "off", "epoch": health["epoch"], "seq": health["seq"]}
            assert (await client.post("/voice/effect", json={"preset": "unknown"})).status_code == 422
            changed = (await client.post("/voice/effect", json={"preset": "light"})).raise_for_status().json()
            for preset in ("medium", "strong"):
                later = (await client.post("/voice/effect", json={"preset": preset})).raise_for_status().json()
                assert later["epoch"] == changed["epoch"] and later["seq"] > changed["seq"]
            assert (await client.post("/voice/effect", json={"preset": "strong"})).json() == later
            messages = subscribe(service, changed["seq"] - 1)
            async with aclosing(messages):
                assert f"id: {changed['seq']}\nevent: voice_effect_changed\n" in await anext(messages)
            events = [event for event in service.store.events_after(initial["seq"]) if event.kind == "voice_effect_changed"]
            assert [(e.epoch, e.seq, e.data["preset"]) for e in events] == [
                (changed["epoch"], changed["seq"], "light"),
                (changed["epoch"], changed["seq"] + 1, "medium"),
                (later["epoch"], later["seq"], "strong"),
            ]

        async with start() as (client, _):
            persisted = (await client.get("/voice/effect")).raise_for_status().json()
            assert persisted["preset"] == "strong" and persisted["epoch"] != changed["epoch"]
            for path in ("/events/stream", "/chat/turns/1/events"):
                stale = await client.get(path, params={"epoch": changed["epoch"], "after": later["seq"]})
                assert stale.status_code == 409
                assert stale.json()["detail"] == {
                    "code": "epoch_mismatch", "epoch": persisted["epoch"], "seq": persisted["seq"],
                }
            off = (await client.post("/voice/effect", json={"preset": "off"})).raise_for_status().json()
            assert off["preset"] == "off" and off["seq"] > persisted["seq"]

    asyncio.run(run())


def test_preview_sends_one_fixed_clip_to_the_board_with_current_volume(main_board, monkeypatch):
    raw = struct.pack("<hhhh", 1000, 1000, -500, -500) * 200
    heard = []

    async def studio(self):
        item = VoiceOption(provider="voicestudio", voice="Other", label="Other", language="en", available=True)
        return {item.voice: (item, "id")}

    class Synth:
        async def synthesize(self, text):
            heard.append(text)
            return raw

        async def close(self):
            pass

    async def ready(self, selection, profile_id):
        assert selection.voice == "Other" and profile_id == "id"
        return self.defaults, Synth()

    monkeypatch.setattr(voice_profiles.VoiceProfiles, "studio_catalog", studio)
    monkeypatch.setattr(voice_profiles.VoiceProfiles, "prepare_local", ready)

    async def run():
        async with action_api(main_board, voice_volume=0.25) as (client, service, _, __):
            request = {"provider": "voicestudio", "voice": "Other"}
            response = await client.post("/voice/preview", json=request)
            assert response.status_code == 200, response.json()
            success = response.json()
            assert success == {**request, "action_id": main_board.posts[0][0], "result": "ok"}
            assert main_board.audio_payloads == [scale_pcm(raw, 0.25)]
            assert heard == ["Ready when you are."]
            assert service.voice_profiles.current.voice == "雷塞"
            assert (await client.post("/voice/preview", json={**request, "voice": "missing"})).status_code == 409
            service.devices.main.offline_since_ms = service.store.clock()
            offline = await client.post("/voice/preview", json=request)
            assert offline.status_code == 409 and offline.json()["detail"]["code"] == "board_offline"

        async with action_api(main_board, configured=False) as (client, _, __, ___):
            offline = await client.post("/voice/preview", json=request)
            assert offline.status_code == 409 and offline.json()["detail"]["code"] == "board_unconfigured"
        assert len(main_board.audio_payloads) == 1

    asyncio.run(run())


def test_voice_catalog_explains_unavailable_and_can_recover(main_board, monkeypatch):
    state = {"engine": True, "voice": True}
    option = VoiceOption(provider="voicestudio", voice="雷塞", label="雷塞", available=True)

    async def studio(self):
        if not state["engine"]:
            raise OSError("fixture unreachable")
        return {option.voice: (option, "id")} if state["voice"] else {}

    async def prepare(self, selection, profile_id):
        raise ValueError("fixture inference error")

    monkeypatch.setattr(voice_profiles.VoiceProfiles, "studio_catalog", studio)
    monkeypatch.setattr(voice_profiles.VoiceProfiles, "prepare_local", prepare)
    monkeypatch.setattr(voice_profiles, "english_speakers", lambda _: {})
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    async def run():
        async with action_api(main_board) as (client, _, __, ___):
            async def reasons():
                reply = (await client.get("/voice/voices")).raise_for_status().json()
                return {option["voice"]: option["unavailable_reason"] for option in reply["voices"]
                        if not option["available"]}

            unavailable = await reasons()
            assert unavailable["af_heart"] == "model_missing" and unavailable["marin"] == "cloud_engine_disabled"
            monkeypatch.setenv("OPENAI_API_KEY", "fixture")
            assert (await reasons())["marin"] == "cloud_engine_disabled"
            called = await client.post("/voice/voice", json={"provider": "voicestudio", "voice": "雷塞"})
            assert called.status_code == 409 and called.json()["detail"]["code"] == "voice_unavailable"
            assert (await reasons())["雷塞"] == "synthesis_failed"
            state["engine"] = False
            assert (await reasons())["雷塞"] == "engine_unreachable"
            state.update(engine=True, voice=False)
            assert (await reasons())["雷塞"] == "voice_deleted"

    asyncio.run(run())


def test_cloud_preview_uses_requested_voice_without_changing_selection(main_board, monkeypatch):
    raw = struct.pack("<hhhh", 1000, 1000, -500, -500) * 200
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    async def render(voice, texts):
        assert voice == "cedar" and texts == ("Ready when you are.",)
        yield texts[0], raw, 0.01, 0.1

    monkeypatch.setattr(voice_profiles, "render_texts", render)

    async def run():
        async with action_api(main_board, voice_conversation_engine="openai_realtime") as (client, service, _, __):
            request = {"provider": "openai", "voice": "cedar"}
            refused = await client.post("/voice/preview", json=request)
            assert refused.status_code == 409 and refused.json()["detail"]["code"] == "cloud_engine_disabled"
            monkeypatch.setenv("OPENAI_API_KEY", "fixture")
            assert (await client.post("/voice/preview", json=request)).raise_for_status().json()["voice"] == "cedar"
            assert service.voice_profiles.current.provider == "voicestudio"
            assert main_board.audio_payloads == [scale_pcm(raw, service.settings.voice_volume)]
            day = service.date_of(service.store.clock(), service.zone_name).isoformat()
            assert service.store.voice_cloud_total(day) == 0.01

    asyncio.run(run())
