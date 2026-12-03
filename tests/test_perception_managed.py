import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
from types import SimpleNamespace

import httpx
import pytest

from studymate.agent.http_service import create_app, subscribe
from studymate.agent import perception_process
from studymate.agent.perception_process import ChildLog, LOG_BYTES
from studymate.agent.service import load_service_settings
from studymate.agent.service_types import MANAGED_SNAPSHOT, ServiceSettings

REPO = Path(__file__).resolve().parents[1]
FAKE = REPO / "tests" / "fixtures" / "fake_perception.py"
STATUS = "/dashboard/perception-status"


def bind_local_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    return sock


@pytest.fixture
def managed_workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, (str(REPO), os.environ.get("PYTHONPATH")))))
    return tmp_path


@pytest.mark.parametrize("field, value", [
    ("personal_source", '"simulated"'),
    ("perception_file", '"old.json"'),
    ("video_preview_url", '"http://127.0.0.1:8766/preview.mjpg"'),
    ("perception_control_port", "8766"),
])
def test_managed_settings_conflicts(tmp_path, field, value):
    config = tmp_path / "service.toml"
    config.write_text(f"perception_managed = true\n{field} = {value}\n")
    with pytest.raises(ValueError, match=f"{field} conflicts with perception_managed=true"):
        load_service_settings(config)


def test_managed_settings_defaults_and_manual_inputs():
    default = ServiceSettings()
    assert not default.perception_managed
    assert (default.personal_source, default.environment_source) == ("simulated", "simulated")
    managed = ServiceSettings(perception_managed=True)
    assert (
        managed.personal_source, managed.perception_source, managed.perception_file,
        managed.perception_control_port, managed.video_preview_url,
    ) == ("file", "camera:0", MANAGED_SNAPSHOT, 8765, "http://127.0.0.1:8765/preview.mjpg")
    same = ServiceSettings(
        perception_managed=True, perception_port=9876, personal_source="file",
        perception_file=MANAGED_SNAPSHOT, perception_control_port=9876,
        video_preview_url="http://127.0.0.1:9876/preview.mjpg",
    )
    assert same.without_perception().personal_source == "disabled"
    assert same.without_perception().perception_control_port is None
    assert ServiceSettings(personal_source="file", perception_file="external.json").perception_file == "external.json"


@asynccontextmanager
async def managed_api(case, port=None, *, disabled=False, db=":memory:", **settings_options):
    if port is None:
        with bind_local_port() as sock:
            port = sock.getsockname()[1]
    settings = ServiceSettings(
        perception_managed=True, perception_port=port, environment_source="http", **settings_options,
    )
    if disabled:
        settings = settings.without_perception()
    app = create_app(
        db, settings=settings, force_fake=True, perception_command=(sys.executable, str(FAKE), "--behavior", case),
    )
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        yield client, app.state.service


async def until(predicate, *, limit=5):
    async with asyncio.timeout(limit):
        while not (result := await predicate()):
            await asyncio.sleep(0.02)
        return result


async def wait_for_status(client, status, reason=None, *, limit=5):
    async def check():
        body = (await client.get(STATUS)).json()
        if body["status"] == status and (reason is None or body["reason"] == reason):
            return body

    return await until(check, limit=limit)


def attempts(path):
    return [json.loads(line) for line in (path / "observations.jsonl").read_text().splitlines()]


