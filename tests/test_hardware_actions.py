import asyncio
from contextlib import asynccontextmanager
import struct
from copy import deepcopy
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Thread
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from studymate.agent import actions, devices
from studymate.agent.action_types import ActionGroup, GestureParams, OUTPUT_FIELDS
from studymate.agent.http_service import create_app, subscribe
from studymate.agent.policy import Decision
from studymate.agent.service import load_service_settings
from studymate.agent.service_store import ServiceStore
from studymate.agent.service_types import ServiceSettings

TOKEN = "fixture-private-value"
NOW = 1_800_000_000_000


@pytest.fixture
def main_board(monkeypatch):
    monkeypatch.setattr(devices.Devices, "begin", lambda self: None)
    monkeypatch.setattr(actions, "POLL_SECONDS", 0.005)
    posts, polls, receipts, overrides = [], [], {}, {}
    taps = SimpleNamespace(boot_id="0123456789abcdef", board_ms=500, events=[], polls=[])
    status = {
        "device": "main", "fw_version": "1.0.0", "boot_id": "fixture", "uptime_s": 80,
        "rssi_dbm": -40, "free_mem": 100000, "wifi_reconnects": 0, "last_error": None,
        "actuators": {name: {"initialized": True, "busy": False} for name in ("oled", "servo", "speaker")},
    }

    class Board(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, data, code=200):
            body = json.dumps(data).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass

        def do_GET(self):
            if self.path == "/status":
                self.reply(status)
            elif self.path.startswith("/taps?"):
                if self.headers.get("X-StudyMate-Token") != TOKEN:
                    self.reply({"error": "unauthorized"}, 401)
                    return
                query = parse_qs(urlsplit(self.path).query)
                after = int(query["after"][0])
                boot_id = query.get("boot_id", [taps.boot_id])[0]
                taps.polls.append((boot_id, after))
                self.reply({"boot_id": taps.boot_id, "board_ms": taps.board_ms,
                            "events": [item for item in taps.events if boot_id != taps.boot_id or item["seq"] > after]})
            else:
                action_id = self.path.rsplit("/", 1)[-1]
                polls.append(action_id)
                self.reply(receipts[action_id])

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.headers.get("X-StudyMate-Token") != TOKEN:
                self.reply({"error": "unauthorized"}, 401)
                return
            if self.path == "/audio":
                action_id = self.headers["X-Action-ID"]
                self.server.audio_payloads.append(body)
                kind, params, expiry = "audio", {"written_bytes": len(body)}, int(self.headers["X-Expires-Ms"])
            else:
                request = json.loads(body)
                action_id, kind, params, expiry = (request[key] for key in ("id", "kind", "params", "expires_ms"))
            posts.append((action_id, kind, params, expiry))
            outcome = overrides.get(kind)
            if outcome == "timeout":
                time.sleep(0.20)
            final = {"id": action_id, "kind": kind, "result": outcome if outcome in {"busy", "expired", "error"} else "done"}
            if kind == "audio":
                final["written_bytes"] = len(body)
            receipts[action_id] = final
            self.reply(dict(final, result="accepted") if kind == "gesture" and outcome is None else final)

    with ThreadingHTTPServer(("127.0.0.1", 0), Board) as server:
        server.audio_payloads = []
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield SimpleNamespace(
                url=f"http://127.0.0.1:{server.server_port}", posts=posts, polls=polls,
                status=status, overrides=overrides, audio_payloads=server.audio_payloads,
                taps=taps,
            )
        finally:
            server.shutdown()
            thread.join()


@asynccontextmanager
async def action_api(
    board, *, mode="baseline", interaction_mode="buddy", voice=False, token=TOKEN, configured=True, db=":memory:",
    **settings_overrides,
):
    clock = [NOW]
    settings = ServiceSettings(
        environment_source="device", personal_source="http", camera_url=None,
        main_url=board.url if configured else None, main_action_token=token,
        voice_enabled=voice, decision_model_dir="missing", **settings_overrides,
    )
    app = create_app(db, settings=settings, force_fake=True, mode=mode, clock=lambda: clock[0])
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client, httpx.AsyncClient() as wire:
        service = app.state.service
        service.db.execute("UPDATE interaction_settings SET interaction_mode=? WHERE id=1", (interaction_mode,))
        if configured:
            await service.devices.read(wire, service.devices.main, "status")
        yield client, service, clock, wire


async def trigger_short_rest(client, service, clock):
    service.decision_engine = SimpleNamespace(evaluate=lambda *_: (
        Decision("suggest_break", "short_rest", 1.0, "fixture"), {"backend": "rules"},
    ))
    session = (await client.post("/sessions/start", json={"goal_minutes": 0.01})).json()["session_id"]
    clock[0] += 1500
    event = {
        "source": "studymate_perception", "schema_version": 1, "activity": "pause",
        "timestamp": datetime.fromtimestamp(clock[0] / 1000, timezone.utc).isoformat(),
        "online": True, "decision_ready": True, "transition_pending": False, "state_duration_seconds": 11,
    }
    assert (await client.post("/events", json=event)).json()["status"] == "accepted"
    service.step(clock[0])
    await asyncio.gather(*service.actions.tasks)
    return next(item for item in service.decisions(session) if item.action == "suggest_break")


