from array import array
import asyncio
from datetime import datetime, timezone
import json
import stat
from types import SimpleNamespace

import httpx
import pytest

from perception import enrollment as enrollment_module
from perception.enrollment import EMBEDDING_SIZE, EnrollmentControl, EnrollmentStore
from studymate.agent.http_service import create_app, subscribe
from studymate.agent.service_types import ServiceSettings
from studymate.agent.video_control import EnrollmentObservation, EnrollmentRequest


FIRST = [1.0, *([0.0] * (EMBEDDING_SIZE - 1))]
SECOND = [0.0, 1.0, *([0.0] * (EMBEDDING_SIZE - 2))]


class Verifier:
    embedding = None

    @property
    def enrolled(self):
        return self.embedding is not None

    def load_embedding(self, vector):
        self.embedding = list(vector)

    def enrollment_embedding(self, _frame, faces):
        return array("f", faces[0]) if len(faces) == 1 else None

    def clear(self):
        self.embedding = None


@pytest.fixture
def storage(tmp_path):
    return EnrollmentStore(tmp_path / "data/local/perception-enrollment.json", model_name="sface", model_version="2021dec")


def test_enrollment_overwrites_only_after_valid_frame_and_restores_after_restart(storage):
    original = EnrollmentControl(Verifier(), storage)
    assert original.snapshot_fields() == {"enrolled": False, "enrollment_reason": "not_enrolled", "enrollment": None}
    accepted, active_id = original.request()
    assert accepted and original.request() == (False, active_id)
    assert original.process(None, [FIRST])
    assert stat.S_IMODE(storage.path.stat().st_mode) == 0o600
    saved = json.loads(storage.path.read_bytes())
    assert saved == {
        "embedding": FIRST, "enrolled_ms": saved["enrolled_ms"], "sample_count": 1,
        "model_name": "sface", "model_version": "2021dec",
    }
    assert saved["enrolled_ms"] > 0

    restored = EnrollmentControl(Verifier(), storage)
    assert restored.verifier.embedding == FIRST
    assert restored.snapshot_fields() == {
        "enrolled": True, "enrollment_reason": None,
        "enrollment": {"enrolled_ms": saved["enrolled_ms"], "sample_count": 1},
    }
    accepted, active_id = restored.request()
    assert accepted
    assert not restored.process(None, [])
    assert restored.verifier.embedding == FIRST and json.loads(storage.path.read_bytes()) == saved

    assert restored.request() == (False, active_id) and restored.process(None, [SECOND])
    updated, reason = storage.load()
    assert reason is None and restored.verifier.embedding == updated["embedding"] == SECOND
    assert restored.snapshot_fields()["enrollment"] == {"enrolled_ms": updated["enrolled_ms"], "sample_count": 1}
    assert list(storage.path.parent.iterdir()) == [storage.path]
    assert restored.request()[0]
    restored.clear()
    assert restored.process(None, [FIRST])  # Clear canceled the queued enrollment and reset the pipeline.
    assert not restored.verifier.enrolled and not storage.path.exists() and restored.snapshot_fields()["enrollment"] is None
    assert EnrollmentControl(Verifier(), storage).snapshot_fields()["enrollment_reason"] == "not_enrolled"
    restored.clear()


@pytest.mark.parametrize("field", ["model_name", "model_version"])
def test_enrollment_model_mismatch(storage, field):
    storage.save(FIRST, sample_count=1)
    saved = json.loads(storage.path.read_bytes())
    storage.path.write_text(json.dumps({**saved, field: "different"}), encoding="utf-8")
    restored = EnrollmentControl(Verifier(), storage)
    assert restored.snapshot_fields() == {
        "enrolled": False, "enrollment_reason": "enrollment_model_mismatch", "enrollment": None,
    }


def test_enrollment_load_failure_on_unsafe_permissions_and_corrupt_data(storage):
    storage.save(FIRST, sample_count=1)
    storage.path.chmod(0o644)
    assert storage.load() == (None, "enrollment_load_failed")
    storage.path.chmod(0o600)
    storage.path.write_text("invalid", encoding="utf-8")
    assert storage.load() == (None, "enrollment_load_failed")


