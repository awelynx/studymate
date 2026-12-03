import asyncio
from collections.abc import Callable
import json
import struct

import httpx

from studymate.agent import voice_cache, voice_conversation, voice_input
from studymate.agent.actions import Actions
from studymate.agent.http_service import create_app, subscribe
from studymate.agent.service_types import ServiceSettings

from test_hardware_actions import action_api, main_board  # noqa: F401


async def until(condition: Callable[[], bool]):
    async with asyncio.timeout(3):
        while not condition():
            await asyncio.sleep(0.01)


def test_interaction_mode_persists_and_sse_replays_only_changes(tmp_path, monkeypatch):
    feedback = []

    async def perform(self, mode, *, announce=True):
        feedback.append(mode)

    monkeypatch.setattr(Actions, "interaction_feedback", perform)
    db = tmp_path / "service.sqlite"

    async def run():
        settings = ServiceSettings(personal_source="disabled", environment_source="http")
        now = [1_800_000_000_000]
        app = create_app(db, settings=settings, force_fake=True, clock=lambda: now[0])
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            service = app.state.service
            health = (await client.get("/health")).raise_for_status().json()
            assert (health["mode"], health["interaction_mode"]) == ("baseline", "focus")
            assert health["interaction_mode_last_change"] is None
            assert health["now_ms"] == now[0]
            assert health["seq"] == health["latest_event_seq"]
            epoch = health["epoch"]
            initial_seq = service.store.latest_event_seq()
            assert (await client.post("/interaction-mode", json={"interaction_mode": "live"})).status_code == 422
            assert (await client.post("/interaction-mode", json={"interaction_mode": "buddy", "source": "unknown"})).status_code == 422
            response = (await client.post("/interaction-mode", json={"interaction_mode": "buddy"})).raise_for_status()
            body = response.json()
            assert body == {
                "interaction_mode": "buddy", "source": "panel", "changed": True, "seq": body["seq"], "epoch": epoch,
            }
            await asyncio.gather(*service.actions.tasks)
            assert feedback == ["buddy"]
            changes = [event for event in service.store.events_after(initial_seq) if event.kind == "interaction_mode_changed"]
            assert [event.data for event in changes] == [{"interaction_mode": "buddy", "source": "panel"}]
            assert (changes[0].epoch, changes[0].seq) == (epoch, body["seq"])
            last = {"source": "panel", "ts_ms": changes[0].ts_ms, "seq": changes[0].seq}
            now[0] += 25
            health = (await client.get("/health")).json()
            assert health["now_ms"] == now[0] and health["interaction_mode_last_change"] == last
            assert (health["epoch"], health["seq"], health["interaction_mode"]) == (epoch, body["seq"], "buddy")
            cursor = service.store.add_stream("state", {})
            duplicate = (await client.post("/interaction-mode", json={
                "interaction_mode": "buddy", "source": "voice",
            })).raise_for_status().json()
            assert duplicate == {
                "interaction_mode": "buddy", "source": "voice", "changed": False, "seq": cursor, "epoch": epoch,
            }
            assert not [event for event in service.store.events_after(cursor) if event.kind == "interaction_mode_changed"]
            health = (await client.get("/health")).json()
            assert health["interaction_mode_last_change"] == last
            assert (health["epoch"], health["seq"], health["interaction_mode"]) == (epoch, cursor, "buddy")
            stream = subscribe(service, initial_seq)
            try:
                async with asyncio.timeout(1):
                    async for chunk in stream:
                        if "event: interaction_mode_changed\n" in chunk:
                            assert json.loads(chunk.split("data: ", 1)[1]) == changes[0].model_dump()
                            break
            finally:
                await stream.aclose()

        reopened = create_app(db, settings=settings, force_fake=True, clock=lambda: now[0])
        async with reopened.router.lifespan_context(reopened), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=reopened), base_url="http://test",
        ) as client:
            service = reopened.state.service
            health = (await client.get("/health")).json()
            assert health["interaction_mode"] == "buddy"
            assert health["epoch"] != epoch and health["interaction_mode_last_change"] == last
            stale = await client.get("/events/stream", params={"after": cursor, "epoch": epoch})
            assert stale.status_code == 409
            assert stale.json()["detail"] == {"code": "epoch_mismatch", "epoch": health["epoch"], "seq": health["seq"]}
            stale_chat = await client.get("/chat/turns/1/events", params={"epoch": epoch})
            assert stale_chat.status_code == 409
            assert feedback == ["buddy"]
            service.set_interaction_mode("focus", source="voice")
            await asyncio.gather(*service.actions.tasks)
            events = [event.data for event in service.store.events_after(0) if event.kind == "interaction_mode_changed"]
            assert events[-1] == {"interaction_mode": "focus", "source": "voice"}

        replacement = create_app(tmp_path / "replacement.sqlite", settings=settings, force_fake=True)
        async with replacement.router.lifespan_context(replacement):
            replaced = replacement.state.service.health()
            assert replaced.epoch not in (epoch, health["epoch"])
            assert replaced.interaction_mode == "focus" and replaced.interaction_mode_last_change is None

    asyncio.run(run())


