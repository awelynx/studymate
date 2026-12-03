import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
from types import SimpleNamespace

import httpx

from studymate.agent.config import load_config
from studymate.agent.decision_model import ACTIONS, Prediction
from studymate.agent.fast_decisions import DecisionEngine
from studymate.agent.http_service import create_app, subscribe
from studymate.agent.probe_options import ACTIVITIES, ENERGIES, QUESTIONS, SUITABILITIES
from studymate.agent.service_types import EVENT_PAGE_LIMIT, ServiceSettings


def test_dashboard_config_returns_optional_video_preview_url(tmp_path):
    async def run(settings):
        app = create_app(tmp_path / f"{id(settings)}.db", settings=settings, force_fake=True)
        transport = httpx.ASGITransport(app=app)
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/dashboard/config")
            assert response.status_code == 200
            # API routes keep priority over the static dashboard mounted at "/".
            assert (await client.get("/health")).json()["model_backend"] == "fake"
            return response.json()

    base = {"personal_source": "http", "environment_source": "http", "timezone": "UTC"}
    manual_group = [
        {"target": "oled", "kind": "display"},
        {"target": "servo", "kind": "gesture"},
        {"target": "speaker", "kind": "sound"},
    ]
    assert asyncio.run(run(ServiceSettings(**base))) == {
        "video_preview_url": None, "manual_group": manual_group, "manual_actions_configured": False,
    }
    configured = ServiceSettings(
        **base, voice_enabled=True, video_preview_url="http://127.0.0.1:8081/stream.mjpg", main_action_token="fixture",
    )
    assert asyncio.run(run(configured)) == {
        "video_preview_url": "http://127.0.0.1:8081/stream.mjpg",
        "manual_group": [*manual_group, {"target": "speaker", "kind": "voice"}],
        "manual_actions_configured": True,
    }


def test_camera_preview_requires_a_dashboard_request_and_configured_camera():
    async def run():
        app = create_app(":memory:", settings=ServiceSettings(personal_source="http"), force_fake=True, clock=lambda: NOW)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.get("/dashboard/camera-preview")).status_code == 422
            response = await client.get("/dashboard/camera-preview", headers={"X-StudyMate-Preview": "1"})
            assert (response.status_code, response.json()["detail"]) == (503, "camera_unconfigured")
            assert (await client.get("/dashboard/camera-preview/status")).json() == {
                "status": "camera_unavailable", "retrying": False, "since_ms": NOW, "server_now_ms": NOW,
                "next_retry_ms": None, "remaining_seconds": None,
                "reason": "camera_unconfigured", "error": "camera_unconfigured",
            }

    asyncio.run(run())


def test_dashboard_accelerometer_relays_feather_json(monkeypatch):
    async def run():
        app = create_app(":memory:", force_fake=True, clock=lambda: NOW)
        app.state.service = SimpleNamespace(devices=SimpleNamespace(main=SimpleNamespace(url="http://feather.local")))
        axes = [-0.3, 0.1, -0.95]
        body = {"status": "valid", "axes_g": axes, "device_ms": 123_000, "age_ms": 25, "data_origin": "real"}

        def feather(request):
            assert str(request.url) == "http://feather.local/motion"
            return httpx.Response(200, json=body)

        client_type = httpx.AsyncClient
        async with client_type(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_type(transport=httpx.MockTransport(feather), **kwargs))
            response = (await client.get("/dashboard/accelerometer")).raise_for_status()
            assert response.json() == {"status": "valid", "axes_g": axes, "device_ms": 123_000,
                                       "ts_ms": NOW - 25, "data_origin": "real"}
            assert response.headers["Cache-Control"] == "no-store"
            body.pop("age_ms")
            assert (await client.get("/dashboard/accelerometer")).status_code == 503

            body.pop("device_ms")
            legacy = (await client.get("/dashboard/accelerometer")).raise_for_status().json()
            assert legacy == {"status": "valid", "axes_g": axes, "device_ms": None,
                              "ts_ms": None, "data_origin": "real"}

            body.clear()
            body.update(status="warming_up", device_ms=None, age_ms=None, data_origin="real")
            idle = (await client.get("/dashboard/accelerometer")).raise_for_status().json()
            assert idle == {"status": "warming_up", "axes_g": None, "device_ms": None,
                            "ts_ms": None, "data_origin": "real"}

            body["status"] = "valid"
            assert (await client.get("/dashboard/accelerometer")).status_code == 503

    asyncio.run(run())