def assert_receipt_snapshot(snapshot, final):
    assert {key: value for key, value in snapshot.items() if key not in OUTPUT_FIELDS} == {
        key: value for key, value in final.items() if key not in OUTPUT_FIELDS
    }
    assert snapshot["planned_outputs"] == final["planned_outputs"]
    assert all(kind in final["delivered_outputs"] for kind in snapshot["delivered_outputs"])
    assert all(item in final["suppressed_outputs"] for item in snapshot["suppressed_outputs"])


def test_live_sequential_actions_receipts_paging_and_decision_emitted(main_board):
    async def run():
        async with action_api(main_board, mode="live") as (client, service, clock, _):
            decision = await trigger_short_rest(client, service, clock)
            assert decision.interaction_mode == "buddy"
            assert decision.emitted and len(decision.actions) == 3
            assert decision.planned_outputs == ["display", "gesture", "sound", "voice"]
            assert decision.delivered_outputs == ["display", "gesture", "sound"]
            assert [item.model_dump() for item in decision.suppressed_outputs] == [{"kind": "voice", "reason": "voice_disabled"}]
            assert [item.result for item in decision.actions] == ["ok"] * 3
            assert [item.kind for item in decision.actions] == ["display", "gesture", "sound"]
            assert decision.actions[0].detail == "Short break?\n2-5 min"
            assert [post[1] for post in main_board.posts] == ["display", "gesture", "sound"]
            assert [post[3] for post in main_board.posts] == [30_000] * 3
            assert main_board.polls == [decision.actions[1].action_id]
            assert all(item.decision_id == decision.decision_id and item.trigger == "decision" for item in decision.actions)
            assert len({item.group_id for item in decision.actions}) == 1
            assert all(item.request_id is None for item in decision.actions)
            response = (await client.get("/decisions/" + decision.decision_id)).raise_for_status().json()
            assert response["actions"] == [item.model_dump() for item in decision.actions]
            page = (await client.get("/dashboard/actions", params={"decision_id": decision.decision_id, "limit": 2})).json()
            assert [item["kind"] for item in page["actions"]] == ["sound", "gesture"]
            assert isinstance(page["next_cursor"], str)
            next_page = (await client.get("/dashboard/actions", params={"cursor": page["next_cursor"]})).json()
            assert [item["kind"] for item in next_page["actions"]] == ["display"]
            events = [event for event in service.store.events_after(0) if event.kind == "action_result"]
            assert page["as_of_seq"] >= events[-1].seq
            for item, request, reply in zip(decision.actions, events[::2], events[1::2], strict=True):
                assert request.data["result"] is None and request.data["timeout_ms"] == 20_000
                assert request.data["request_id"] is None
                assert_receipt_snapshot(reply.data, item.model_dump())
                assert request.data["action_id"] == item.action_id and request.seq < reply.seq
            assert events[-1].data == decision.actions[-1].model_dump()
            assert TOKEN not in repr(response) + repr(events)
            rows = (await client.get("/dashboard/devices")).json()["signals"]
            oled = next(item for item in rows if item["signal_id"] == "oled")
            assert oled["status"] == "ready" and oled["stale_after_s"] is None and not oled["placeholder"]
            assert oled["summary"]["last_result"] == "ok"
    asyncio.run(run())


def test_focus_reminder_dispatches_the_same_decision_with_only_oled(main_board, tmp_path):
    async def run():
        db = tmp_path / "service.sqlite"
        async with action_api(
            main_board, mode="live", interaction_mode="focus", voice=True, db=db,
        ) as (client, service, clock, _):
            decision = await trigger_short_rest(client, service, clock)
            assert decision.interaction_mode == "focus" and decision.emitted
            assert [action.kind for action in decision.actions] == ["display"]
            assert main_board.posts[0][1:3] == (
                "display", {"lines": ["Short break?", "2-5 min"], "hold_s": 20, "expression": "tired"},
            )
            assert service.voice.task is None
            details = (await client.get("/decisions/" + decision.decision_id)).json()
            assert details["interaction_mode"] == "focus"
            audit = {
                "planned_outputs": ["display", "gesture", "sound", "voice"],
                "delivered_outputs": ["display"],
                "suppressed_outputs": [
                    {"kind": kind, "reason": "interaction_mode_focus"} for kind in ("gesture", "sound", "voice")
                ],
            }
            rows = [details, *details["actions"], *(await client.get("/dashboard/actions")).json()["actions"]]
            assert all({key: row[key] for key in audit} == audit for row in rows)
        with ServiceStore(db) as reopened:
            event = next(event for event in reversed(reopened.events_after(0)) if event.kind == "decision")
            assert {key: event.data[key] for key in audit} == audit
            assert reopened.db.execute("SELECT count(*) FROM hardware_action_outputs").fetchone()[0] == 4

    asyncio.run(run())


