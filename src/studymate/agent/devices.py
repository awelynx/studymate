"""Poll StudyMate hardware and build the dashboard's device and signal views."""

import asyncio
from dataclasses import dataclass, field
from ipaddress import ip_address
import json
import socket
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import ConfigDict, Field

from .action_types import ActuatorSummary, BoardActuator, BoardReceipt
from .events import ENV, PERCEPTION, PERCEPTION_SOURCE, identifier, is_replay_signal, validate_event
from .service_types import Payload

TIMEOUT_SECONDS = 2
READING_SECONDS = 5
STATUS_SECONDS = 10
OFFLINE_FAILURES = 3
DEVICE_UPDATE_MS = 5_000
CAMERA_STALE_SECONDS = 25
CAMERA_SOURCE_ID = "device-camera"

DeviceState = Literal["online", "offline", "unconfigured", "never_seen"]
Origin = Literal["real", "simulated", "replay"]
DeviceID = Literal["main", "camera", "local"]


class CameraTelemetry(Payload):
    mic_ok: bool | None = None
    mic_has_listener: bool | None = None
    mic_sample_rate: int | None = Field(default=None, gt=0)
    audio_bytes_sent: int | None = Field(default=None, ge=0)
    audio_port: int | None = Field(default=None, ge=1, le=65535)
    chip_temp_c: float | None = None
    stream_seconds: int | None = Field(default=None, ge=0)
    last_stream_end: str | None = None
    reset_reason: str | None = None


class BoardStatus(CameraTelemetry):
    model_config = ConfigDict(extra="ignore")

    device: Literal["main", "camera"]
    fw_version: str
    boot_id: str
    uptime_s: int = Field(ge=0)
    rssi_dbm: int | None
    free_mem: int = Field(ge=0)
    wifi_reconnects: int = Field(ge=0)
    last_error: str | None
    camera_ok: bool | None = None
    has_viewer: bool | None = None
    frames_sent: int | None = Field(default=None, ge=0)
    last_frame_age_ms: int | None = Field(default=None, ge=0)
    width: int | None = Field(default=None, gt=0)
    height: int | None = Field(default=None, gt=0)
    fps: float | None = Field(default=None, gt=0)
    uptime_ms: int | None = Field(default=None, ge=0)
    last_action: BoardReceipt | None = None
    actuators: dict[str, BoardActuator] | None = None


class Reading(Payload):
    model_config = ConfigDict(extra="ignore")

    boot_id: str
    seq: int = Field(ge=0)
    age_ms: int = Field(ge=0)
    status: Literal["valid", "warming_up", "crc_error", "sensor_missing"]
    co2_ppm: float | None
    temperature_c: float | None
    humidity_pct: float | None

    def event(self, now):
        boot = identifier(self.boot_id, "boot_id")
        return validate_event({
            "type": ENV, "event_id": f"main:{boot}:{self.seq}", "source": "main",
            "ts_ms": now - self.age_ms, "status": self.status, "data_origin": "real",
            "co2_ppm": self.co2_ppm, "temperature_c": self.temperature_c, "humidity_pct": self.humidity_pct,
        })


class OfflineInterval(Payload):
    from_ms: int
    to_ms: int | None


class DeviceEntry(Payload):
    device_id: DeviceID
    name: str
    model: str | None = None
    kind: Literal["board", "host"]
    status: DeviceState
    host: str | None = None
    port: int | None = None
    last_seen_ms: int | None = None
    offline_since_ms: int | None = None
    consecutive_failures: int | None = None
    attempts: int | None = None
    last_error: str | None = None
    last_error_ms: int | None = None
    hint: str | None = None
    firmware_version: str | None = None
    uptime_s: int | None = None
    rssi_dbm: int | None = None
    free_heap_bytes: int | None = None
    wifi_reconnects: int | None = None
    offline_intervals: list[OfflineInterval] = Field(default_factory=list)
    camera: CameraTelemetry | None = None


class CameraSummary(Payload):
    width: int | None
    height: int | None
    fps: float | None


class PerceptionSummary(Payload):
    activity: str | None
    state_duration_seconds: float | None


class SignalEntry(Payload):
    signal_id: str
    device_id: DeviceID
    name: str
    unit: str | None = None
    status: str
    value: int | float | None = None
    ts_ms: int | None = None
    last_value: int | float | None = None
    last_ts_ms: int | None = None
    summary: CameraSummary | PerceptionSummary | ActuatorSummary | None = None
    stale_after_s: float | None = None
    placeholder: bool = False
    data_origin: Origin | None = None
    source: str | None = None