NOW = 1_800_000_000_000


@asynccontextmanager
async def dashboard_api(*, config=None, mode="baseline", settings=None):
    clock = [NOW]
    settings = settings or ServiceSettings(personal_source="http", environment_source="http", timezone="UTC")
    app = create_app(":memory:", settings=settings, config=config, clock=lambda: clock[0], mode=mode, force_fake=True)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        yield client, app.state.service, clock


def perception(ts_ms, **changes):
    return {
        "source": "studymate_perception", "schema_version": 1,
        "timestamp": datetime.fromtimestamp(ts_ms / 1000, timezone.utc).isoformat(),
        "online": True, "decision_ready": True, "transition_pending": False, "raw_activity": "pause",
        "activity": "pause", "target_status": "verified", "reason": "fixture", "facial_expression": "neutral",
        "state_duration_seconds": 12, **changes,
    }


def reading(event_id, ts_ms, source="demo_air"):
    return {
        "type": "EnvReading", "event_id": event_id, "ts_ms": ts_ms, "source": source,
        "data_origin": "simulated", "co2_ppm": 800, "temperature_c": 22.5, "humidity_pct": 45, "status": "valid",
    }


def test_dashboard_state_perception_and_start_time():
    async def run():
        async with dashboard_api() as (client, service, clock):
            idle = (await client.get("/state")).json()
            assert idle["started_ms"] is None and idle["state"]["perception"] is None
            await client.post("/sessions/start")
            clock[0] += 2000
            raw = perception(clock[0], online=False, reason="session_ended", extra_fixture={"nested": 1})
            assert (await client.post("/events", json=raw)).json()["status"] == "accepted"
            service.step(clock[0])
            snapshot = (await client.get("/state")).json()
            assert snapshot["session_id"] and snapshot["started_ms"] == NOW + 1
            assert snapshot["state"]["perception"] == raw and snapshot["state"]["state"] == "unknown"
            assert service.store.events_after(0)[-1].data["state"]["perception"] == raw
            assert "extra_fixture" not in service.chat.context(1, "hello", [])
            clock[0] += 1000
            person = {"type": "PersonSignal", "event_id": "person-1", "ts_ms": clock[0], "source": "desk",
                      "data_origin": "simulated", "label": "screen_study", "quality": 0.9}
            assert (await client.post("/events", json=person)).json()["status"] == "accepted"
            service.step(clock[0])
            assert (await client.get("/state")).json()["state"]["perception"] is None
            await client.post("/sessions/stop")
            assert (await client.get("/state")).json()["started_ms"] is None
    asyncio.run(run())