def test_focus_change_while_waiting_for_audio_omits_queued_outputs(main_board, monkeypatch):
    async def skip_indicator(self, mode):
        pass

    monkeypatch.setattr(actions.Actions, "interaction_feedback", skip_indicator)

    async def run():
        async with action_api(main_board, mode="live", voice=True) as (client, service, clock, _):
            async with service.voice.audio_gate:
                trigger = asyncio.create_task(trigger_short_rest(client, service, clock))
                async with asyncio.timeout(3):
                    while service.db.execute("SELECT 1 FROM hardware_actions WHERE kind='sound'").fetchone() is None:
                        await asyncio.sleep(0.01)
                service.set_interaction_mode("focus", source="panel")
            decision = await trigger
            assert decision.interaction_mode == "buddy"
            assert decision.delivered_outputs == ["display", "gesture"]
            assert [item.model_dump() for item in decision.suppressed_outputs] == [
                {"kind": kind, "reason": "interaction_mode_focus"} for kind in ("sound", "voice")
            ]
            assert [post[1] for post in main_board.posts] == ["display", "gesture"]
            assert decision.actions[-1].kind == "sound" and decision.actions[-1].result == "skipped"
            event = next(event for event in reversed(service.store.events_after(0)) if event.kind == "decision")
            assert event.data["suppressed_outputs"] == decision.model_dump()["suppressed_outputs"]

    asyncio.run(run())


def test_all_suppressed_group_persists_and_paginates_with_channel_records(main_board, tmp_path):
    db = tmp_path / "suppressed.sqlite"
    plan = ActionGroup(gesture=GestureParams(), voice="Fixture speech")

    async def run():
        async with action_api(
            main_board, mode="live", interaction_mode="focus", db=db, action_map={"short_rest": plan}, voice=True,
        ) as (client, service, clock, _):
            decision = await trigger_short_rest(client, service, clock)
            assert decision.actions == [] and not main_board.posts
            params = {"decision_id": decision.decision_id}
            grouped, = (await client.get("/dashboard/actions", params=params)).raise_for_status().json()["actions"]
            assert grouped == {
                "group_id": grouped["group_id"], "decision_id": decision.decision_id, "request_id": None,
                "status": "suppressed", "published_ms": clock[0], "reason": "interaction_mode_focus",
                "planned_outputs": ["gesture", "voice"], "delivered_outputs": [],
                "suppressed_outputs": [
                    {"kind": kind, "reason": "interaction_mode_focus"} for kind in ("gesture", "voice")
                ],
            }
            event, = [event for event in service.store.events_after(0) if event.kind == "action_group"]
            assert event.data == grouped and event.ts_ms == grouped["published_ms"] and event.epoch == service.store.epoch

            manual = (await client.post("/dashboard/actions/test", json={"target": "oled"})).raise_for_status().json()
            first = (await client.get("/dashboard/actions", params={"limit": 1})).raise_for_status().json()
            assert first["actions"] == [grouped] and first["next_cursor"].endswith(".group")
            second = (await client.get("/dashboard/actions", params={
                "limit": 1, "cursor": first["next_cursor"],
            })).raise_for_status().json()
            assert second["actions"] == manual["actions"] and second["next_cursor"] is None

            service.actions.recover_pending()
            assert len([event for event in service.store.events_after(0) if event.kind == "action_group"]) == 1

        with ServiceStore(db) as store:
            row = store.db.execute("SELECT status,published_ms,reason FROM hardware_action_groups").fetchone()
            assert tuple(row) == ("suppressed", grouped["published_ms"], grouped["reason"])
            persisted, = [event for event in store.events_after(0) if event.kind == "action_group"]
            assert persisted.data == grouped and persisted.epoch != event.epoch

    asyncio.run(run())


def test_startup_materializes_suppressed_groups_from_existing_output_audit(tmp_path):
    db = tmp_path / "legacy-audit.sqlite"
    with ServiceStore(db) as store:
        store.db.executemany(
            "INSERT INTO hardware_action_outputs(group_id,kind,position,status,reason) VALUES(?,?,?,?,?)",
            [
                ("fully-suppressed", "gesture", 0, "suppressed", "interaction_mode_focus"),
                ("fully-suppressed", "voice", 1, "suppressed", "voice_disabled"),
                ("partially-delivered", "display", 0, "delivered", None),
                ("partially-delivered", "sound", 1, "suppressed", "board_offline"),
                ("interrupted", "display", 0, None, None),
            ],
        )
        store.db.execute("DROP TABLE hardware_action_groups")

    async def run():
        settings = ServiceSettings(personal_source="disabled", environment_source="http")
        for restart in range(2):
            app = create_app(db, settings=settings, clock=lambda: NOW + restart, force_fake=True)
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test",
            ) as client:
                records = (await client.get("/dashboard/actions")).raise_for_status().json()["actions"]
                assert {
                    item["group_id"]: (item["status"], item["reason"], item["published_ms"]) for item in records
                } == {
                    "fully-suppressed": ("suppressed", "interaction_mode_focus, voice_disabled", NOW),
                    "interrupted": ("suppressed", "interrupted", NOW),
                }
                events = [event for event in app.state.service.store.events_after(0) if event.kind == "action_group"]
                assert len(events) == 2

    asyncio.run(run())