def test_start_status_sse_manual_enrollment_and_graceful_stop(managed_workspace):
    async def run():
        async with managed_api("not_enrolled", db="enrollment.sqlite3") as (client, service):
            awaiting = await wait_for_status(client, "needs_enrollment", "not_enrolled")
            assert awaiting["managed"] and awaiting["source_id"] == "camera:0" and awaiting["started_ms"] > 0
            assert "pid" not in awaiting and "面板登记本人" in awaiting["hint"]
            health = (await client.get("/health")).json()
            assert (health["perception_status"], health["perception_reason"]) == ("needs_enrollment", "not_enrolled")
            await client.post("/sessions/start", json={"goal_minutes": 0.01})

            async def get_decision():
                decisions = (await client.get("/decisions")).json()
                return decisions[0] if decisions else None

            blocked = await until(get_decision)
            assert blocked["snapshot"]["state"] == "unknown"
            assert blocked["hard_rule"] == "person_stale"
            assert (await client.get("/state")).json()["state"]["perception"] is None
            accepted = (await client.post("/dashboard/perception/enroll")).json()
            assert accepted == {"reachable": True, "ok": True, "error": None, "enrollment_id": accepted["enrollment_id"]}
            running = await wait_for_status(client, "running")
            assert running["reason"] is None and running["restarts"] == 0
            assert running["calibration"] == "ready"
            async with asyncio.timeout(3):
                async for event in subscribe(service, 0):
                    if "event: enrollment_result\n" in event:
                        terminal = json.loads(event.split("data: ", 1)[1])["data"]
                        assert terminal["enrollment_id"] == accepted["enrollment_id"] and terminal["outcome"] == "saved"
                        break
            status = (await client.get(STATUS)).json()
            assert status["enrolled"] is True and status["enrollment"]["sample_count"] == 1
            assert status["last_enrollment"]["enrollment_id"] == accepted["enrollment_id"]

            async def get_pause():
                state = (await client.get("/state")).json()["state"]
                return state["state"] == "pause" and state["perception"]["enrolled"]

            await until(get_pause)
            first_process = service.perception.process
            await client.post("/dashboard/perception/restart")
            restarted = await wait_for_status(client, "needs_enrollment")
            assert restarted["last_enrollment"] == status["last_enrollment"]
            process = service.perception.process
            assert first_process.returncode == 0 and process is not first_process
        assert process.returncode == 0
        assert service.perception.status.status == "stopped"
        assert len(attempts(managed_workspace)) == 2
        async with managed_api("not_enrolled", db="enrollment.sqlite3") as (client, _):
            restarted = await wait_for_status(client, "needs_enrollment")
            assert not restarted["enrolled"] and restarted["last_enrollment"] is None
        log = (managed_workspace / "data/local/perception.log").read_text()
        assert "fake perception stdout" in log and "fake perception stderr" in log
        assert len(attempts(managed_workspace)) == 3

    asyncio.run(run())


def test_shutdown_kills_child_that_ignores_sigterm(managed_workspace):
    async def run():
        async with managed_api("ignore_term") as (client, service):
            await wait_for_status(client, "running")
            proc = service.perception.process
            begin = time.monotonic()
            request = asyncio.create_task(client.post("/dashboard/perception/restart"))
            await service.perception.stop_requested.wait()
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
        assert proc.returncode == -signal.SIGKILL
        assert time.monotonic() - begin >= 5

    asyncio.run(run())


@pytest.mark.parametrize("behavior,status,code", [
    ("missing_enrollment", "needs_enrollment", 40),
    ("camera_denied", "camera_denied", 42),
])
def test_human_exit_stops_restarts(managed_workspace, behavior, status, code):
    async def run():
        async with managed_api(behavior) as (client, service):
            result = await wait_for_status(client, status)
            await service.perception.task
            assert result["last_exit_code"] == code and result["restarts"] == 0
            assert len(attempts(managed_workspace)) == 1
            first = (await client.post("/dashboard/perception/enroll")).json()
            second = (await client.post("/dashboard/perception/enroll")).json()
            assert first["error"] == second["error"] == "perception_unavailable"
            assert not first["ok"] and not second["ok"] and first["enrollment_id"] != second["enrollment_id"]
            assert all(event.kind != "enrollment_result" for event in service.store.events_after(0))

    asyncio.run(run())


def test_child_crash_delays_limit_and_manual_restart(managed_workspace):
    async def run():
        async with managed_api("crash") as (client, service):
            stopped = await wait_for_status(client, "failed", "restart_limit", limit=20)
            assert stopped["restarts"] == 4 and stopped["last_exit_code"] == 7
            launches = attempts(managed_workspace)
            assert len(launches) == 5
            assert [second["time"] - first["time"] for first, second in zip(launches, launches[1:])] == pytest.approx(
                [1, 2, 5, 5], abs=0.5,
            )
            restarted = (await client.post("/dashboard/perception/restart")).json()
            assert restarted["status"] == "starting" and restarted["restarts"] == 0
            assert restarted["last_exit_code"] is None and restarted["started_ms"] is None
            await wait_for_status(client, "starting", "restarting")
            assert len(attempts(managed_workspace)) == 6

    asyncio.run(run())


def test_occupied_port_and_disabled_flag_do_not_start_child(managed_workspace, monkeypatch):
    monkeypatch.setattr(perception_process, "RETRY_SECONDS", (.025, .05, .075))

    async def run(port):
        async with managed_api("normal", port) as (client, _):
            failed = await wait_for_status(client, "failed", "port_in_use")
            assert failed["started_ms"] is None and failed["restarts"] == 4
        async with managed_api("normal", port, disabled=True) as (client, _):
            disabled = await wait_for_status(client, "disabled", "disabled_by_flag")
            health = (await client.get("/health")).json()
            assert not disabled["managed"] and health["slots"]["personal"]["source"] == "disabled"
            assert health["perception_status"] == "disabled"
            assert (await client.post("/dashboard/perception/restart")).json() == {
                key: value for key, value in disabled.items() if key not in ("epoch", "server_now_ms")
            }
            assert (await client.get("/state")).json()["state"]["state"] == "unknown"

    with bind_local_port() as sock:
        sock.listen()
        asyncio.run(run(sock.getsockname()[1]))
    assert not (managed_workspace / "observations.jsonl").exists()