def test_dashboard_event_queries_are_bounded_and_page_by_time_or_sequence():
    async def run():
        async with dashboard_api() as (client, service, clock):
            packets = [
                reading("new-first", NOW + 20), reading("other", NOW + 15, "other-air"),
                reading("older", NOW + 10), reading("same-time", NOW + 20), perception(NOW + 21),
            ]
            await client.post("/events/batch", json={"events": packets})
            key = (await client.post("/sessions/start")).json()["session_id"]
            await client.post("/feedback", json={"response": "state", "correct_state": "pause"})
            filters = {"source": "demo_air", "type": "EnvReading", "limit": 1}

            async def take(order):
                params = {**filters, "order": order}
                found = []
                while True:
                    page = (await client.get("/events", params=params)).raise_for_status().json()
                    event = page["events"][0]
                    assert event["type"] == "EnvReading" and event["payload"]["status"] == "valid"
                    assert event["source"] == "demo_air" and page["order"] == order
                    found.append(event["event_id"])
                    if page["next_before_seq"] is None:
                        return found
                    params["before_seq"] = page["next_before_seq"]
                    if page["next_before"] is not None:
                        params["before"] = page["next_before"]

            assert await take("seq") == ["same-time", "older", "new-first"]
            assert await take("time") == ["same-time", "new-first", "older"]
            strictly_earlier = (await client.get("/events", params={"before": NOW + 20})).json()
            assert all(row["ts_ms"] < NOW + 20 for row in strictly_earlier["events"])
            env = (await client.get("/events/environment", params={"since": NOW + 10, "until": NOW + 15})).json()
            assert [event["event_id"] for event in env["events"]] == ["other", "older"]
            assert not (await client.get("/events", params={"type": "FeedbackRecorded"})).json()["events"]
            assert key is not None
            for url in ("/events", "/events/environment"):
                assert (await client.get(url, params={"limit": EVENT_PAGE_LIMIT + 1})).status_code == 422
                assert (await client.get(url, params={"since": NOW + 20, "until": NOW + 10})).status_code == 422
    asyncio.run(run())


def test_dashboard_health_actual_source_provenance_and_configured_staleness(tmp_path):
    async def run():
        file = tmp_path / "fixture.json"
        file.write_text(json.dumps(perception(NOW)), encoding="utf-8")
        config = tmp_path / "decisions.toml"
        config.write_text("[state]\nsignal_seconds=24\n[environment]\nvalid_seconds=140\n")
        settings = ServiceSettings(personal_source="file", perception_file=str(file), environment_source="simulated")
        async with dashboard_api(config=load_config(config), settings=settings) as (client, service, clock):
            await client.post("/events", json={"source": "broken", "type": "EnvReading"})
            await client.post("/events", json={**reading("rejected", NOW), "source": "simulated_environment"})
            health = (await client.get("/health")).raise_for_status().json()
            assert (health["signal_seconds"], health["valid_seconds"]) == (24, 140)
            src = health["sources"]
            assert src["studymate_perception"] == {
                "last_received_ms": NOW, "invalid_count": 0, "slot": "personal",
                "source_type": "file", "data_origin": "real",
            }
            assert src["simulated_environment"]["slot"] == "environment"
            assert src["simulated_environment"]["source_type"] == src["simulated_environment"]["data_origin"] == "simulated"
            assert src["simulated_environment"]["invalid_count"] == 1
            assert src["broken"]["slot"] == "environment" and src["broken"]["source_type"] == "http"
            assert src["broken"]["data_origin"] is None
            service.db.execute("DELETE FROM source_details WHERE source='studymate_perception'")
            legacy = (await client.get("/health")).json()["sources"]["studymate_perception"]
            assert legacy == src["studymate_perception"]
    asyncio.run(run())


def confirm_board_outputs(service, monkeypatch):
    def dispatch(decision_id, action, variant):
        plan = service.actions.plans("short_rest")[0]
        request = service.actions.request("fixture-group", plan, decision_id)
        service.actions.finish(request.action_id, "ok")

    monkeypatch.setattr(service.actions, "dispatch", dispatch)