def test_poll_dispatches_single_and_double_with_new_boot_and_no_duplicates(main_board, monkeypatch):
    class Engine:
        def __init__(self, service):
            pass

        async def prepare(self):
            pass

        def capped(self):
            return False

        async def run(self, conversation, tone_ended):
            conversation.listen()
            await asyncio.Event().wait()

    monkeypatch.setattr(voice_conversation, "LocalConversationEngine", Engine)

    async def prepare_voice(self):
        pass

    monkeypatch.setattr(voice_input.Voice, "prepare", prepare_voice)
    phrases = []

    def read_clip(_, text):
        phrases.append(text)
        return struct.pack("<hhhh", -1000, 1000, -1000, 1000)

    monkeypatch.setattr(voice_cache.VoiceCache, "read", read_clip)

    async def run():
        async with action_api(
            main_board, interaction_mode="focus", voice=True, voice_input="board",
        ) as (client, service, clock, _):
            await until(lambda: bool(main_board.taps.polls))
            main_board.taps.events = [{"seq": 1, "kind": "single", "board_ms": 100}]
            await until(lambda: any(post[2].get("lines") == ["Mic unavailable"] for post in main_board.posts))
            await asyncio.gather(*service.actions.tasks)
            service.voice.source = object()
            events = [{"seq": 2, "kind": "single", "board_ms": 200}]
            main_board.taps.events.extend(events * 2)
            await until(lambda: service.voice_conversation.health().state == "listening")
            current = service.voice_conversation.active
            assert any(post[2] == {"expression": "listening"} for post in main_board.posts)
            assert len(main_board.audio_payloads) == 1
            current.set_phase("user_speaking")
            await until(lambda: any(post[2] == {"expression": "listening", "hold_s": 0} for post in main_board.posts))
            main_board.taps.events.append({"seq": 3, "kind": "single", "board_ms": 300})
            await until(lambda: service.voice_conversation.active is None)
            assert service.store.voice_conversation(current.id)["end_reason"] == "user_stop"
            assert len(main_board.audio_payloads) == 2

            main_board.taps.events.append({"seq": 4, "kind": "double", "board_ms": 400})
            await until(lambda: service.interaction_mode == "buddy")
            await asyncio.gather(*service.actions.tasks)
            assert main_board.posts[-3][1:3] == (
                "display", {"lines": ["Buddy mode"], "expression": "buddy", "hold_s": 2},
            )
            assert [post[1] for post in main_board.posts[-3:]] == ["display", "sound", "audio"]
            assert len(set(voice_cache.BUDDY_MODE_PHRASES)) >= 3
            assert len(phrases) == 1 and phrases[0] in voice_cache.BUDDY_MODE_PHRASES
            old_boot = main_board.taps.boot_id
            await until(lambda: (old_boot, 4) in main_board.taps.polls)

            main_board.taps.events = [{"seq": 1, "kind": "double", "board_ms": 150}]
            main_board.taps.boot_id = "fedcba9876543210"
            await until(lambda: service.interaction_mode == "focus")
            await asyncio.gather(*service.actions.tasks)
            changes = [event.data for event in service.store.events_after(0) if event.kind == "interaction_mode_changed"]
            assert changes == [{"interaction_mode": mode, "source": "tap"} for mode in ("buddy", "focus")]
            assert (await client.get("/health")).json()["interaction_mode"] == "focus"
            assert [post[1] for post in main_board.posts[-2:]] == ["display", "sound"]
            assert list(service.db.execute("SELECT tap_boot_id,tap_seq FROM interaction_settings").fetchone()) == [
                main_board.taps.boot_id, 1,
            ]
            tap_events = [event for event in service.store.events_after(0) if event.kind == "tap"]
            assert [event.data["effect"] for event in tap_events] == [
                "ignored", "conversation_start", "conversation_stop", "mode_switch", "mode_switch",
            ]
            assert [event.data["tap_id"] for event in tap_events] == [
                f"{old_boot}:{seq}" for seq in (1, 2, 3, 4)
            ] + [f"{main_board.taps.boot_id}:1"]
            assert tap_events[0].data == {
                "tap_id": f"{old_boot}:1", "kind": "single", "effect": "ignored", "reason": "voice_input_unavailable",
                "ts_ms": clock[0] - 400, "device_ms": 100,
            }
            assert tap_events[-1].data["kind"] == "double" and "reason" not in tap_events[-1].data
            assert [event.data["target_mode"] for event in tap_events[3:]] == ["buddy", "focus"]
            conversation_events = [event.data for event in service.store.events_after(0) if event.kind == "voice_conversation"]
            started = next(event for event in conversation_events if event["phase"] == "started")
            ended = next(event for event in conversation_events if event["phase"] == "ended")
            assert tap_events[1].data["conversation_id"] == started["conversation_id"] == current.id
            assert tap_events[2].data["conversation_id"] == ended["conversation_id"] == current.id
            assert all(event.ts_ms == event.data["ts_ms"] for event in tap_events)
            stream = subscribe(service, tap_events[-1].seq - 1)
            try:
                chunk = await anext(stream)
                assert "event: tap\n" in chunk
                assert json.loads(chunk.split("data: ", 1)[1]) == tap_events[-1].model_dump()
            finally:
                await stream.aclose()

            assert (await client.post("/voice/conversation/start")).is_success
            assert (await client.post("/voice/conversation/stop")).is_success
            await service.voice_conversation.start(trigger="voice")
            await service.voice_conversation.stop()
            starts = [event.data for event in service.store.events_after(0)
                      if event.kind == "voice_conversation" and event.data["phase"] == "started"]
            assert [event["trigger"] for event in starts] == ["tap", "panel", "voice"]

    asyncio.run(run())