@pytest.mark.parametrize(("outcome", "results", "emitted"), [
    ("busy", ["failed", "ok", "ok"], True),
    ("expired", ["failed", "ok", "ok"], True),
    ("timeout", ["timeout", "ok", "ok"], True),
    ("partial", ["ok", "failed", "ok"], True),
    ("offline", ["failed", "failed", "failed"], False),
    ("baseline", [], False),
])
def test_no_retry_and_truthful_emission(main_board, monkeypatch, outcome, results, emitted):
    monkeypatch.setattr(actions, "TIMEOUT_SECONDS", 0.075)

    async def run():
        async with action_api(main_board, mode="baseline" if outcome == "baseline" else "live") as data:
            client, service, clock, _ = data
            if outcome == "offline":
                for _ in range(3):
                    service.devices.failed(service.devices.main, "connection_failed")
            elif outcome == "partial":
                main_board.overrides["gesture"] = "busy"
            else:
                main_board.overrides["display"] = outcome
            decision = await trigger_short_rest(client, service, clock)
            assert decision.emitted == emitted and [item.result for item in decision.actions] == results
            posted = [post[1] for post in main_board.posts]
            assert posted == ([] if outcome in ("baseline", "offline") else ["display", "gesture", "sound"])
            assert decision.delivered_outputs == posted
            if outcome in ("busy", "expired", "timeout"):
                assert decision.actions[0].error == outcome
            if outcome == "offline":
                assert all(item.error == "board_offline" for item in decision.actions)
                assert {item.kind: item.reason for item in decision.suppressed_outputs} == {
                    "display": "board_offline", "gesture": "board_offline", "sound": "board_offline", "voice": "voice_disabled",
                }
                overview = (await client.get("/dashboard/actions", params={"decision_id": decision.decision_id})).json()
                summaries = [row for row in overview["actions"] if row.get("status") == "suppressed"]
                assert len(summaries) == 1
                assert summaries[0]["reason"] == "board_offline, voice_disabled"
    asyncio.run(run())


@pytest.mark.parametrize(("failed_kind", "board_result", "error"), [
    ("display", "busy", "busy"),
    ("gesture", "busy", "busy"),
    ("gesture", "error", "board_error"),
])
def test_manual_group_returns_all_results_after_a_board_failure(main_board, failed_kind, board_result, error):
    async def run():
        async with action_api(main_board) as (client, service, _, wire):
            main_board.overrides[failed_kind] = board_result
            main_board.status["actuators"]["servo"]["busy"] = True
            await service.devices.read(wire, service.devices.main, "status")
            response = await client.post("/dashboard/actions/test", json={"target": "all"})
            assert response.status_code == 200
            body = response.json()
            assert body["group_id"] and body["min_interval_ms"] == 3000
            assert [post[1] for post in main_board.posts] == ["display", "gesture", "sound"]
            assert [(row["kind"], row["result"], row["error"]) for row in body["actions"]] == [
                (kind, "failed", error) if kind == failed_kind else (kind, "ok", None)
                for kind in ("display", "gesture", "sound")
            ]
            assert all(row["group_id"] == body["group_id"] for row in body["actions"])
            assert (await client.get("/dashboard/actions")).json()["actions"] == body["actions"][::-1]
    asyncio.run(run())


def test_manual_group_stays_http_200_when_every_post_returns_busy(main_board):
    async def run():
        async with action_api(main_board) as (client, _, _, _):
            main_board.overrides.update(display="busy", gesture="busy", sound="busy")
            response = await client.post("/dashboard/actions/test", json={"target": "all"})
            assert response.status_code == 200
            body = response.json()
            assert body["group_id"]
            assert [post[1] for post in main_board.posts] == ["display", "gesture", "sound"]
            assert [(row["result"], row["error"]) for row in body["actions"]] == [("failed", "busy")] * 3
    asyncio.run(run())


@pytest.mark.parametrize("decision_triggered", [False, True])
@pytest.mark.parametrize("all_uninitialized", [False, True])
def test_group_only_skips_uninitialized_outputs(main_board, decision_triggered, all_uninitialized):
    async def run():
        async with action_api(main_board, mode="live" if decision_triggered else "baseline") as (
            client, service, clock, wire,
        ):
            uninitialized = tuple(main_board.status["actuators"]) if all_uninitialized else ("servo",)
            for target in uninitialized:
                main_board.status["actuators"][target]["initialized"] = False
            await service.devices.read(wire, service.devices.main, "status")
            if decision_triggered:
                decision = await trigger_short_rest(client, service, clock)
                assert decision.emitted == (not all_uninitialized)
                rows = [item.model_dump() for item in decision.actions]
            else:
                response = await client.post("/dashboard/actions/test", json={"target": "all"})
                if all_uninitialized:
                    assert response.status_code == 409
                    assert response.json() == {"detail": {"code": "not_initialized"}}
                    assert main_board.posts == []
                    assert (await client.get("/dashboard/actions")).json()["actions"] == []
                    return
                assert response.status_code == 200
                rows = response.json()["actions"]

            assert [row["kind"] for row in rows] == ["display", "gesture", "sound"]
            assert [(row["result"], row["error"]) for row in rows] == [
                ("skipped", "not_initialized") if row["target"] in uninitialized else ("ok", None) for row in rows
            ]
            assert [post[1] for post in main_board.posts] == ([] if all_uninitialized else ["display", "sound"])
            receipts = [event.data for event in service.store.events_after(0)
                        if event.kind == "action_result" and event.data["result"] is not None]
            for snapshot, final in zip(receipts, rows, strict=True):
                assert_receipt_snapshot(snapshot, final)
            assert receipts[-1] == rows[-1]
    asyncio.run(run())