def test_dashboard_decision_model_fields_and_feedback_on_http_and_sse(monkeypatch):
    async def run():
        async with dashboard_api(mode="live") as (client, service, clock):
            confirm_board_outputs(service, monkeypatch)
            probabilities = dict.fromkeys(ACTIONS, 0.0) | {"short_rest": 1.0}
            model = SimpleNamespace(
                env_defaults={"co2_ppm": 600, "co2_slope_10m": 0},
                encoding=SimpleNamespace(names=("fixture",), vector=lambda card: [card["pause_s"]]),
                predict=lambda _: Prediction("short_rest", probabilities, []),
            )
            service.decision_engine = DecisionEngine(service.config, model)
            key = (await client.post("/sessions/start", json={"goal_minutes": 0.01})).json()["session_id"]
            clock[0] += 700
            service.step(clock[0])
            clock[0] += 1200
            await client.post("/events", json=perception(clock[0]))
            service.step(clock[0])
            decisions = (await client.get("/decisions", params={"session_id": key})).json()
            blocked, emitted = decisions
            assert blocked["hard_rule"] == "person_stale" and blocked["probabilities"] is None
            assert emitted["backend"] == "xgboost" and emitted["model_version"] == "mvp"
            assert emitted["probabilities"] == probabilities and emitted["hard_rule"] is None
            assert not emitted["feedback_answered"] and emitted["feedback"] is None and emitted["feedback_ts_ms"] is None
            clock[0] += 100
            result = await client.post("/feedback", json={"decision_id": emitted["decision_id"], "response": "wait"})
            assert result.status_code == 200
            updated = (await client.get("/decisions", params={"session_id": key})).json()[-1]
            assert updated["feedback_answered"] and updated["feedback"] == "wait" and updated["feedback_ts_ms"] == clock[0]
            decision_events = [event for event in service.store.events_after(0) if event.kind == "decision"]
            assert decision_events[-1].seq > decision_events[-2].seq
            assert decision_events[-1].data == updated
            assert decision_events[-2].data == emitted
            await client.post("/sessions/stop")
            assert (await client.post(f"/records/{key}/recompute")).json()["decisions"][-1] == updated
    asyncio.run(run())


def test_dashboard_decision_contract_when_using_rules():
    async def run():
        settings = ServiceSettings(personal_source="http", environment_source="http", decision_model_dir="missing")
        async with dashboard_api(settings=settings) as (client, service, clock):
            key = (await client.post("/sessions/start", json={"goal_minutes": 0.01})).json()["session_id"]
            clock[0] += 700
            service.step(clock[0])
            decision, = (await client.get("/decisions", params={"session_id": key})).json()
            assert decision["backend"] == "rules"
            assert decision["model_version"] is None and decision["probabilities"] is None
            assert decision["hard_rule"] == "person_stale"
    asyncio.run(run())


def test_uncalibrated_snapshot_uses_existing_state_map_and_marks_decisions():
    async def run():
        async with dashboard_api() as (client, service, clock):
            session = (await client.post("/sessions/start", json={"goal_minutes": .01})).json()["session_id"]
            for activity, expected in (("screen_study", "engaged"), ("pause", "pause"), ("away", "away")):
                clock[0] += 1500
                sent = await client.post("/events", json=perception(
                    clock[0], activity=activity, raw_activity=activity,
                    reason="uncalibrated_fallback", calibration="fallback",
                ))
                assert sent.json()["status"] == "accepted"
                service.step(clock[0])
                state = (await client.get("/state")).json()["state"]
                assert state["state"] == expected
                assert state["perception"]["calibration"] == "fallback"
            decisions = (await client.get("/decisions", params={"session_id": session})).json()
            pause = next(item for item in decisions if item["snapshot"]["state"] == "pause")
            assert pause["action"] != "deferred" and pause["snapshot"]["calibration"] == "fallback"
    asyncio.run(run())


def test_dashboard_profile_lists_versions_and_health_returns_mutable_current_after_edit():
    async def run():
        async with dashboard_api() as (client, service, clock):
            event = reading("reference", NOW) | {"data_origin": "real"}
            await client.post("/events", json=event)
            result = (await client.post("/profile/proposals", json={
                "action": "add", "category": "habit", "text": "原始条目", "evidence": ["reference"], "sample_count": 1,
            })).json()
            key = (await client.post("/sessions/start")).json()["session_id"]
            frozen = (await client.get("/state")).json()["profile_version"]
            initial = (await client.get("/health")).json()["profile_version"]
            assert initial != frozen
            edit = await client.patch("/profile/" + result["entry_id"], json={"text": "修改内容"})
            assert edit.json()["status"] == "accepted"
            health = (await client.get("/health")).json()
            current = health["profile_version"]
            assert current != initial and (await client.get("/state")).json()["profile_version"] == frozen
            versions = (await client.get("/profile/versions")).json()
            assert [(row["version"], row["session_id"], row["frozen"]) for row in versions] == [
                (current, None, False), (frozen, key, True),
            ]
            fresh = (await client.get(f"/profile/versions/{current}")).raise_for_status().json()
            former = (await client.get(f"/profile/versions/{frozen}")).raise_for_status().json()
            assert fresh["entries"][0]["text"] == "修改内容" and former["entries"][0]["text"] == "原始条目"
            assert former["history_context_fields"] == ["at_goal"]
    asyncio.run(run())