def test_failed_enrollment_writes_leave_previous_identity_intact(storage, monkeypatch):
    saved = storage.save(FIRST, sample_count=1)
    restored = EnrollmentControl(Verifier(), storage)

    def unable_to_write(*args, **kwargs):
        raise PermissionError

    monkeypatch.setattr(storage, "save", unable_to_write)
    assert restored.request()[0]
    assert not restored.process(None, [SECOND])
    assert restored.snapshot_fields() == {
        "enrolled": True, "enrollment_reason": "enrollment_save_failed",
        "enrollment": {"enrolled_ms": saved["enrolled_ms"], "sample_count": 1},
    }
    assert restored.verifier.embedding == FIRST and storage.load() == (saved, None)
    monkeypatch.setattr(storage, "clear", unable_to_write)
    with pytest.raises(PermissionError):
        restored.clear()
    assert restored.verifier.embedding == FIRST and storage.load() == (saved, None)


@pytest.mark.parametrize("has_previous", [False, True])
def test_enrollment_timeout_uses_full_window_and_keeps_old_record(storage, monkeypatch, has_previous):
    saved = storage.save(FIRST, sample_count=1) if has_previous else None
    now = 100.0
    monkeypatch.setattr(enrollment_module, "monotonic", lambda: now)
    control = EnrollmentControl(Verifier(), storage)
    enrollment_id = "a" * 32
    assert control.request(enrollment_id) == (True, enrollment_id)
    assert not control.process(None, [])
    now += 9.99
    assert control.result(enrollment_id) is None
    now = 110.0
    # The control endpoint can finish an offline request without a new camera frame.
    result = control.result(enrollment_id)["attempt"]
    assert result == {"enrollment_id": enrollment_id, "outcome": "no_qualified_frames", "at_ms": result["at_ms"]}
    assert not control.process(None, [SECOND])
    assert storage.load()[0] == saved
    assert control.result(enrollment_id)["attempt"] == result


@pytest.mark.parametrize("case,status,reason", [
    ("saved", "running", None),
    ("missing", "needs_enrollment", "not_enrolled"),
    ("mismatch", "needs_enrollment", "enrollment_model_mismatch"),
    ("corrupt", "needs_enrollment", "enrollment_load_failed"),
])
def test_perception_status_returns_only_loaded_enrollment_metadata(storage, tmp_path, monkeypatch, case, status, reason):
    monkeypatch.chdir(tmp_path)
    expected = None
    if case != "missing":
        record = storage.save(FIRST, sample_count=3)
        if case == "saved":
            expected = {"enrolled_ms": record["enrolled_ms"], "sample_count": 3}
        elif case == "mismatch":
            storage.path.write_text(json.dumps({**record, "model_version": "different"}), encoding="utf-8")
        else:
            storage.path.write_text("invalid", encoding="utf-8")
    enrollment = EnrollmentControl(Verifier(), storage)
    timestamp = datetime(2026, 12, 3, tzinfo=timezone.utc)
    now = int(timestamp.timestamp() * 1000)

    async def run():
        app = create_app(":memory:", force_fake=True, defer_perception_start=True, clock=lambda: now,
                         settings=ServiceSettings(perception_managed=True, main_url=None, camera_url=None,
                                                  environment_source="http"))
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            perception = app.state.service.perception
            perception.process = SimpleNamespace(returncode=None)
            perception.update("starting", started_ms=now)
            perception.path.parent.mkdir(parents=True, exist_ok=True)
            perception.path.write_text(json.dumps({
                "source": "studymate_perception", "timestamp": timestamp.isoformat(), "schema_version": 1,
                "activity": "unknown", "online": True, **enrollment.snapshot_fields(),
            }), encoding="utf-8")
            body = (await client.get("/dashboard/perception-status")).raise_for_status().json()
            assert (body["status"], body["reason"], body["enrolled"], body["enrollment"]) == (
                status, reason, expected is not None, expected,
            )
            assert body["last_enrollment"] is None

    asyncio.run(run())