def test_occupied_port_recovers_and_shutdown_releases_child(managed_workspace, monkeypatch):
    monkeypatch.setattr(perception_process, "RETRY_SECONDS", (.15, .25, .35))

    async def run():
        socket_holder = bind_local_port()
        socket_holder.listen()
        port = socket_holder.getsockname()[1]
        try:
            async with managed_api("normal", port) as (client, service):
                await wait_for_status(client, "starting", "port_in_use")
                assert service.perception.process is None
                socket_holder.close()
                recovered = await wait_for_status(client, "running")
                assert recovered["restarts"] == 1
                child = service.perception.process
            assert child.returncode == 0 and perception_process.port_available(port)
            async with managed_api("normal", port) as (client, _):
                await wait_for_status(client, "running")
        finally:
            socket_holder.close()
    asyncio.run(run())


def test_missing_calibration_keeps_tracker_running_and_accepts_enrollment(managed_workspace):
    async def run():
        async with managed_api("missing_calibration") as (client, service):
            result = await wait_for_status(client, "running", "needs_calibration")
            assert result["calibration"] == "missing" and "perception.target_calibration --camera 0" in result["hint"]
            assert (await client.post("/dashboard/perception/enroll")).json()["ok"]

            async def enrolled_snapshot():
                state = (await client.get("/state")).json()["state"]
                snapshot = state["perception"]
                if snapshot and snapshot["enrolled"]:
                    return state

            state = await until(enrolled_snapshot)
            assert state["state"] == "unknown" and state["perception"]["reason"] == "needs_calibration"
            assert any(event.kind == "perception_status" and event.data["calibration"] == "missing"
                       for event in service.store.events_after(0))
        async with managed_api("source_mismatch") as (client, _):
            result = await wait_for_status(client, "running")
            assert result["calibration"] == "source_mismatch" and "视频源" in result["hint"]
    asyncio.run(run())


def test_managed_fallback_reports_status_after_enrollment_and_forwards_settings(managed_workspace):
    async def run():
        async with managed_api("uncalibrated") as (client, service):
            awaiting = await wait_for_status(client, "needs_enrollment", "not_enrolled")
            assert awaiting["calibration"] == "fallback"
            assert (await client.post("/dashboard/perception/enroll")).json()["ok"]
            running = await wait_for_status(client, "running")
            assert running["calibration"] == "fallback"
            assert running["hint"] == "未做个人校准，当前只按是否在座和键鼠活动判断，分不出看纸和暂停。"
            assert any(event.kind == "perception_status" and event.data["calibration"] == "fallback"
                       for event in service.store.events_after(0))

        async with managed_api(
            "uncalibrated", perception_uncalibrated_fallback=False, perception_uncalibrated_idle_seconds=8.5,
        ) as (client, _):
            disabled = await wait_for_status(client, "running", "needs_calibration")
            assert disabled["calibration"] == "missing"
        first, second = attempts(managed_workspace)
        assert first["uncalibrated_fallback"] is True and first["uncalibrated_idle_seconds"] == 20
        assert second["uncalibrated_fallback"] is False and second["uncalibrated_idle_seconds"] == 8.5

    asyncio.run(run())


def test_previous_file_and_in_process_stale_timestamp_are_ignored(managed_workspace):
    from studymate.agent.service_store import ServiceStore

    previous = managed_workspace / MANAGED_SNAPSHOT
    previous.parent.mkdir(parents=True)
    old = {
        "source": "studymate_perception", "timestamp": datetime.now(timezone.utc).isoformat(),
        "schema_version": 1, "activity": "pause", "online": True, "decision_ready": True, "enrolled": True,
    }
    previous.write_text(json.dumps(old))
    # Even a recent snapshot retained in SQLite must be ignored in the new child generation.
    with ServiceStore("existing.sqlite3") as store:
        store.ingest(old)

    async def run():
        async with managed_api("old_timestamp", db="existing.sqlite3") as (client, _):
            await client.post("/sessions/start", json={"goal_minutes": 0.01})
            await asyncio.sleep(1.1)
            assert (await client.get(STATUS)).json()["status"] == "starting"
            state = (await client.get("/state")).json()["state"]
            assert state["state"] == "unknown" and state["person_event_id"] is None
            decisions = (await client.get("/decisions")).json()
            assert decisions and all(item["snapshot"]["state"] == "unknown" for item in decisions)
            assert (await client.get("/events?type=PerceptionSnapshot")).json()["events"][0]["payload"]["snapshot"] == old

    asyncio.run(run())