def test_dashboard_probe_copy_matches_shared_labels():
    async def run():
        async with dashboard_api() as (client, _, _):
            options = (await client.get("/probes/options")).raise_for_status().json()
            for item, (title, labels) in zip(options["questions"], QUESTIONS, strict=True):
                assert item["title"] == title and options[item["key"]] == list(labels)
            assert options["option_labels"] == ACTIVITIES | ENERGIES | SUITABILITIES
            assert (await client.get("/openapi.json")).status_code == 200
    asyncio.run(run())


def test_dashboard_heartbeat_uses_config_and_survives_unrelated_events():
    assert ServiceSettings().stream_heartbeat_seconds == 15

    async def run():
        settings = ServiceSettings(personal_source="http", environment_source="http", stream_heartbeat_seconds=0.05)
        async with dashboard_api(settings=settings) as (_, service, clock):
            service.db.execute("INSERT INTO chat_turns(user_message,started_ms,status) VALUES('demo',?,'running')", (clock[0],))
            subscription = subscribe(service, 0, 1)

            async def unrelated():
                for _ in range(30):
                    await asyncio.sleep(0.01)
                    service.store.add_stream("state", {})

            task = asyncio.create_task(unrelated())
            try:
                assert await asyncio.wait_for(anext(subscription), 0.2) == ": heartbeat\n\n"
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await subscription.aclose()
    asyncio.run(run())


def test_dashboard_static_mount_when_present_and_api_priority(tmp_path, monkeypatch):
    async def run():
        dist = tmp_path / "dist"
        monkeypatch.setattr("studymate.agent.http_service.DASHBOARD_ROOT", dist)
        async with dashboard_api() as (client, _, _):
            assert (await client.get("/")).status_code == 404
        dist.mkdir()
        (dist / "index.html").write_text("<h1>Fixture dashboard</h1>")
        async with dashboard_api() as (client, _, _):
            assert (await client.get("/")).text == "<h1>Fixture dashboard</h1>"
            config = (await client.get("/dashboard/config")).raise_for_status().json()
            assert config["video_preview_url"] is None and config["manual_group"]
            assert (await client.get("/events")).json()["events"] == []
    asyncio.run(run())



def test_dashboard_stream_latest_cursor_and_resume_header(monkeypatch):
    import studymate.agent.http_service as http_service

    async def first_frame(service, after):
        service.store.add_stream("state", {"fixture": "new"})
        stream = subscribe(service, after)
        try:
            yield await anext(stream)
        finally:
            await stream.aclose()

    monkeypatch.setattr(http_service, "subscribe", first_frame)

    async def run():
        async with dashboard_api() as (client, service, _):
            first = service.store.add_stream("state", {"fixture": "old"})
            last = service.store.add_stream("state", {"fixture": "deleted"})
            service.db.execute("DELETE FROM service_events WHERE seq=?", (last,))
            health = (await client.get("/health")).raise_for_status().json()
            assert health["latest_event_seq"] == last
            response = await client.get("/events/stream", params={"after": "latest", "epoch": health["epoch"]})
            assert response.status_code == 200 and f"id: {last + 1}\n" in response.text
            assert response.headers["X-StudyMate-Epoch"] == health["epoch"]
            assert json.loads(response.text.split("data: ", 1)[1])["epoch"] == health["epoch"]
            assert "new" in response.text and "old" not in response.text
            resumed = await client.get("/events/stream?after=latest", headers={"Last-Event-ID": str(first)})
            assert f"id: {last + 1}\n" in resumed.text
            numeric = await client.get(f"/events/stream?after={first-1}")
            assert f"id: {first}\n" in numeric.text and "old" in numeric.text
            for invalid in ("future", "-1", str(2**63)):
                assert (await client.get(f"/events/stream?after={invalid}")).status_code == 422
    asyncio.run(run())