class DeviceUpdate(Payload):
    device: DeviceEntry
    signals: list[SignalEntry]


class DeviceView(Payload):
    as_of_seq: int
    devices: list[DeviceEntry]
    signals: list[SignalEntry]


def endpoint(url, path):
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/") + "/" + path, parts.query, ""))


def configured_camera_url(settings):
    if (settings.environment_source == "device" or settings.voice_input == "board"
            or "camera_url" in settings.model_fields_set):
        return settings.camera_url
    return None


def connection_error(error):
    while error is not None:
        if isinstance(error, socket.gaierror):
            return "dns_resolution_failed"
        error = error.__cause__
    return "connection_failed"


@dataclass
class Board:
    id: str
    name: str
    model: str
    url: str | None
    last_seen_ms: int | None = None
    offline_since_ms: int | None = None
    attempts: int = 0
    failures: int = 0
    last_error: str | None = None
    last_error_ms: int | None = None
    last_restart_ms: int | None = None
    report: BoardStatus | None = None
    report_ms: int | None = None
    camera_active: bool = False
    camera_ok_ms: int | None = None
    boot_id: str | None = None
    past_boot_ids: set[str] = field(default_factory=set)
    latest: Reading | None = None
    latest_ms: int | None = None
    last_valid: dict | None = None
    last_valid_ms: int | None = None
    readable_since_ms: int | None = None

    @property
    def state(self) -> DeviceState:
        if self.url is None:
            return "unconfigured"
        if self.offline_since_ms is not None:
            return "offline"
        return "never_seen" if self.last_seen_ms is None else "online"

    def mark_error(self, text, now):
        self.last_error = text
        self.last_error_ms = now

    def observe_boot(self, boot_id, now):
        if boot_id in self.past_boot_ids:
            return False
        if self.boot_id is not None and self.boot_id != boot_id:
            self.past_boot_ids.add(self.boot_id)
            self.last_restart_ms = now
            self.latest = None
            self.latest_ms = None
            self.report = None
            self.report_ms = None
            self.camera_active = False
            self.camera_ok_ms = None
            self.readable_since_ms = now
        self.boot_id = boot_id
        return True

    def entry(self, intervals):
        report = self.report
        address = urlsplit(self.url) if self.url else None
        hint = None
        if self.state == "unconfigured":
            hint = f"请在服务配置中设置 {self.id}_url，或插入 USB 后运行 sm devices find"
        elif self.last_error in ("dns_resolution_failed", "connection_failed", "request_timeout") and self.state != "online":
            hint = "请检查板子联网，或插入 USB 后运行 sm devices find"
        return DeviceEntry(
            device_id=self.id, name=self.name, model=self.model, kind="board", status=self.state,
            host=address.hostname if address else None,
            port=(address.port or (443 if address.scheme == "https" else 80)) if address else None,
            last_seen_ms=self.last_seen_ms, offline_since_ms=self.offline_since_ms,
            attempts=self.attempts if self.url else None, consecutive_failures=self.failures if self.url else None,
            last_error=self.last_error, last_error_ms=self.last_error_ms, hint=hint,
            firmware_version=report.fw_version if report else None, uptime_s=report.uptime_s if report else None,
            rssi_dbm=report.rssi_dbm if report else None, free_heap_bytes=report.free_mem if report else None,
            wifi_reconnects=report.wifi_reconnects if report else None,
            offline_intervals=intervals,
            camera=CameraTelemetry(**report.model_dump(include=set(CameraTelemetry.model_fields)))
            if self.id == "camera" and report and report.audio_port is not None else None,
        )