def test_delete_enrollment_via_service_and_loopback_control(storage):
    pytest.importorskip("cv2")
    from perception.local_preview import LocalPerceptionServer

    storage.save(FIRST, sample_count=1)
    enrollment = EnrollmentControl(Verifier(), storage)
    server = LocalPerceptionServer(0, preview=False, enrollment=enrollment)
    server.start()

    async def run():
        app = create_app(":memory:", force_fake=True, settings=ServiceSettings(
            perception_control_port=server.server_port, main_url=None, camera_url=None,
            environment_source="http", personal_source="http",
        ))
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            endpoint = "/dashboard/perception/enroll"
            active_id = "b" * 32
            assert enrollment.request(active_id) == (True, active_id)
            busy = (await client.post(endpoint)).json()
            assert busy == {"reachable": True, "ok": False, "error": "source_busy", "enrollment_id": active_id}
            enrollment.result(active_id, cancel=True)
            assert (await client.post(endpoint)).json()["ok"]
            assert (await client.delete(endpoint)).json() == {"reachable": True, "ok": True, "error": None}
            assert not storage.path.exists() and not enrollment.verifier.enrolled and not enrollment.pending
            assert (await client.delete(endpoint)).json()["ok"]

    try:
        asyncio.run(run())
    finally:
        server.close()


@pytest.mark.parametrize("outcome,has_previous", [
    ("saved", False), ("no_qualified_frames", True), ("save_failed", False),
    ("save_failed", True), ("cancelled", False),
])
def test_dashboard_enrollment_terminal_event_and_status(storage, tmp_path, monkeypatch, outcome, has_previous):
    pytest.importorskip("cv2")
    from perception.local_preview import LocalPerceptionServer

    monkeypatch.chdir(tmp_path)
    previous = storage.save(FIRST, sample_count=3) if has_previous else None
    control = EnrollmentControl(Verifier(), storage)
    now = 100.0
    monkeypatch.setattr(enrollment_module, "monotonic", lambda: now)

    def cannot_save(*args, **kwargs):
        raise PermissionError

    if outcome == "save_failed":
        monkeypatch.setattr(storage, "save", cannot_save)
    server = LocalPerceptionServer(0, preview=False, enrollment=control)
    server.start()

    async def run():
        nonlocal now
        settings = ServiceSettings(
            perception_managed=True, perception_port=server.server_port,
            main_url=None, camera_url=None, environment_source="http",
        )
        app = create_app(":memory:", settings=settings, defer_perception_start=True, force_fake=True)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            service = app.state.service
            perception = service.perception
            perception.process = SimpleNamespace(returncode=None)
            perception.update("starting", started_ms=service.store.clock())
            endpoint = "/dashboard/perception/enroll"
            accepted = (await client.post(endpoint)).json()
            busy = (await client.post(endpoint)).json()
            assert accepted["ok"] and accepted["enrollment_id"] == busy["enrollment_id"]
            assert not busy["ok"] and busy["error"] == "source_busy"
            pending = (await client.get("/dashboard/perception-status")).json()["pending_enrollment"]
            assert pending == {"enrollment_id": accepted["enrollment_id"], "started_ms": pending["started_ms"]}
            assert type(pending["started_ms"]) is int
            if outcome == "cancelled":
                assert (await client.delete(endpoint)).json()["ok"]
            elif outcome == "no_qualified_frames":
                now += 10
            else:
                assert control.process(None, [SECOND]) == (outcome == "saved")

            async with asyncio.timeout(3):
                async for chunk in subscribe(service, 0):
                    if "event: enrollment_result\n" in chunk:
                        event = json.loads(chunk.split("data: ", 1)[1])["data"]
                        break
            summary = {"enrollment_id": accepted["enrollment_id"], "outcome": outcome, "at_ms": event["at_ms"]}
            expected_metadata = None
            if outcome == "saved":
                saved = storage.load()[0]
                expected_metadata = {"enrolled_ms": saved["enrolled_ms"], "sample_count": 1}
                assert event == {**summary, **expected_metadata}
            else:
                assert event == summary
                if previous is not None:
                    expected_metadata = {"enrolled_ms": previous["enrolled_ms"], "sample_count": 3}
            status = (await client.get("/dashboard/perception-status")).json()
            assert status["last_enrollment"] == summary
            assert status["pending_enrollment"] is None
            assert status["enrolled"] is (expected_metadata is not None)
            assert status["enrollment"] == expected_metadata
            assert status["status"] == ("running" if expected_metadata is not None else "needs_enrollment")
            if outcome == "save_failed":
                assert status["reason"] == "enrollment_save_failed"
            await asyncio.sleep(0.15)
            events = service.store.events_after(0)
            assert [item.data for item in events if item.kind == "enrollment_result"] == [event]
            assert any(item.kind == "perception_status" and item.data["pending_enrollment"] == pending for item in events)
            latest = [item for item in events if item.kind == "perception_status"][-1]
            assert latest.epoch == status.pop("epoch")
            assert type(status.pop("server_now_ms")) is int
            assert latest.data == status

    try:
        asyncio.run(run())
    finally:
        server.close()