def test_named_group_records_skips_if_only_an_unselected_output_is_initialized(main_board):
    async def run():
        async with action_api(main_board) as (client, service, _, wire):
            for target in ("oled", "speaker"):
                main_board.status["actuators"][target]["initialized"] = False
            await service.devices.read(wire, service.devices.main, "status")
            response = await client.post("/dashboard/actions/test", json={"action": "ventilate"})
            assert response.status_code == 200
            assert [(row["target"], row["result"], row["error"]) for row in response.json()["actions"]] == [
                ("oled", "skipped", "not_initialized"),
                ("speaker", "skipped", "not_initialized"),
            ]
            assert main_board.posts == []
    asyncio.run(run())


def test_manual_rate_limit_preflight_and_voice(main_board, monkeypatch):
    spoken = []

    def fake_voice(_, text):
        spoken.append(text)
        return struct.pack("<8h", *([1000, -1000] * 4))

    monkeypatch.setattr("studymate.agent.voice_cache.VoiceCache.read", fake_voice)

    async def run():
        async with action_api(main_board, voice=True, voice_volume=0.1, chime_volume=0.02) as (client, service, clock, wire):
            servo = main_board.status["actuators"]["servo"]
            servo["initialized"] = False
            await service.devices.read(wire, service.devices.main, "status")
            response = await client.post("/dashboard/actions/test", json={"target": "servo"})
            assert response.json()["detail"]["code"] == "not_initialized"
            servo["initialized"], servo["busy"] = True, True
            await service.devices.read(wire, service.devices.main, "status")
            assert (await client.post("/dashboard/actions/test", json={"target": "oled"})).json()["detail"]["code"] == "busy"
            servo["busy"] = False
            await service.devices.read(wire, service.devices.main, "status")
            assert (await client.post("/dashboard/actions/test", json={"target": "audio"})).status_code == 422
            item = (await client.post("/dashboard/actions/test", json={"target": "all", "action": "ventilate"})).json()
            assert item["min_interval_ms"] == 3000
            assert [row["kind"] for row in item["actions"]] == ["display", "sound", "voice"]
            assert [row["timeout_ms"] for row in item["actions"]] == [20_000, 20_000, 30_000]
            assert all(row["group_id"] == item["group_id"] and row["trigger"] == "manual" for row in item["actions"])
            assert spoken == ["Carbon dioxide is high. Please open a window."]
            assert main_board.posts[-2][2]["volume"] == 0.02
            assert struct.unpack("<8h", main_board.audio_payloads[-1]) == (100, -100) * 4
            assert main_board.posts[-1][1:3] == ("audio", {"written_bytes": 16})
            rejected = await client.post("/dashboard/actions/test", json={"target": "oled"})
            assert rejected.status_code == 429 and rejected.json() == {"detail": {"code": "rate_limited", "retry_after_ms": 3000}}
            clock[0] += 3000
            single = (await client.post("/dashboard/actions/test", json={"target": "oled"})).json()
            assert [action["kind"] for action in single["actions"]] == ["display"]
            for _ in range(3):
                service.devices.failed(service.devices.main, "connection_failed")
            assert (await client.post("/dashboard/actions/test", json={"target": "all"})).json()["detail"]["code"] == "board_offline"
            signal = next(row for row in (await client.get("/dashboard/devices")).json()["signals"] if row["signal_id"] == "oled")
            assert signal["status"] == "unavailable" and signal["summary"]["last_result"] == "ok"

        async with action_api(main_board, configured=False) as (client, _, _, _):
            assert (await client.post("/dashboard/actions/test", json={"target": "all"})).json()["detail"]["code"] == "board_unconfigured"
    asyncio.run(run())


