import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, Request

import httpx
import pytest

from tools.perception_relay import RelayServer, SnapshotStore, atomic_json, send, validate_snapshot


TOKEN = "relay-test-pairing-key-32-characters"


def snapshot(delta=0, **changes):
    return {
        "source": "studymate_perception", "schema_version": 1,
        "timestamp": (datetime.now(timezone.utc) + timedelta(seconds=delta)).isoformat(),
        "online": True, "activity": "screen_study", "raw_activity": "screen_study",
        "decision_ready": True, "transition_pending": False, "state_duration_seconds": 12,
        **changes,
    }


@pytest.fixture
def receiver(tmp_path):
    path = tmp_path / "received.json"
    with RelayServer(("127.0.0.1", 0), TOKEN, path) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", path
        finally:
            server.shutdown()
            worker.join()


def post(base, value, token=TOKEN, endpoint="/perception"):
    req = Request(base + endpoint, data=json.dumps(value).encode(), headers={
        "Content-Type": "application/json", "X-StudyMate-Perception-Key": token,
    })
    with build_opener(ProxyHandler({})).open(req, timeout=2) as response:
        return json.load(response)


def test_receiver_rejects_unpaired_clients_and_actuator_commands(receiver):
    base, path = receiver
    with pytest.raises(HTTPError) as error:
        post(base, snapshot(), token="wrong-key")
    assert error.value.code == 401
    with pytest.raises(HTTPError) as error:
        post(base, {"kind": "gesture"}, endpoint="/action")
    assert error.value.code == 404
    assert not path.exists()


def test_authenticated_sender_preserves_provenance_without_transferring_frames(receiver, tmp_path):
    base, path = receiver
    source = tmp_path / "perception.json"
    config = tmp_path / "client.json"
    atomic_json(config, {"url": base + "/perception", "token": TOKEN})
    value = snapshot(data_origin="simulated", source_kind="file", frame="must-not-transfer")
    atomic_json(source, value)
    assert send(SimpleNamespace(config=config, state_path=source, once=True)) == 0
    received = json.loads(path.read_text())
    assert received["data_origin"] == "simulated"
    assert received["source_kind"] == "file"
    assert received["timestamp"] == value["timestamp"]
    assert "frame" not in received


@pytest.mark.parametrize("changes", [
    {"online": "true"}, {"activity": []}, {"state_duration_seconds": float("nan")},
    {"transition_pending": True}, {"timestamp": "2026-12-03T12:00:00"},
    {"reason": {"frame": "not-a-summary"}}, {"data_origin": "guessed"},
])
def test_invalid_snapshots_are_rejected(changes):
    with pytest.raises(ValueError):
        validate_snapshot(snapshot(**changes))


def test_stale_or_out_of_order_snapshots_do_not_replace_current_state(receiver):
    base, path = receiver
    newest = snapshot()
    assert post(base, newest)["status"] == "accepted"
    assert post(base, newest)["status"] == "duplicate"
    for older in (snapshot(-30), snapshot(-1), snapshot(30)):
        with pytest.raises(HTTPError) as error:
            post(base, older)
        assert error.value.code == 422
    assert json.loads(path.read_text())["timestamp"] == newest["timestamp"]


def test_relay_file_drives_activity_and_expires_without_a_sender(tmp_path):
    from studymate.agent.http_service import create_app
    from studymate.agent.service_types import ServiceSettings

    async def run():
        state_file = tmp_path / "latest.json"
        value = snapshot(data_origin="simulated")
        SnapshotStore(state_file).save(value)
        now = [int(datetime.fromisoformat(value["timestamp"]).timestamp() * 1000) + 100]
        settings = ServiceSettings(
            environment_source="http", personal_source="file", perception_file=str(state_file),
            camera_url=None, main_url=None, decision_model_dir="missing",
        )
        app = create_app(":memory:", settings=settings, force_fake=True, clock=lambda: now[0],
                         defer_perception_start=True)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            app.state.service.step(now[0])
            state = (await client.get("/state")).json()
            assert state["state"]["state"] == "engaged"
            assert state["slots"]["personal"]["data_origin"] == "simulated"
            now[0] += 21_000
            app.state.service.step(now[0])
            assert (await client.get("/state")).json()["state"]["state"] == "unknown"
    asyncio.run(run())
