import asyncio
from contextlib import asynccontextmanager
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import socket
import sys
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from types import SimpleNamespace

import httpx
import pytest

from studymate.agent import device_find, devices
from studymate.agent.http_service import create_app
from studymate.agent.policy import Decision
from studymate.agent.perception_process import PerceptionSupervisor
from studymate.agent.service import load_service_settings
from studymate.agent.service_types import ServiceSettings


@pytest.fixture
def board_http():
    entered, release = Event(), Event()
    reading = {
        "boot_id": "boot-a", "seq": 11, "age_ms": 120, "status": "valid",
        "co2_ppm": 1750, "temperature_c": 24.2, "humidity_pct": 36.5,
    }
    status = {
        "device": "main", "fw_version": "1.0.0", "boot_id": "boot-a", "uptime_s": 80,
        "rssi_dbm": -48, "free_mem": 120000, "wifi_reconnects": 0, "last_error": None,
    }
    camera = {
        **status, "device": "camera", "boot_id": "cam-a", "camera_ok": True,
        "frames_sent": 3, "last_frame_age_ms": 250, "width": 160, "height": 120, "fps": 4.1,
    }
    statuses = {"/main/status": status, "/main/reading": reading, "/camera/status": camera}
    override = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            if self.path not in statuses:
                self.send_error(404)
                return
            if override.get(self.path) == "timeout":
                entered.set()
                release.wait(3)
                return
            if override.get(self.path) == "disconnect":
                return
            body = json.dumps(statuses[self.path]).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("localhost", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield SimpleNamespace(
                url=f"http://localhost:{server.server_port}", reading=reading, status=status, camera=camera,
                override=override, entered=entered, release=release,
            )
        finally:
            release.set()
            server.shutdown()
            thread.join(timeout=4)


@asynccontextmanager
async def api(board_http, *, settings=None, db=":memory:", clock=None):
    clock = clock if clock is not None else [1_800_000_000_000]
    settings = settings or ServiceSettings(
        personal_source="disabled", environment_source="device",
        main_url=board_http.url + "/main", camera_url=board_http.url + "/camera",
        decision_model_dir="missing",
    )
    app = create_app(db, settings=settings, force_fake=True, clock=lambda: clock[0])
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client, httpx.AsyncClient(trust_env=False) as hardware:
        yield client, app.state.service, hardware, clock


def view_rows(view, group):
    key = "device_id" if group == "devices" else "signal_id"
    return {item[key]: item for item in view[group]}


def test_device_config_locally_discovered_urls_and_simulator_defaults(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    local = tmp_path / device_find.LOCAL_DEVICES
    local.parent.mkdir(parents=True)
    local.write_text('main_url = "http://main.local"\ncamera_url = "http://camera.local:8080"\nmain_action_token = "fixture-secret"\n')
    conf = tmp_path / "service.toml"
    conf.write_text('environment_source = "device"\nmain_url = "https://explicit.local/main"\n')
    setting = load_service_settings(conf)
    assert setting.main_url == "https://explicit.local/main" and setting.camera_url == "http://camera.local:8080"
    assert setting.main_action_token.get_secret_value() == "fixture-secret"
    assert "fixture-secret" not in repr(setting) + setting.model_dump_json()
    conf.write_text('environment_source = "device"\nperception_managed = true\npersonal_source = "http"\n')
    with pytest.raises(ValueError) as invalid:
        load_service_settings(conf)
    assert "fixture-secret" not in str(invalid.value)
    blank = load_service_settings()
    assert blank.environment_source == blank.personal_source == "simulated"
    assert blank.main_url == "http://studymate-feather.local"
    assert blank.camera_url == "http://studymate-xiao.local:8080"
    assert devices.configured_camera_url(blank) is None


def test_device_finder_persists_usb_result_without_guessing_network(tmp_path, monkeypatch, capsys):
    address = socket.inet_ntoa(bytes((127, 0, 0, 1)))
    port = "/dev/cu.usbserial-test"
    local = tmp_path / device_find.LOCAL_DEVICES
    calls = []
    tokens = []

    def mpremote(*args):
        calls.append(args)
        if args == ("connect", "list"):
            return SimpleNamespace(returncode=0, stdout=f"{port} serial 1a86:55d4 usb\n")
        if args[:4] == ("connect", port, "resume", "exec"):
            return SimpleNamespace(returncode=0, stdout=f"STUDYMATE_USB main 80 {address}\n")
        if args[:5] == ("connect", port, "resume", "fs", "cp"):
            assert args[-1] == ":/action_config.py"
            source = Path(args[-2])
            assert source.stat().st_mode & 0o777 == 0o600
            tokens.append(source.read_text().split("'")[1])
            return SimpleNamespace(returncode=0, stdout="")
        assert args == ("connect", port, "resume", "reset")
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(device_find, "mpremote", mpremote)
    from studymate.agent.cli import main

    assert main(["devices", "find"]) == 0
    printed = capsys.readouterr()
    assert "主板地址已保存" in printed.out and "无法从 USB 读取摄像头板" in printed.err
    assert address not in (printed.out + printed.err)
    assert device_find.local_urls(local) == {"main_url": "http://" + address}
    assert len(calls) == 4
    assert device_find.local_config(local)["main_action_token"] == tokens[0]
    assert tokens[0] not in printed.out + printed.err
    assert local.stat().st_mode & 0o777 == 0o600
    assert main(["devices", "find"]) == 0 and tokens[0] == tokens[1]
    monkeypatch.setattr(device_find, "mpremote", lambda *_: SimpleNamespace(returncode=0, stdout=""))
    assert main(["devices", "find"]) == 1
    assert "未发现 USB 串口" in capsys.readouterr().err
    assert local.is_file()


def test_device_finder_provisions_arduino_over_cdc_without_reset(tmp_path, monkeypatch):
    import os
    import select

    pty = pytest.importorskip("pty")
    token = "fixture-token"
    local = tmp_path / "devices.toml"
    local.write_text(f'main_action_token = "{token}"\n')
    host, board = pty.openpty()
    port = os.ttyname(board)
    requests = []

    def list_ports(*args):
        assert args == ("connect", "list")
        return SimpleNamespace(returncode=0, stdout=f"{port} serial 303a:1001 usb\n")

    def console():
        pending = b""
        while select.select([host], [], [], 2)[0]:
            pending += os.read(host, 512)
            while b"\n" in pending:
                line, _, pending = pending.partition(b"\n")
                if line == b"STUDYMATE_INFO":
                    requests.append(line)
                    os.write(host, b"STUDYMATE_USB camera 8080 127.0.0.1 8081\r\n")
                elif line.startswith(b"STUDYMATE_TOKEN "):
                    requests.append(line)
                    os.write(host, b"STUDYMATE_TOKEN_OK\r\n")
                    return

    monkeypatch.setattr(device_find, "mpremote", list_ports)
    serial_thread = Thread(target=console, daemon=True)
    serial_thread.start()
    try:
        assert device_find.find_devices(local) == ({"camera_url"}, set())
    finally:
        serial_thread.join(3)
        os.close(host)
        os.close(board)
    assert requests == [b"STUDYMATE_INFO", b"STUDYMATE_TOKEN " + token.encode().hex().encode()]
    assert device_find.local_config(local) == {"main_action_token": token, "camera_url": "http://127.0.0.1:8080"}


def test_devices_normal_warming_crc_duplicates_boot_and_dashboard_contract(board_http, monkeypatch):
    monkeypatch.setattr(devices.Devices, "begin", lambda self: None)

    async def run():
        async with api(board_http) as (client, service, wire, clock):
            board_list = view_rows((await client.get("/dashboard/devices")).json(), "devices")
            assert board_list["main"]["status"] == "never_seen" and board_list["main"]["attempts"] == 0
            hardware = service.devices
            board_http.reading.update(status="warming_up", co2_ppm=None, temperature_c=None, humidity_pct=None)
            await hardware.read(wire, hardware.main, "reading")
            clock[0] += 5000
            board_http.reading.update(seq=12, status="crc_error")
            await hardware.read(wire, hardware.main, "reading")
            clock[0] += 5000
            board_http.reading.update(seq=13, status="valid", co2_ppm=1700, temperature_c=24.7, humidity_pct=35.0)
            await hardware.read(wire, hardware.main, "reading")
            sampled = clock[0] - board_http.reading["age_ms"]
            clock[0] += 1000
            await hardware.read(wire, hardware.main, "reading")
            await hardware.read(wire, hardware.main, "status")
            await hardware.read(wire, hardware.camera, "status")
            service.step(clock[0], poll_sources=False)
            events = (await client.get("/events/environment")).json()["events"]
            assert {row["payload"]["status"] for row in events} == {"warming_up", "crc_error", "valid"}
            assert len(events) == 3 and events[0]["event_id"] == "main:boot-a:13"
            assert events[0]["ts_ms"] == sampled and events[0]["data_origin"] == "real"
            view = (await client.get("/dashboard/devices")).json()
            rows, signals = view_rows(view, "devices"), view_rows(view, "signals")
            assert rows["main"]["status"] == rows["camera"]["status"] == "online"
            assert rows["main"]["attempts"] == 5
            assert rows["main"]["model"] == "Adafruit Feather ESP32 V2"
            assert rows["main"]["host"] == "localhost"
            assert rows["main"]["port"] == int(board_http.url.rsplit(":", 1)[1])
            assert rows["local"]["free_heap_bytes"] is None
            assert rows["local"]["model"] == "Mac（本机）"
            assert signals["co2_ppm"]["ts_ms"] == sampled and signals["co2_ppm"]["value"] == 1700
            assert signals["camera_frame"]["summary"] == {"width": 160, "height": 120, "fps": 4.1}
            assert signals["camera_frame"]["source"] is None
            assert signals["co2_ppm"]["source"] == "main"
            assert not signals["oled"]["placeholder"] and signals["oled"]["status"] == "not_initialized"
            assert signals["button"]["placeholder"] and signals["button"]["status"] == "not_connected"
            assert view["as_of_seq"] >= service.store.events_after(0)[-1].seq
            states = [row for row in service.store.events_after(0) if row.kind == "device_status"]
            assert [
                (row.data["device"]["device_id"], row.data["device"]["status"], row.data["signals"][0]["status"])
                for row in states
            ] == [
                ("main", "online", "warming_up"), ("main", "online", "crc_error"),
                ("main", "online", "valid"), ("camera", "online", "idle"),
            ]
            assert set(view) == {"as_of_seq", "devices", "signals"}
            assert set(rows["main"]) == {
                "device_id", "name", "model", "kind", "status", "host", "port", "last_seen_ms",
                "offline_since_ms", "consecutive_failures", "attempts", "last_error", "last_error_ms",
                "hint", "firmware_version", "uptime_s", "rssi_dbm", "free_heap_bytes",
                "wifi_reconnects", "offline_intervals", "camera",
            }
            assert rows["main"]["camera"] is None
            assert set(signals["co2_ppm"]) == {
                "signal_id", "device_id", "name", "unit", "value", "summary", "ts_ms", "status",
                "data_origin", "stale_after_s", "placeholder", "last_value", "last_ts_ms", "source",
            }
            for row in states:
                device_id = row.data["device"]["device_id"]
                assert set(row.data) == {"device", "signals"}
                assert {item["signal_id"] for item in row.data["signals"]} == {
                    item["signal_id"] for item in view["signals"] if item["device_id"] == device_id
                }
            assert (await client.get("/health")).json()["devices"]["camera"] == "online"
            assert (await client.get("/dashboard/video-sources")).json()["sources"][0]["id"] == "device-camera"
            assert (await client.get("/state")).json()["state"]["co2_ppm"] == 1700

            clock[0] += 5000
            board_http.reading.update(boot_id="boot-b", seq=0, age_ms=0)
            await hardware.read(wire, hardware.main, "reading")
            rows = view_rows((await client.get("/dashboard/devices")).json(), "devices")
            assert service.devices.main.last_restart_ms == clock[0]
            assert len((await client.get("/events/environment")).json()["events"]) == 4

    asyncio.run(run())


def test_real_device_polling_task_lifespan(board_http):
    async def run():
        async with api(board_http) as (client, _, _wire, _clock):
            async with asyncio.timeout(3):
                while (await client.get("/health")).json()["devices"]["camera"] != "online":
                    await asyncio.sleep(.03)
            assert (await client.get("/health")).json()["devices"]["main"] == "online"

    asyncio.run(run())


def test_board_payloads_ignore_new_firmware_fields(board_http, monkeypatch):
    monkeypatch.setattr(devices.Devices, "begin", lambda self: None)
    board_http.status["new_status"] = {"revision": 5}
    board_http.status["actuators"] = {"oled": {"initialized": True, "busy": False, "future_counter": 9}}
    board_http.camera["another_counter"] = 123
    board_http.camera.update(mic_ok=True, mic_has_listener=False, mic_sample_rate=16000, audio_port=8081,
                             audio_bytes_sent=1280, chip_temp_c=43.5, stream_seconds=0,
                             last_stream_end="client_closed", reset_reason="power_on")
    board_http.reading["sensor_info"] = ["fixture"]

    async def run():
        async with api(board_http) as (client, service, wire, clock):
            hardware = service.devices
            await hardware.read(wire, hardware.main, "status")
            await hardware.read(wire, hardware.camera, "status")
            await hardware.read(wire, hardware.main, "reading")
            clock[0] += 1
            service.step(clock[0], poll_sources=False)
            assert hardware.camera.state == hardware.main.state == "online"
            assert hardware.camera.failures == hardware.main.failures == 0
            assert (await client.get("/state")).json()["state"]["co2_ppm"] == 1750
            camera = next(row["camera"] for row in (await client.get("/dashboard/devices")).json()["devices"]
                          if row["device_id"] == "camera")
            assert camera == {key: board_http.camera[key] for key in devices.CameraTelemetry.model_fields}
    asyncio.run(run())


def test_device_timeout_disconnect_recovery_and_history_gap(board_http, monkeypatch):
    monkeypatch.setattr(devices.Devices, "begin", lambda self: None)
    monkeypatch.setattr(devices, "TIMEOUT_SECONDS", 0.14)

    async def run():
        async with api(board_http) as (client, service, wire, clock):
            hw = service.devices
            await hw.read(wire, hw.main, "reading")
            clock[0] += 1
            service.step(clock[0], poll_sources=False)
            assert (await client.get("/state")).json()["state"]["environment_available"]
            board_http.override["/main/reading"] = "timeout"
            clock[0] += 5000
            await hw.read(wire, hw.main, "reading")
            assert board_http.entered.is_set()
            assert hw.main.state == "online" and hw.main.last_error == "request_timeout"
            board_http.release.set()
            board_http.override["/main/reading"] = "disconnect"
            for failures in (2, 3):
                clock[0] += 5000
                await hw.read(wire, hw.main, "reading")
                assert hw.main.failures == failures
            offline = clock[0]
            view = (await client.get("/dashboard/devices")).json()
            fields = view_rows(view, "signals")["co2_ppm"]
            assert fields["value"] is None and fields["last_value"] == 1750
            assert fields["status"] == "offline"
            main = view_rows(view, "devices")["main"]
            assert main["offline_since_ms"] == main["last_error_ms"] == offline
            assert main["last_error"] == "connection_failed"

            await client.post("/sessions/start", json={"goal_minutes": 0.01})
            clock[0] += 1000
            service.step(clock[0], poll_sources=False)
            state = (await client.get("/state")).json()["state"]
            assert state["co2_ppm"] is None and not state["co2_high"] and not state["environment_available"]
            decision = (await client.get("/decisions")).json()[-1]
            assert decision["action"] == "deferred" and not decision["snapshot"]["environment_available"]
            original_engine = service.decision_engine
            service.decision_engine = SimpleNamespace(evaluate=lambda *_: (
                Decision("suggest_break", "ventilate", None, "fixture"), {"model_action": "ventilate"},
            ))
            guarded, _ = service.agent.choose_decision(decision["snapshot"], clock[0], "entered_pause")
            service.decision_engine = original_engine
            assert guarded.action == "silent" and guarded.rule == "environment_missing"

            # A sample taken inside the outage is retained as a record but omitted from history.
            board_http.override.pop("/main/reading")
            board_http.reading.update(seq=12, age_ms=500)
            await hw.read(wire, hw.main, "reading")
            assert hw.main.state == "online" and hw.main.offline_since_ms is None
            rows = (await client.get("/events?type=EnvReading")).json()["events"]
            assert len(rows) == 2
            history = (await client.get("/events/environment")).json()["events"]
            assert len(history) == 1 and history[0]["ts_ms"] < offline
            clock[0] = offline + 5000
            service.step(clock[0], poll_sources=False)
            view = (await client.get("/dashboard/devices")).json()
            events = service.store.events_after(0)
            changes = [event for event in events if event.kind == "device_status" and event.data["device"]["device_id"] == "main"]
            assert [evt.data["device"]["status"] for evt in changes] == ["online", "offline", "online"]
            assert changes[-1].seq <= view["as_of_seq"]

    asyncio.run(run())


def test_device_stream_coalesces_readings_and_delivers_latest_without_another_poll(board_http, monkeypatch):
    monkeypatch.setattr(devices.Devices, "begin", lambda self: None)

    async def run():
        async with api(board_http) as (client, service, wire, clock):
            hw = service.devices
            began = clock[0]
            await hw.read(wire, hw.main, "reading")
            for seconds, seq, co2 in ((1, 12, 1800), (2, 13, 1900)):
                clock[0] = began + seconds * 1000
                board_http.reading.update(seq=seq, co2_ppm=co2)
                await hw.read(wire, hw.main, "reading")
            await hw.read(wire, hw.camera, "status")
            clock[0] = began + 4999
            service.step(clock[0], poll_sources=False)
            events = [row for row in service.store.events_after(0) if row.kind == "device_status"]
            assert [(row.data["device"]["device_id"], row.ts_ms - began) for row in events] == [
                ("main", 0), ("camera", 2000),
            ]
            # GET may see new readings while their SSE update is pending.
            view = (await client.get("/dashboard/devices")).json()
            assert view_rows(view, "signals")["co2_ppm"]["value"] == 1900
            clock[0] = began + 5000
            service.step(clock[0], poll_sources=False)
            clock[0] = began + 10_000
            await hw.read(wire, hw.main, "reading")
            updates = [row for row in service.store.events_after(view["as_of_seq"]) if row.kind == "device_status"]
            assert len(updates) == 1 and updates[0].ts_ms == began + 5000
            assert updates[0].data["device"]["status"] == "online"
            signals = view_rows(updates[0].data, "signals")
            assert set(signals) == {"co2_ppm", "temperature_c", "humidity_pct", "oled", "servo", "speaker", "button"}
            assert signals["co2_ppm"]["value"] == 1900

    asyncio.run(run())


def test_unseen_board_keeps_attempts_and_errors_without_offline_history(board_http, monkeypatch):
    monkeypatch.setattr(devices.Devices, "begin", lambda self: None)

    async def run():
        async with api(board_http) as (client, service, wire, clock):
            hw = service.devices
            board_http.override["/camera/status"] = "disconnect"
            for _ in range(6):
                clock[0] += 10_000
                await hw.read(wire, hw.camera, "status")
            view = (await client.get("/dashboard/devices")).json()
            camera = view_rows(view, "devices")["camera"]
            assert camera["status"] == "never_seen"
            assert camera["attempts"] == camera["consecutive_failures"] == 6
            assert camera["last_error"] == "connection_failed" and camera["last_error_ms"] == clock[0]
            assert camera["offline_since_ms"] is None and camera["offline_intervals"] == []
            assert not [row for row in service.store.events_after(0) if row.kind == "device_status"]
            board_http.override.pop("/camera/status")
            await hw.read(wire, hw.camera, "status")
            board_http.override["/camera/status"] = "disconnect"
            for _ in range(3):
                clock[0] += 10_000
                await hw.read(wire, hw.camera, "status")
            camera = view_rows((await client.get("/dashboard/devices")).json(), "devices")["camera"]
            assert camera["status"] == "offline"
            assert camera["offline_intervals"] == [{"from_ms": clock[0], "to_ms": None}]

    asyncio.run(run())


def test_camera_signal_idle_viewer_frame_growth_stale_and_sensor_missing(board_http, monkeypatch):
    monkeypatch.setattr(devices.Devices, "begin", lambda self: None)

    async def run():
        async with api(board_http) as (client, service, wire, clock):
            hw = service.devices

            async def signal():
                return view_rows((await client.get("/dashboard/devices")).json(), "signals")["camera_frame"]

            board_http.camera.update(camera_ok=None, has_viewer=False, frames_sent=0, last_frame_age_ms=None)
            await hw.read(wire, hw.camera, "status")
            assert (await signal())["status"] == "idle" and (await signal())["ts_ms"] is None
            clock[0] += 10_000
            board_http.camera.update(camera_ok=True, has_viewer=True, last_frame_age_ms=24_999)
            await hw.read(wire, hw.camera, "status")
            view = await signal()
            assert view["status"] == "valid" and view["stale_after_s"] == 25
            assert view["ts_ms"] == clock[0] - 24_999
            clock[0] += 1
            assert (await signal())["status"] == "valid"
            clock[0] += 1
            assert (await signal())["status"] == "stale"
            clock[0] += 10_000
            board_http.camera.pop("has_viewer")
            board_http.camera.update(frames_sent=1, last_frame_age_ms=300)
            await hw.read(wire, hw.camera, "status")
            assert (await signal())["status"] == "valid" and (await signal())["ts_ms"] == clock[0] - 300
            clock[0] += 10_000
            board_http.camera["last_frame_age_ms"] = 35_000
            await hw.read(wire, hw.camera, "status")
            view = await signal()
            assert view["status"] == "idle" and view["ts_ms"] == clock[0]
            assert view["last_ts_ms"] == clock[0] - 35_000
            clock[0] += 10_000
            await hw.read(wire, hw.camera, "status")
            events = [row for row in service.store.events_after(0) if row.kind == "device_status"]
            assert events[-1].data["signals"][0]["status"] == "idle"
            assert events[-1].data["signals"][0]["ts_ms"] == clock[0]
            clock[0] += 10_000
            board_http.camera.update(camera_ok=False, has_viewer=True)
            await hw.read(wire, hw.camera, "status")
            assert (await signal())["status"] == "sensor_missing" and (await signal())["ts_ms"] is None

    asyncio.run(run())


def test_camera_firmware_reports_whether_stream_has_a_viewer(monkeypatch):
    monkeypatch.setitem(sys.modules, "device_http", SimpleNamespace(
        Device=None, LOOP_MS=0, reply=None, request_path=None,
    ))
    path = Path(__file__).resolve().parents[1] / "firmware" / "camera" / "legacy-micropython" / "main.py"
    spec = spec_from_file_location("camera_firmware", path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    stream = module.Stream(SimpleNamespace(uptime_ms=100))
    assert stream.status()["has_viewer"] is False
    stream.socket = SimpleNamespace(close=lambda: None)
    assert stream.status()["has_viewer"] is True
    stream.close()
    assert stream.status()["has_viewer"] is False


def test_device_update_interval_and_first_contact_survive_restart(board_http, tmp_path, monkeypatch):
    monkeypatch.setattr(devices.Devices, "begin", lambda self: None)

    async def run():
        db = tmp_path / "device-restart.sqlite3"
        clock = [1_800_000_000_000]
        async with api(board_http, db=db, clock=clock) as (_, service, wire, _):
            await service.devices.read(wire, service.devices.main, "reading")
            seq = service.store.latest_event_seq()
            # Emulate a phantom camera outage recorded by a prior service.
            service.store.record_device_outage("camera", True, clock[0])
        clock[0] += 1000
        async with api(board_http, db=db, clock=clock) as (client, service, wire, _):
            view = view_rows((await client.get("/dashboard/devices")).json(), "devices")
            assert view["main"]["status"] == "online" and view["main"]["last_seen_ms"] == clock[0] - 1000
            assert view["camera"]["status"] == "never_seen" and view["camera"]["offline_intervals"] == []
            prior_reading = service.devices.main.last_valid
            assert prior_reading is not None and not service.devices.environment_available(prior_reading)
            board_http.reading.update(seq=12, co2_ppm=1800)
            await service.devices.read(wire, service.devices.main, "reading")
            assert not [row for row in service.store.events_after(seq) if row.kind == "device_status"]
            clock[0] += 4000
            service.step(clock[0], poll_sources=False)
            updates = [row for row in service.store.events_after(seq) if row.kind == "device_status"]
            assert len(updates) == 1 and updates[0].data["signals"][0]["value"] == 1800

    asyncio.run(run())


def test_dns_errors_stay_distinct_from_tcp_errors():
    error = httpx.ConnectError("private details")
    error.__cause__ = OSError()
    error.__cause__.__cause__ = socket.gaierror()
    assert devices.connection_error(error) == "dns_resolution_failed"
    assert devices.connection_error(httpx.ConnectError("private details")) == "connection_failed"


def test_camera_only_and_simulated_signals(board_http, monkeypatch):
    monkeypatch.setattr(devices.Devices, "begin", lambda self: None)

    async def run():
        settings = ServiceSettings(camera_url=board_http.url + "/camera")
        async with api(board_http, settings=settings) as (client, service, wire, _):
            await service.devices.read(wire, service.devices.camera, "status")
            view = (await client.get("/dashboard/devices")).json()
            rows, signals = view_rows(view, "devices"), view_rows(view, "signals")
            assert rows["main"]["status"] == "unconfigured" and "sm devices find" in rows["main"]["hint"]
            assert rows["camera"]["status"] == "online"
            assert list(rows) == ["main", "camera", "local"]
            assert rows["local"]["kind"] == "host" and rows["local"]["status"] == "online"
            simulate = [signal for signal in view["signals"] if signal["device_id"] == "local"]
            assert {signal["signal_id"] for signal in simulate} == {
                "perception_snapshot", "co2_ppm", "temperature_c", "humidity_pct",
            }
            assert all(signal["data_origin"] == "simulated" for signal in simulate)
            assert signals["co2_ppm"]["source"] in (await client.get("/health")).json()["sources"]

    asyncio.run(run())


@pytest.mark.parametrize("selection, expected", [
    ("camera:0", "camera:0"),
    ("device-camera", "device-camera"),
    ("http://study-camera.invalid:8080/stream", "device-camera"),
    ("http:http://study-camera.invalid:8080/stream?ignored=yes", "device-camera"),
    ("http://another-camera.invalid/live", "http:http://another-camera.invalid/live"),
])
def test_managed_camera_board_uses_local_relay(tmp_path, monkeypatch, selection, expected):
    from studymate.agent import perception_process
    from studymate.agent.camera_relay import local_camera_url

    monkeypatch.chdir(tmp_path)
    upstream = "http://study-camera.invalid:8080/stream"
    settings = ServiceSettings(perception_managed=True, environment_source="http", perception_source=selection)
    stream = local_camera_url(settings.port)
    supervisor = PerceptionSupervisor(settings, lambda: 1000, lambda _: None,
                                      camera_stream=stream, camera_upstream=upstream)

    async def spawn(*args, **_options):
        assert args[args.index("--source") + 1] == expected
        file = args[args.index("--sources-config") + 1]
        with open(file, "rb") as source:
            assert tomllib.load(source)["sources"] == [{
                "id": "device-camera", "kind": "http", "value": stream, "label": "摄像头板",
            }]
        return object()

    monkeypatch.setattr(perception_process.asyncio, "create_subprocess_exec", spawn)
    asyncio.run(supervisor.spawn())


def test_offline_intervals_survive_restart_and_keep_legacy_stream_cursor(board_http, tmp_path, monkeypatch):
    monkeypatch.setattr(devices.Devices, "begin", lambda self: None)

    async def run():
        db = tmp_path / "device-test.sqlite3"
        clock = [1_800_000_000_000]
        async with api(board_http, db=db, clock=clock) as (_, service, wire, _):
            hw = service.devices
            legacy = service.store.add_stream("device_state", {"id": "main", "state": "online"})
            await hw.read(wire, hw.main, "reading")
            clock[0] += 15000
            for _ in range(3):
                hw.failed(hw.main, "connection_failed")
            offline = clock[0]
            last_seq = service.store.latest_event_seq()
        clock[0] += 30000
        async with api(board_http, db=db, clock=clock) as (client, service, wire, _):
            view = (await client.get("/dashboard/devices")).json()
            device = view_rows(view, "devices")["main"]
            co2 = view_rows(view, "signals")["co2_ppm"]
            assert device["status"] == "offline" and device["offline_since_ms"] == offline
            assert device["offline_intervals"] == [{"from_ms": offline, "to_ms": None}]
            assert co2["value"] is None and co2["last_value"] == 1750
            assert co2["last_ts_ms"] == offline - 15000 - 120
            assert legacy not in [event.seq for event in service.store.events_after(0)]
            assert view["as_of_seq"] >= last_seq > legacy
            for _ in range(3):
                service.devices.failed(service.devices.main, "connection_failed")
            assert service.devices.main.offline_since_ms == offline
            board_http.reading.update(seq=12, age_ms=0)
            await service.devices.read(wire, service.devices.main, "reading")
            events = service.store.events_after(last_seq)
            recovered = next(event for event in events if event.kind == "device_status")
            assert recovered.data["device"]["offline_intervals"] == [{"from_ms": offline, "to_ms": clock[0]}]
            assert recovered.data["device"]["status"] == "online"

    asyncio.run(run())


def test_offline_interval_window_and_cap(board_http, monkeypatch):
    monkeypatch.setattr(devices.Devices, "begin", lambda self: None)

    async def run():
        async with api(board_http) as (client, service, _, clock):
            now = clock[0]
            cutoff = now - 24 * 60 * 60 * 1000
            rows = [("main", cutoff - 2, cutoff - 1), ("camera", cutoff - 2, cutoff + 1)]
            rows += [("main", now - i * 1000, now - i * 1000 + 1) for i in range(1, 54)]
            rows.append(("main", now - 1, None))
            service.store.db.executemany("INSERT INTO device_outages VALUES(?,?,?)", rows)
            view = view_rows((await client.get("/dashboard/devices")).json(), "devices")
            intervals = view["main"]["offline_intervals"]
            assert len(intervals) == 50 and intervals[0] == {"from_ms": now - 1, "to_ms": None}
            assert intervals[-1] == {"from_ms": now - 49000, "to_ms": now - 48999}
            assert view["camera"]["offline_intervals"] == [{"from_ms": cutoff - 2, "to_ms": cutoff + 1}]
            assert all(row["from_ms"] != cutoff - 2 for row in intervals)

    asyncio.run(run())


def test_local_replay_object_and_local_offline_sse(board_http, monkeypatch):
    from datetime import datetime, timezone

    monkeypatch.setattr(devices.Devices, "begin", lambda self: None)

    async def run():
        settings = ServiceSettings(personal_source="http", environment_source="http")
        async with api(board_http, settings=settings) as (client, service, _, clock):
            clock[0] += 2500
            raw = {
                "source": "studymate_perception", "schema_version": 1,
                "timestamp": datetime.fromtimestamp(clock[0] / 1000, timezone.utc).isoformat(),
                "activity": "pause", "state_duration_seconds": 12.5, "online": True,
                "decision_ready": True, "transition_pending": False, "source_kind": "file",
            }
            assert (await client.post("/events", json=raw)).json()["status"] == "accepted"
            service.step(clock[0], poll_sources=False)
            view = (await client.get("/dashboard/devices")).json()
            signal = view_rows(view, "signals")["perception_snapshot"]
            assert signal["summary"] == {"activity": "pause", "state_duration_seconds": 12.5}
            assert signal["data_origin"] == "replay"
            assert signal["source"] in (await client.get("/health")).json()["sources"]
            clock[0] += 5000
            raw["timestamp"] = datetime.fromtimestamp(clock[0] / 1000, timezone.utc).isoformat()
            raw["state_duration_seconds"] = 17.5
            assert (await client.post("/events", json=raw)).json()["status"] == "accepted"
            service.step(clock[0], poll_sources=False)
            updates = [event for event in service.store.events_after(view["as_of_seq"]) if event.kind == "device_status"]
            assert len(updates) == 1 and updates[0].data["device"]["status"] == "online"
            assert updates[0].data["signals"][0]["summary"]["state_duration_seconds"] == 17.5
            clock[0] += 20100
            service.step(clock[0], poll_sources=False)
            view = (await client.get("/dashboard/devices")).json()
            device = view_rows(view, "devices")["local"]
            signal = view_rows(view, "signals")["perception_snapshot"]
            assert device["status"] == "offline" and device["offline_since_ms"] == clock[0]
            assert signal["value"] is signal["summary"] is signal["ts_ms"] is None
            assert signal["data_origin"] == "replay" and signal["last_ts_ms"] == clock[0] - 20100
            changes = [event for event in service.store.events_after(0) if event.kind == "device_status"]
            assert changes[-1].data == {"device": device, "signals": [signal]}
            assert changes[-1].seq <= view["as_of_seq"]

    asyncio.run(run())