def test_manual_parameters_are_validated_and_forwarded_only_to_selected_output(main_board):
    async def run():
        async with action_api(main_board) as (client, _, clock, _):
            endpoint = "/dashboard/actions/test"
            for body in (
                {"target": "servo", "sound": {"volume": 0.1}},
                {"target": "servo", "gesture": {"hold_s": 11}},
                {"target": "all", "display": {"lines": ["Test"]}},
                {"target": "all", "expression": "happy"},
                {"target": "oled", "expression": "unknown"},
                {"target": "oled", "expression": "blink", "display": {"lines": ["Test"]}},
            ):
                assert (await client.post(endpoint, json=body)).status_code == 422
            assert main_board.posts == []

            for target, kind, params in (
                ("oled", "display", {"lines": ["StudyMate", "Ready"], "hold_s": 4}),
                ("servo", "gesture", {"name": "raise_hand", "hold_s": 1}),
                ("speaker", "sound", {"name": "chime", "volume": 0.05}),
            ):
                body = {"target": target, kind: params}
                actions = (await client.post(endpoint, json=body)).raise_for_status().json()["actions"]
                assert [(row["target"], row["result"]) for row in actions] == [(target, "ok")]
                assert main_board.posts[-1][1:3] == (kind, params)
                clock[0] += 3000
            assert len(main_board.posts) == 3
            for expression in ("blink", "happy", "tired"):
                response = await client.post(endpoint, json={"target": "oled", "expression": expression})
                action = response.raise_for_status().json()["actions"][0]
                assert (action["kind"], action["result"], action["detail"]) == ("display", "ok", f"expression:{expression}")
                assert main_board.posts[-1][1:3] == ("display", {"expression": expression, "hold_s": 3})
                clock[0] += 3000

    asyncio.run(run())


def test_manual_total_deadline_finishes_and_publishes_timeout(main_board, monkeypatch):
    async def hanging_transport(*_):
        await asyncio.Event().wait()

    monkeypatch.setattr(actions.Actions, "send", hanging_transport)
    monkeypatch.setattr(actions, "ACTION_FIELDS", actions.ACTION_FIELDS.replace("20000", "30"))

    async def run():
        async with action_api(main_board) as (client, service, _, _):
            response = await client.post("/dashboard/actions/test", json={"target": "oled", "request_id": "timed-out"})
            assert response.status_code == 200
            summary, record = (await client.get("/dashboard/actions")).json()["actions"]
            assert response.json()["actions"] == [record]
            assert record["result"] == record["error"] == "timeout"
            assert (summary["group_id"], summary["status"], summary["reason"]) == (record["group_id"], "suppressed", "timeout")
            assert summary["request_id"] == record["request_id"] == "timed-out"
            events = [item for item in service.store.events_after(0) if item.kind == "action_result"]
            assert [event.data["result"] for event in events] == [None, "timeout"]
            assert events[-1].data == record
            assert next(event.data for event in service.store.events_after(0) if event.kind == "action_group") == summary
    asyncio.run(run())


@pytest.mark.parametrize(("result", "error", "expected"), [
    ("ok", None, "ready"),
    ("failed", "servo_write_failed", "error"),
    ("timeout", "timeout", "error"),
])
def test_finish_pushes_actuator_state_immediately_despite_stale_status_poll(main_board, result, error, expected):
    async def run():
        async with action_api(main_board) as (client, service, clock, wire):
            hardware = service.devices
            plan = service.actions.plans("short_rest", target="servo")[0]
            item = service.actions.request("test-group", plan, decision_id=None)
            main_board.status["actuators"]["servo"]["busy"] = True
            await hardware.read(wire, hardware.main, "status")
            entered, release = asyncio.Event(), asyncio.Event()

            async def stale_status(url):
                stale = deepcopy(main_board.status)
                stale["actuators"]["servo"]["last_action"] = {
                    "id": "old", "kind": "gesture", "result": "busy", "completed_ms": stale["uptime_s"] * 1000,
                }
                entered.set()
                await release.wait()
                return httpx.Response(200, json=stale, request=httpx.Request("GET", url))

            read = asyncio.create_task(hardware.read(SimpleNamespace(get=stale_status), hardware.main, "status"))
            await entered.wait()
            before = service.store.latest_event_seq()
            service.actions.finish(item.action_id, result, error)
            updates = [event for event in service.store.events_after(before) if event.kind == "device_status"]
            assert len(updates) == 1 and updates[0].data["device"]["device_id"] == "main"
            signals = {signal["signal_id"]: signal for signal in updates[0].data["signals"]}
            assert {"servo", "oled", "speaker"} <= signals.keys()
            assert signals["servo"]["status"] == expected
            assert signals["servo"]["summary"]["last_result"] == result

            clock[0] += 100
            release.set()
            await read
            view = (await client.get("/dashboard/devices")).json()
            assert view["as_of_seq"] >= updates[0].seq
            assert next(signal for signal in view["signals"] if signal["signal_id"] == "servo") == signals["servo"]
            assert not hardware.main.report.actuators["servo"].busy
    asyncio.run(run())