class Devices:
    def __init__(self, service):
        self.service = service
        self.store = service.store
        settings = service.settings
        use_boards = settings.environment_source == "device"
        self.main = Board("main", "主板", "Adafruit Feather ESP32 V2", settings.main_url if use_boards else None)
        self.camera = Board(
            "camera", "摄像头板", "Seeed XIAO ESP32-S3 Sense",
            configured_camera_url(settings),
        )
        self.tasks = []
        self.pending_updates = set()
        self.actuator_completion_versions = {}
        prior_updates = {device: self.store.last_device_update(device) for device in ("main", "camera", "local")}
        self.published_ms = {
            device: update["ts_ms"] for device, update in prior_updates.items() if update is not None
        }
        self.last_perception = None
        self.local_samples = (None, None)
        if settings.personal_source in ("file", "http"):
            prior = self.store.db.execute(
                "SELECT payload FROM events WHERE type=? AND source=? AND json_extract(payload,'$.snapshot.online')=1 "
                "ORDER BY ts_ms DESC,seq DESC LIMIT 1", (PERCEPTION, PERCEPTION_SOURCE),
            ).fetchone()
            if prior:
                self.last_perception = json.loads(prior["payload"])
        self.local_offline_since = self.store.active_device_outage("local")
        self.local_status = "offline" if self.local_offline_since is not None else None
        for board in (self.main, self.camera):
            saved = self.store.db.execute(
                "SELECT boot_id,last_restart_ms FROM device_boots WHERE device=?", (board.id,),
            ).fetchone()
            if saved is None:
                # Older services could log outages before a board's first successful response.
                self.store.db.execute("DELETE FROM device_outages WHERE device=?", (board.id,))
            elif board.url:
                board.boot_id, board.last_restart_ms = saved
                board.offline_since_ms = self.store.active_device_outage(board.id)
                update = prior_updates[board.id]
                if update is not None:
                    board.last_seen_ms = update["last_seen_ms"]
        last = self.store.db.execute(
            "SELECT ts_ms,payload FROM events WHERE type=? AND source='main' AND data_origin='real' "
            "AND json_extract(payload,'$.status')='valid' ORDER BY ts_ms DESC,seq DESC LIMIT 1", (ENV,),
        ).fetchone()
        if last:
            self.main.last_valid_ms = last["ts_ms"]
            self.main.last_valid = json.loads(last["payload"])

    @property
    def camera_stream(self):
        return endpoint(self.camera.url, "stream") if self.camera.url else None

    def begin(self):
        for board in (self.main, self.camera):
            if not board.url and self.store.active_device_outage(board.id) is not None:
                now = self.store.clock()
                self.transition(board, "offline", now)
                self.flush_updates(now)
        if not self.main.url and not self.camera.url:
            return
        self.tasks.append(asyncio.create_task(self.run()))

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def run(self):
        async with httpx.AsyncClient(timeout=None, trust_env=False, follow_redirects=False) as client:
            async with asyncio.TaskGroup() as tasks:
                if self.main.url:
                    tasks.create_task(self.poll(client, self.main, "reading", READING_SECONDS))
                    tasks.create_task(self.poll(client, self.main, "status", STATUS_SECONDS))
                if self.camera.url:
                    tasks.create_task(self.poll(client, self.camera, "status", STATUS_SECONDS))

    async def poll(self, client, board, path, interval):
        clock = asyncio.get_running_loop().time
        due = clock()
        while True:
            await self.read(client, board, path)
            due += interval
            await asyncio.sleep(max(0, due - clock()))

    async def read(self, client, board, path):
        board.attempts += 1
        completion_versions = self.actuator_completion_versions.copy() if board is self.main and path == "status" else None
        resolving = False
        try:
            async with asyncio.timeout(TIMEOUT_SECONDS):
                hostname = urlsplit(board.url).hostname
                try:
                    ip_address(hostname)
                except ValueError:
                    resolving = True
                    await asyncio.get_running_loop().getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
                    resolving = False
                response = await client.get(endpoint(board.url, path))
                response.raise_for_status()
                payload = response.json()
                now = self.store.clock()
                if path == "reading":
                    data = Reading.model_validate(payload)
                    event = data.event(now)
                else:
                    data = BoardStatus.model_validate(payload)
                    if data.device != board.id:
                        raise ValueError("unexpected device")
                identifier(data.boot_id, "boot_id")
        except (TimeoutError, httpx.TimeoutException):
            self.failed(board, "dns_resolution_failed" if resolving else "request_timeout")
        except socket.gaierror:
            self.failed(board, "dns_resolution_failed")
        except httpx.ConnectError as error:
            self.failed(board, connection_error(error))
        except httpx.HTTPStatusError:
            self.failed(board, "http_error")
        except httpx.HTTPError:
            self.failed(board, "connection_failed")
        except (ValueError, TypeError, httpx.InvalidURL):
            self.failed(board, "invalid_response")
        else:
            previous = board.state
            boot_changed = board.boot_id != data.boot_id
            if not board.observe_boot(data.boot_id, now):
                return
            if boot_changed:
                self.store.db.execute(
                    "INSERT INTO device_boots VALUES(?,?,?) ON CONFLICT(device) DO UPDATE SET "
                    "boot_id=excluded.boot_id,last_restart_ms=excluded.last_restart_ms",
                    (board.id, board.boot_id, board.last_restart_ms),
                )
            board.last_seen_ms = now
            board.failures = 0
            board.offline_since_ms = None
            if previous == "offline":
                board.readable_since_ms = now
            if path == "reading":
                new_reading = board.latest is None or data.seq > board.latest.seq
                if new_reading:
                    board.latest, board.latest_ms = data, event["ts_ms"]
                    if data.status == "valid":
                        board.last_valid, board.last_valid_ms = event, event["ts_ms"]
                self.service.ingest([event], transport="device")
            else:
                if board.id == "camera":
                    new_reading = self.update_camera_status(board, data, now)
                else:
                    if not boot_changed:
                        for target, version in self.actuator_completion_versions.items():
                            if completion_versions.get(target) != version:
                                self.invalidate_actuator_report(data, target)
                    new_reading = data.actuators is not None and (
                        board.report is None or board.report.actuators != data.actuators
                    )
                board.report, board.report_ms = data, now
                if data.last_error is not None and data.last_error != board.last_error:
                    board.mark_error(data.last_error, now)
            if new_reading:
                self.pending_updates.add(board.id)
            self.transition(board, previous, now)
            self.flush_updates(now)

    def failed(self, board, error):
        now = self.store.clock()
        previous = board.state
        board.failures += 1
        board.mark_error(error, now)
        if board.boot_id is not None and board.failures >= OFFLINE_FAILURES and board.offline_since_ms is None:
            board.offline_since_ms = now
        self.transition(board, previous, now)
        self.flush_updates(now)

    def update_camera_status(self, board, report, now):
        prior = board.report
        grew = (
            prior is not None and prior.frames_sent is not None and report.frames_sent is not None
            and report.frames_sent > prior.frames_sent
        )
        active = report.has_viewer is True or grew
        changed = (
            prior is None or prior.camera_ok != report.camera_ok or active != board.camera_active
            or grew or (report.camera_ok is True and not active and board.camera_ok_ms != now)
        )
        board.camera_active = active
        if report.camera_ok is True:
            board.camera_ok_ms = now
        return changed

    def intervals(self, device_id, now):
        return [
            OfflineInterval(from_ms=row["start_ms"], to_ms=row["end_ms"])
            for row in self.store.device_outage_history(device_id, now)
        ]

    def transition(self, board, previous, now):
        if board.state == previous:
            return
        self.store.record_device_outage(board.id, board.state == "offline", now)
        self.pending_updates.add(board.id)

    def flush_updates(self, now, local=None):
        wall_ms = self.store.clock()
        for device_id, board in (("main", self.main), ("camera", self.camera), ("local", None)):
            published = self.published_ms.get(device_id)
            if device_id not in self.pending_updates or (published is not None and wall_ms - published < DEVICE_UPDATE_MS):
                continue
            update = self.board_update(board, now) if board else (local or self.sync_local(now))
            self.publish_update(update, wall_ms)

    def publish_update(self, update, now):
        device_id = update.device.device_id
        self.store.add_stream("device_status", update.model_dump())
        self.published_ms[device_id] = now
        self.pending_updates.discard(device_id)

    @staticmethod
    def invalidate_actuator_report(report, target):
        if report and report.actuators and (driver := report.actuators.get(target)):
            driver.busy = False
            driver.last_action = None

    def action_finished(self, target, now, *, rejected_busy=False):
        if not rejected_busy:
            # A status poll sent before the receipt may still return an older actuator state.
            self.actuator_completion_versions[target] = self.store.latest_event_seq()
            self.invalidate_actuator_report(self.main.report, target)
        self.publish_update(self.board_update(self.main, now), now)

    def source(self, name):
        return name if name and self.store.has_health_source(name) else None

    def environment_available(self, event):
        if self.service.settings.environment_source != "device":
            return True
        return bool(
            event and event["source"] == self.main.id and self.main.state == "online"
            and (self.main.latest is not None or self.main.report is not None)
            and (self.main.readable_since_ms is None or event["ts_ms"] >= self.main.readable_since_ms)
        )

    def board_update(self, board, now) -> DeviceUpdate:
        if board.id == "main":
            signals = self.environment_signals(now)
            signals.extend(self.actuator_signals())
            signals.append(SignalEntry(
                signal_id="button", device_id="main", name="按键", status="not_connected", placeholder=True,
            ))
        else:
            signals = [self.camera_signal(now)]
        return DeviceUpdate(device=board.entry(self.intervals(board.id, now)), signals=signals)

    def view(self):
        now = self.store.clock()
        updates = [self.board_update(self.main, now), self.board_update(self.camera, now), self.sync_local(now)]
        return DeviceView(
            as_of_seq=self.store.latest_event_seq(), devices=[item.device for item in updates],
            signals=[signal for item in updates for signal in item.signals],
        )

    def environment_signals(self, now):
        board = self.main
        latest, sampled = board.latest, board.latest_ms
        present = board.state == "online" and sampled is not None and (
            board.readable_since_ms is None or sampled >= board.readable_since_ms
        )
        ttl = self.service.config.environment.valid_seconds
        valid = present and latest.status == "valid" and now - sampled <= 1000 * ttl
        status = (
            latest.status if present and latest.status != "valid" else
            "stale" if present and not valid else
            "valid" if valid else board.state if board.state != "online" else "never_seen"
        )
        source = self.source("main")
        return [
            SignalEntry(
                signal_id=field, device_id=board.id, name=name, unit=unit, status=status,
                value=getattr(latest, field) if valid else None, ts_ms=sampled if present else None,
                last_value=board.last_valid.get(field) if board.last_valid else None,
                last_ts_ms=board.last_valid_ms, stale_after_s=ttl, data_origin="real", source=source,
            )
            for field, name, unit in ENV_SIGNALS
        ]

    def actuator_signals(self):
        board = self.main
        reported = (board.report.actuators or {}) if board.report else {}
        signals = []
        for target, name in (("oled", "OLED"), ("servo", "舵机"), ("speaker", "扬声器")):
            driver = reported.get(target)
            latest = self.store.db.execute(
                "SELECT kind,result,completed_ms FROM hardware_actions "
                "WHERE target=? AND result IN ('ok','failed','timeout') ORDER BY completed_ms DESC,seq DESC LIMIT 1",
                (target,),
            ).fetchone()
            pending = self.store.db.execute(
                "SELECT 1 FROM hardware_actions WHERE target=? AND result IS NULL LIMIT 1", (target,),
            ).fetchone()
            kind, result, completed = tuple(latest) if latest else (None, None, None)
            if driver and driver.last_action and driver.last_action.completed_ms is not None:
                receipt = driver.last_action
                uptime = board.report.uptime_ms if board.report.uptime_ms is not None else board.report.uptime_s * 1000
                timestamp = board.report_ms - max(0, uptime - receipt.completed_ms)
                if completed is None or timestamp > completed:
                    kind = "voice" if receipt.kind == "audio" else receipt.kind
                    result, completed = ("ok" if receipt.result == "done" else "failed"), timestamp
            if board.state != "online":
                status = "unavailable"
            elif driver is None or not driver.initialized:
                status = "not_initialized"
            elif pending or driver.busy:
                status = "busy"
            elif result in ("failed", "timeout"):
                status = "error"
            else:
                status = "ready"
            signals.append(SignalEntry(
                signal_id=target, device_id="main", name=name, status=status, data_origin="real",
                summary=ActuatorSummary(last_kind=kind, last_result=result, last_ts_ms=completed),
            ))
        return signals

    def camera_signal(self, now):
        board = self.camera
        report = board.report
        if report is not None and report.last_frame_age_ms is not None:
            frame_ms = board.report_ms - report.last_frame_age_ms
        else:
            frame_ms = None
        sampled = frame_ms if board.camera_active else board.camera_ok_ms
        online = board.state == "online"
        if not online:
            status = board.state
        elif report is not None and report.camera_ok is False:
            status, sampled = "sensor_missing", None
        elif not board.camera_active:
            status = "idle" if report is not None else "never_seen"
        else:
            status = "stale" if sampled is not None and now - sampled > 1000 * CAMERA_STALE_SECONDS else "valid"
        return SignalEntry(
            signal_id="camera_frame", device_id="camera", name="视频帧", status=status,
            ts_ms=sampled if online else None, last_ts_ms=frame_ms,
            summary=CameraSummary(width=report.width, height=report.height, fps=report.fps) if report and online else None,
            stale_after_s=CAMERA_STALE_SECONDS, data_origin="real", source=self.source("camera"),
        )

    def sync_local(self, now):
        status, signals = self.local_signals(now)
        previous = self.local_status
        changed = status != previous and (previous is not None or status == "offline")
        if changed:
            self.store.record_device_outage("local", status == "offline", now)
            self.local_offline_since = self.store.active_device_outage("local")
        memory = self.service.agent.memory
        perception = memory.person if signals[0].ts_ms is not None else None
        environment = memory.latest_reading if len(signals) > 1 and signals[1].ts_ms is not None else None
        samples = tuple(sample["event_id"] if sample else None for sample in (perception, environment))
        if changed or any(current is not None and current != prior for current, prior in zip(samples, self.local_samples)):
            self.pending_updates.add("local")
        self.local_samples = samples
        self.local_status = status
        return DeviceUpdate(
            device=DeviceEntry(
                device_id="local", name="本机", model="Mac（本机）", kind="host", status=status,
                last_seen_ms=self.last_perception["ts_ms"] if self.last_perception else None,
                offline_since_ms=self.local_offline_since if status == "offline" else None,
                offline_intervals=self.intervals("local", now),
            ),
            signals=signals,
        )

    def local_signals(self, now):
        service = self.service
        config, settings = service.config, service.settings
        memory = service.agent.memory
        person = memory.person
        ttl = config.state.signal_seconds
        available = bool(
            person and service.person_available(person) and 0 <= now - person["ts_ms"] <= 1000 * ttl
        )
        supervisor = service.perception_status()
        raw = person.get("snapshot") if person else None
        raw_online = bool(raw and available and raw.get("online") is not False)
        simulated_person = settings.personal_source == "simulated"
        simulated_env = settings.environment_source == "simulated"
        simulated_sample = person if simulated_person and person and person["data_origin"] == "simulated" else None
        if raw_online or (simulated_sample and available):
            self.last_perception = person
        last = self.last_perception
        status = (
            "online" if raw_online or simulated_person or simulated_env else
            "unconfigured" if settings.personal_source == "disabled" else
            "offline" if supervisor.status in ("failed", "camera_denied", "stopped") or self.local_offline_since is not None
            or raw is not None or last is not None else "never_seen"
        )
        if simulated_person:
            signal_origin = "simulated"
            sampled = simulated_sample["ts_ms"] if simulated_sample else None
            source = simulated_sample["source"] if simulated_sample else None
            current = bool(simulated_sample and available)
            summary = PerceptionSummary(activity=memory.state, state_duration_seconds=None) if current else None
            signal_status = "valid" if current else "never_seen" if sampled is None else "stale"
        else:
            chosen = person if raw_online else last or (person if raw else None)
            signal_origin = "replay" if is_replay_signal(chosen) else chosen["data_origin"] if chosen else "real"
            sampled = person["ts_ms"] if raw_online else None
            source = PERCEPTION_SOURCE
            summary = (
                PerceptionSummary(activity=raw["activity"], state_duration_seconds=person["state_duration_seconds"])
                if raw_online else None
            )
            signal_status = "valid" if raw_online else "unconfigured" if settings.personal_source == "disabled" else (
                "offline" if raw or last or status == "offline" else "never_seen"
            )
        signals = [SignalEntry(
            signal_id="perception_snapshot", device_id="local", name="感知快照",
            status=signal_status, ts_ms=sampled,
            last_ts_ms=last["ts_ms"] if last else None, summary=summary,
            stale_after_s=ttl, data_origin=signal_origin, source=self.source(source),
        )]
        if simulated_env:
            signals.extend(self.simulated_environment_signals(memory.latest_reading, now))
        return status, signals

    def simulated_environment_signals(self, sample, now):
        sampled = sample["ts_ms"] if sample and sample["data_origin"] == "simulated" else None
        ttl = self.service.config.environment.valid_seconds
        valid = sampled is not None and now - sampled <= 1000 * ttl and sample["status"] == "valid"
        source = self.source(sample["source"]) if sampled is not None else None
        return [
            SignalEntry(
                signal_id=field, device_id="local", name=name, unit=unit,
                status="valid" if valid else "never_seen" if sampled is None else "stale",
                value=sample[field] if valid else None, ts_ms=sampled, stale_after_s=ttl,
                last_value=sample.get(field) if sampled is not None else None, last_ts_ms=sampled,
                data_origin="simulated", source=source,
            )
            for field, name, unit in ENV_SIGNALS
        ]


ENV_SIGNALS = (
    ("co2_ppm", "CO₂", "ppm"), ("temperature_c", "温度", "°C"), ("humidity_pct", "湿度", "%RH"),
)