def test_dashboard_proxies_video_sources_and_switch_results():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    calls = []
    private_address = "https://demo:password@example.invalid/live?secret=token"

    class Control(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, status, payload):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            calls.append((self.path, self.headers["Host"]))
            self.reply(200, {"current_id": "camera:0", "sources": [
                {"id": "camera:0", "kind": "camera", "value": 0, "label": "摄像头 0"},
                {"id": "desk", "kind": "http", "value": private_address, "label": private_address},
            ]})

        def do_POST(self):
            assert float(self.headers["X-StudyMate-Switch-Timeout-Seconds"]) == 5
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, payload))
            if payload == {"id": "desk"}:
                self.reply(200, {"ok": True, "current_id": "desk", "error": None})
            else:
                self.reply(409, {"ok": False, "current_id": "desk", "error": "source_open_failed"})

    async def run(port, expected_error=None):
        app = create_app(":memory:", settings=ServiceSettings(perception_control_port=port), force_fake=True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/dashboard/video-sources")
            assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
            listing = response.json()
            if expected_error:
                assert listing == {
                    "reachable": False, "sources": [], "current_id": None, "error": expected_error,
                    "switching": False, "switching_to": None,
                }
                switch = await client.post("/dashboard/video-source", json={"id": "desk"})
                assert switch.json() == {"reachable": False, "ok": False, "current_id": None, "error": expected_error}
                return
            assert listing == {
                "reachable": True, "current_id": "camera:0", "error": None, "switching": False,
                "switching_to": None, "sources": [
                    {"id": "camera:0", "kind": "camera", "value": 0, "label": "摄像头 0"},
                    {"id": "desk", "kind": "http", "value": "example.invalid/live", "label": "example.invalid/live"},
                ],
            }
            res = await client.post("/dashboard/video-source", json={"id": "desk"})
            assert res.json() == {"reachable": True, "ok": True, "current_id": "desk", "error": None}
            error = await client.post("/dashboard/video-source", json={"id": "clip"})
            assert error.json() == {
                "reachable": True, "ok": False, "current_id": "desk", "error": "source_open_failed",
            }
            invalid = await client.post("/dashboard/video-source", json={"id": "desk", "value": "new path"})
            assert invalid.status_code == 422

    with ThreadingHTTPServer(("127.0.0.1", 0), Control) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            asyncio.run(run(server.server_port))
        finally:
            server.shutdown()
            thread.join()
        port = server.server_port
    assert calls == [
        ("/control/sources", f"127.0.0.1:{port}"),
        ("/control/source", {"id": "desk"}), ("/control/source", {"id": "clip"}),
    ]
    asyncio.run(run(port, "perception_unavailable"))
    asyncio.run(run(None, "perception_unconfigured"))


def test_dashboard_video_switch_timeout_returns_failure_and_allows_refresh():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Event, Thread

    requested, release = Event(), Event()
    current = ["camera:0"]
    headers = []

    class Control(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            headers.append(float(self.headers["X-StudyMate-Switch-Timeout-Seconds"]))
            selected = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["id"]
            requested.set()
            if release.wait(3):
                current[0] = selected
            self.close_connection = True

        def do_GET(self):
            switching = requested.is_set() and current[0] != "clip"
            body = json.dumps({
                "current_id": current[0], "sources": [], "switching": switching,
                "switching_to": "clip" if switching else None,
            }).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    async def run(port):
        settings = ServiceSettings(perception_control_port=port, video_source_switch_timeout_seconds=0.3)
        app = create_app(":memory:", settings=settings, force_fake=True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            answer = await client.post("/dashboard/video-source", json={"id": "clip"})
            assert requested.is_set() and headers == [0.3]
            assert answer.status_code == 200
            assert answer.json() == {"reachable": False, "ok": False, "current_id": None, "error": "switch_timeout"}
            pending = (await client.get("/dashboard/video-sources")).json()
            assert pending["current_id"] == "camera:0"
            assert pending["switching"] is True and pending["switching_to"] == "clip"
            release.set()
            async with asyncio.timeout(2):
                while (listing := (await client.get("/dashboard/video-sources")).json())["current_id"] != "clip":
                    await asyncio.sleep(0.01)
                assert listing["switching"] is False and listing["switching_to"] is None

    with ThreadingHTTPServer(("127.0.0.1", 0), Control) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            asyncio.run(run(server.server_port))
        finally:
            release.set()
            server.shutdown()
            thread.join()


def test_file_replay_marks_state_decisions_record_and_rejects_profile_evidence(monkeypatch):
    async def run():
        probabilities = dict.fromkeys(ACTIONS, 0.0) | {"short_rest": 1.0}
        model = SimpleNamespace(
            env_defaults={"co2_ppm": 600, "co2_slope_10m": 0},
            encoding=SimpleNamespace(names=("fixture",), vector=lambda card: [card["pause_s"]]),
            predict=lambda _: Prediction("short_rest", probabilities, []),
        )
        async with dashboard_api(mode="live") as (client, service, clock):
            confirm_board_outputs(service, monkeypatch)
            service.decision_engine = DecisionEngine(service.config, model)
            session = (await client.post("/sessions/start", json={"goal_minutes": 0.01})).json()["session_id"]
            clock[0] += 1_900
            fields = {"source_id": "fixture-clip", "source_kind": "file", "replay": True,
                      "calibration_source_mismatch": True}
            raw = perception(clock[0], **fields)
            assert (await client.post("/events", json=raw)).json()["status"] == "accepted"
            event_id = f"studymate_perception:{raw['timestamp']}"
            service.step(clock[0])
            assert (await client.get("/state")).json()["state"]["perception"] == raw
            decisions = (await client.get("/decisions", params={"session_id": session})).json()
            assert decisions[-1]["action"] == "suggest_break" and decisions[-1]["model_action"] == "short_rest"
            assert decisions[-1]["contains_replay_data"] and not decisions[-1]["contains_simulated_data"]
            events = [event for event in service.store.events_after(0) if event.kind == "decision"]
            assert events[-1].data == decisions[-1]
            clock[0] += 100
            assert (await client.post("/feedback", json={
                "decision_id": decisions[-1]["decision_id"], "response": "accept",
            })).status_code == 200
            clock[0] += 1
            # Decisions stay marked for a session that used both replay and camera signals.
            await client.post("/events", json=perception(clock[0], source_id="camera:0", source_kind="camera"))
            service.step(clock[0])
            await client.post("/sessions/stop")
            record = (await client.post(f"/records/{session}/recompute")).json()
            assert record["contains_replay_data"] and record["data_origin"] == "real"
            assert record["decisions"][-1]["contains_replay_data"]
            assert (await client.get(f"/records/{session}")).json() == record
            await service.consolidate(session)
            assert (await client.get(f"/records/{session}")).json()["summary"]["contains_replay_data"]
            assert service.decision_history(clock[0] + 100)["acceptance_counts"] == {}
            for reference in (event_id, session):
                answer = await client.post("/profile/proposals", json={
                    "action": "add", "text": "回放证据", "category": "habit", "evidence": [reference],
                    "sample_count": 1,
                })
                assert answer.json()["reason"] == "replay_evidence"

    asyncio.run(run())