def test_manual_request_id_round_trips_with_group_and_sse(main_board):
    async def run():
        request_id = "Case_Sensitive-9" + "X" * 47 + "Z"
        assert len(request_id) == 64
        async with action_api(main_board) as (client, service, clock, _):
            for invalid_id in ("", "X" * 65, "contains space", "tail\n", "café", "a/b", 42):
                response = await client.post("/dashboard/actions/test", json={"target": "all", "request_id": invalid_id})
                assert response.status_code == 422
            assert main_board.posts == []
            assert not (await client.get("/dashboard/actions")).json()["actions"]
            assert not [event for event in service.store.events_after(0) if event.kind == "action_result"]

            main_board.overrides["gesture"] = "busy"
            cursor = service.store.latest_event_seq()
            response = await client.post("/dashboard/actions/test", json={"target": "all", "request_id": request_id})
            assert response.status_code == 200
            first = response.json()
            assert first["replayed"] is False
            records = first["actions"]
            assert [row["result"] for row in records] == ["ok", "failed", "ok"]
            assert all(row["request_id"] == request_id for row in records)
            page = (await client.get("/dashboard/actions")).json()
            assert page["actions"] == records[::-1]

            stream = subscribe(service, cursor)
            events = []
            try:
                async with asyncio.timeout(2):
                    async for chunk in stream:
                        wire = json.loads(chunk.split("data: ", 1)[1])
                        if wire["kind"] == "action_result":
                            events.append(wire["data"])
                            if len(events) == 6:
                                break
            finally:
                await stream.aclose()
            assert all(row["request_id"] == request_id for row in events)
            for snapshot, final in zip(events[1::2], records, strict=True):
                assert_receipt_snapshot(snapshot, final)
            assert events[-1] == records[-1]
            assert all(row["result"] is None for row in events[::2])

            duplicate = await client.post("/dashboard/actions/test", json={"target": "oled", "request_id": request_id})
            assert duplicate.raise_for_status().json() == {**first, "replayed": True}
            assert len(main_board.posts) == 3
            denied = await client.post("/dashboard/actions/test", json={"target": "all", "request_id": "rejected"})
            assert denied.status_code == 429
            assert (await client.get("/dashboard/actions")).json()["actions"] == page["actions"]
            assert len([event for event in service.store.events_after(cursor) if event.kind == "action_result"]) == 6

            clock[0] += 3000
            omitted = await client.post("/dashboard/actions/test", json={"target": "oled"})
            assert omitted.status_code == 200 and omitted.json()["actions"][0]["request_id"] is None
            assert omitted.json()["replayed"] is False
            clock[0] += 3000
            minimum = await client.post("/dashboard/actions/test", json={"target": "oled", "request_id": "_"})
            assert minimum.status_code == 200 and minimum.json()["actions"][0]["request_id"] == "_"
            clock[0] += 3000
            accepted = await client.post("/dashboard/actions/test", json={"target": "oled", "request_id": "rejected"})
            assert accepted.raise_for_status().json()["actions"][0]["result"] == "ok"

    asyncio.run(run())


def test_concurrent_manual_requests_share_in_flight_result_after_caller_cancels(main_board, monkeypatch):
    send = actions.Actions.send

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        now = [1000.0]
        monkeypatch.setattr(actions, "monotonic", lambda: now[0])

        async def gated_send(*args):
            entered.set()
            await release.wait()
            return await send(*args)

        monkeypatch.setattr(actions.Actions, "send", gated_send)
        async with action_api(main_board) as (client, _, clock, _), asyncio.timeout(3):
            async def post():
                result = await client.post("/dashboard/actions/test", json={"target": "oled", "request_id": "shared"})
                return result.raise_for_status().json()

            first = asyncio.create_task(post())
            await entered.wait()
            second = asyncio.create_task(post())
            await asyncio.sleep(0)
            assert not second.done()
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first

            now[0] += 61
            clock[0] += 61_000
            third = asyncio.create_task(post())
            await asyncio.sleep(0)
            assert not third.done() and not main_board.posts
            release.set()
            shared = await second
            assert shared == await third and shared["replayed"] is True
            assert len(main_board.posts) == 1

    asyncio.run(run())