def test_enrollment_admission_and_full_service_restart(tmp_path, monkeypatch):
    db = tmp_path / "enrollment.sqlite3"
    settings = ServiceSettings(main_url=None, camera_url=None, environment_source="http")
    now = 1796163707507
    endpoint = "/dashboard/perception/enroll"
    status_endpoint = "/dashboard/perception-status"

    async def run():
        forwarding = asyncio.Event()
        accept = asyncio.Event()
        cancelled = []

        async def enroll(enrollment_id):
            forwarding.set()
            await accept.wait()
            return EnrollmentRequest(reachable=True, ok=True, enrollment_id=enrollment_id)

        async def result(enrollment_id, *, cancel=False):
            if cancel:
                cancelled.append(enrollment_id)
                return EnrollmentObservation.model_validate({
                    "attempt": {"enrollment_id": enrollment_id, "outcome": "cancelled", "at_ms": now},
                    "observed_ms": now, "enrolled": False, "enrollment": None, "enrollment_reason": "not_enrolled",
                })
            return None

        app = create_app(db, settings=settings, clock=lambda: now, force_fake=True)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            video = app.state.service.perception.video
            monkeypatch.setattr(video, "enroll", enroll)
            monkeypatch.setattr(video, "enrollment_result", result)
            async with asyncio.TaskGroup() as tasks:
                request = tasks.create_task(client.post(endpoint))
                await asyncio.wait_for(forwarding.wait(), timeout=1)
                busy = (await client.post(endpoint)).json()
                assert not busy["ok"] and busy["error"] == "source_busy"
                state = (await client.get(status_endpoint)).json()
                assert state["pending_enrollment"] == {"enrollment_id": busy["enrollment_id"], "started_ms": now}
                accept.set()
            started = request.result().json()
            assert started["ok"] and started["enrollment_id"] == busy["enrollment_id"]

        restarted = create_app(db, settings=settings, clock=lambda: now, force_fake=True)
        async with restarted.router.lifespan_context(restarted), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=restarted), base_url="http://test",
        ) as client:
            status = (await client.get(status_endpoint)).json()
            assert status["last_enrollment"] is None and status["pending_enrollment"] is None
            assert status["epoch"] != state["epoch"]
            assert all(event.kind != "enrollment_result" for event in restarted.state.service.store.events_after(0))
        assert cancelled == [started["enrollment_id"]]

    asyncio.run(run())


def test_perception_status_reads_current_clock_and_database_epoch(tmp_path):
    now = 1796163708900
    settings = ServiceSettings(main_url=None, camera_url=None, environment_source="http")

    async def snapshot(path):
        nonlocal now
        app = create_app(path, settings=settings, clock=lambda: now, force_fake=True)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            response = (await client.get("/dashboard/perception-status")).raise_for_status()
            original = response.json()
            assert response.headers["Cache-Control"] == "no-store"
            assert original["server_now_ms"] == now
            assert original["epoch"] == (await client.get("/health")).json()["epoch"]
            now += 500
            refreshed = (await client.get("/dashboard/perception-status")).raise_for_status().json()
            assert refreshed["server_now_ms"] == now
            assert refreshed["epoch"] == original["epoch"]
            return refreshed["epoch"]

    async def run():
        first = await snapshot(tmp_path / "first.sqlite3")
        replacement = await snapshot(tmp_path / "replacement.sqlite3")
        assert replacement != first

    asyncio.run(run())