def test_running_expires_after_three_seconds_without_a_new_snapshot(managed_workspace):
    async def run():
        async with managed_api("stale") as (client, service):
            await wait_for_status(client, "running")
            await wait_for_status(client, "starting", "snapshot_stale")
            assert service.perception.process.returncode is None
            assert (await client.get("/state")).json()["state"]["person_event_id"] is None

    asyncio.run(run())


@pytest.mark.skipif(os.name != "posix", reason="requires SIGKILL")
def test_fake_child_exits_when_service_parent_is_killed(managed_workspace):
    with bind_local_port() as sock, bind_local_port() as http_sock:
        port = sock.getsockname()[1]
        http_port = http_sock.getsockname()[1]
    config = managed_workspace / "service.toml"
    config.write_text(f"perception_managed = true\nperception_port = {port}\nport = {http_port}\n")
    # Shadow only the default CLI child entry point. The fake uses the actual parent watchdog.
    package = managed_workspace / "perception"
    package.mkdir()
    (package / "__init__.py").write_text("from pkgutil import extend_path\n__path__ = extend_path(__path__, __name__)\n")
    (package / "main.py").write_text(FAKE.read_text())
    child_pid = None
    with (managed_workspace / "agent.log").open("w") as log:
        parent = subprocess.Popen([
            sys.executable, "-c", "from studymate.agent.cli import main; raise SystemExit(main())",
            "--db", "test.sqlite3", "serve", "--fake", "--service-config", str(config),
        ], stdout=log, stderr=log, env=os.environ | {
            "STUDYMATE_FAKE_PERCEPTION": "block_native" if sys.platform == "darwin" else "normal",
            "STUDYMATE_FAKE_AGENT_PORT": str(http_port),
        })
        try:
            deadline = time.monotonic() + 10
            with httpx.Client(base_url=f"http://127.0.0.1:{http_port}", timeout=1, trust_env=False) as client:
                while time.monotonic() < deadline:
                    try:
                        if client.get(STATUS).json()["status"] == "running":
                            break
                    except httpx.ConnectError:
                        pass
                    time.sleep(0.03)
                else:
                    pytest.fail("Agent did not start: " + (managed_workspace / "agent.log").read_text())
            child_pid = attempts(managed_workspace)[0]["pid"]
            os.kill(child_pid, 0)
            parent.kill()
            parent.wait(timeout=5)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                state = subprocess.run(["ps", "-p", str(child_pid), "-o", "stat="], capture_output=True, text=True)
                if not state.stdout.strip() or state.stdout.strip().startswith("Z"):
                    break
                time.sleep(0.03)
            else:
                pytest.fail("The fake perception child outlived its Agent parent")
        finally:
            if parent.poll() is None:
                parent.kill()
                parent.wait(timeout=5)
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def test_perception_log_rotates_at_one_mebibyte(managed_workspace):
    path = managed_workspace / "perception.log"
    ChildLog(path).write(b"A" * LOG_BYTES + b"B" * LOG_BYTES + b"C" * LOG_BYTES + b"D")
    assert sorted(item.stat().st_size for item in managed_workspace.glob("perception.log*")) == [1, LOG_BYTES, LOG_BYTES]
    assert path.read_bytes() == b"D"
    assert (managed_workspace / "perception.log.1").read_bytes() == b"C" * LOG_BYTES
    assert (managed_workspace / "perception.log.2").read_bytes() == b"B" * LOG_BYTES


@pytest.mark.parametrize("authorization", [0, 1, 2, 3])
def test_managed_mac_permission_detection_never_opens_camera(monkeypatch, authorization):
    from perception import managed

    monkeypatch.setenv(managed.PARENT_ENV, "1")
    monkeypatch.setattr(managed, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(managed, "_camera_authorization", lambda: lambda: authorization)
    if authorization in (1, 2):
        with pytest.raises(SystemExit) as error:
            managed.check_camera_permission()
        assert error.value.code == managed.CAMERA_DENIED
    else:
        managed.check_camera_permission()
    monkeypatch.setattr(managed, "sys", SimpleNamespace(platform="linux"))
    managed.check_camera_permission()