def test_manual_request_id_expires_from_acceptance(main_board, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(actions, "monotonic", lambda: now[0])

    async def run():
        async with action_api(main_board) as (client, _, clock, _):
            async def post():
                return (await client.post("/dashboard/actions/test", json={
                    "target": "oled", "request_id": "expires",
                })).raise_for_status().json()

            first = await post()
            clock[0] += 59_000
            now[0] += 59
            assert await post() == {**first, "replayed": True}
            clock[0] += 1_000
            now[0] += 1
            again = await post()
            assert again["group_id"] != first["group_id"] and again["replayed"] is False
            assert len(main_board.posts) == 2

    asyncio.run(run())


def test_manual_request_id_does_not_replay_from_persisted_history(main_board, tmp_path):
    async def run():
        db = tmp_path / "restart.sqlite"
        body = {"target": "oled", "request_id": "before-restart"}
        group_ids = []
        for _ in range(2):
            async with action_api(main_board, db=db) as (client, _, _, _):
                response = (await client.post("/dashboard/actions/test", json=body)).raise_for_status().json()
                assert response["replayed"] is False
                group_ids.append(response["group_id"])
        assert len(set(group_ids)) == len(main_board.posts) == 2

    asyncio.run(run())


def test_old_action_rows_and_replayed_events_have_null_request_id(tmp_path):
    path = tmp_path / "old.sqlite"
    with ServiceStore(path) as store:
        store.db.execute("ALTER TABLE hardware_actions DROP COLUMN request_id")
        store.db.execute(
            "INSERT INTO hardware_actions(action_id,kind,target,group_id,params,detail,ts_ms) "
            "VALUES('prior','display','oled','group','{}','prior',1)"
        )
        store.add_stream("action_result", {"action_id": "prior", "kind": "display"})
        store.add_stream("action_receipt", {"action_id": "prior", "kind": "display"})
        store.add_stream("decision", {"actions": [{"action_id": "prior", "kind": "display"}]})

    with ServiceStore(path) as store:
        row = store.db.execute("SELECT request_id FROM hardware_actions WHERE action_id='prior'").fetchone()
        assert row is not None and row["request_id"] is None
        events = store.events_after(0)
        assert [event.kind for event in events] == ["action_result", "action_result", "decision"]
        assert [event.data["request_id"] for event in events[:2]] == [None, None]
        assert events[2].data["actions"][0]["request_id"] is None


def test_ventilation_reminder_reads_its_decision_and_keeps_every_audited_channel(main_board):
    async def run():
        async with action_api(main_board) as (_, service, _, _):
            group = service.settings.action_map["ventilate"]
            plans = service.actions.group_plans(group, expression=group.expression, include_disabled_voice=True)
            filled = service.actions.decision_plans("ventilate", plans, SimpleNamespace(snapshot={"co2_ppm": 1234}))
            assert [plan.kind for plan in filled] == [plan.kind for plan in plans]
            assert filled[0].params["lines"] == ["CO2 1230 ppm", "Open window?"]
            assert filled[0].params.get("expression") == plans[0].params.get("expression")
            assert filled[-1].kind == "voice" and filled[-1].synthesize
            assert service.actions.decision_plans("ventilate", plans, SimpleNamespace(snapshot={})) == plans

    asyncio.run(run())


@pytest.mark.parametrize(("mode", "outputs"), [
    ("focus", ["display"]),
    ("buddy", ["display", "gesture", "sound", "audio"]),
])
def test_demo_ventilation_uses_the_scripted_outputs(main_board, monkeypatch, mode, outputs):
    demo = load_service_settings(Path(__file__).resolve().parents[1] / "examples" / "demo-service.toml")

    async def run():
        async with action_api(main_board, mode="live", interaction_mode=mode, voice=True,
                              action_map=demo.action_map) as (client, service, clock, _):
            session_id = (await client.post("/sessions/start")).raise_for_status().json()["session_id"]
            service.db.execute(
                "INSERT INTO decisions(decision_id,session_id,ts_ms,mode,candidate,action,variant,"
                "config_version,snapshot,reason) VALUES('ventilation',?,?,'live','pause_check',"
                "'suggest_break','ventilate',?,'{\"co2_ppm\":1234}','fixture')",
                (session_id, clock[0], service.config.version),
            )

            async def synthesize(text):
                assert text.startswith("Your CO2 is at ")
                assert text.endswith("Open the window for a few minutes?")
                return b"\x01\x00" * 200

            monkeypatch.setattr(service.voice_dialogue, "synthesize", synthesize)
            service.actions.dispatch("ventilation", "suggest_break", "ventilate")
            await asyncio.gather(*service.actions.tasks)
            assert [post[1] for post in main_board.posts] == outputs
            assert main_board.posts[0][2]["lines"] == ["CO2 1230 ppm", "Open window?"]
            assert all(action.result == "ok" for action in service.decision("ventilation").actions)

    asyncio.run(run())


def test_rehearsal_connects_real_outputs_without_replacing_fixture_inputs(main_board):
    from tools.reminder_rehearsal import create_rehearsal_app

    async def run():
        previous_timeout = actions.TIMEOUT_SECONDS
        settings = ServiceSettings(
            main_url=main_board.url, main_action_token=TOKEN, camera_url=None,
            environment_source="http", personal_source="http", voice_enabled=False,
            chime_volume=0.02, decision_model_dir="missing", agent={"probes": {"count": 0}},
        )
        app = create_rehearsal_app(settings, ":memory:")
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            assert actions.TIMEOUT_SECONDS == 8.0
            fixture = {
                "type": "EnvReading", "source": "rehearsal_fixture", "event_id": "fixture-co2",
                "ts_ms": app.state.service.store.clock(), "data_origin": "simulated", "status": "valid",
                "co2_ppm": 1200.0, "temperature_c": 24.0, "humidity_pct": 40.0,
            }
            assert (await client.post("/events", json=fixture)).json()["status"] == "accepted"
            response = await client.post("/dashboard/actions/test", json={
                "target": "speaker", "sound": {"name": "chime", "volume": 0.02},
            })
            assert response.raise_for_status().json()["actions"][0]["result"] == "ok"
            assert main_board.posts[-1][1:3] == ("sound", {"name": "chime", "volume": 0.02})
            assert app.state.service.settings.environment_source == "http"
            saved = app.state.service.db.execute(
                "SELECT data_origin FROM events WHERE event_id='fixture-co2'",
            ).fetchone()
            assert saved[0] == "simulated"
        assert actions.TIMEOUT_SECONDS == previous_timeout
    asyncio.run(run())
