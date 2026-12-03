"""Supervise the optional local perception child without importing its native libraries."""

import asyncio
from collections import deque
from contextlib import suppress
from errno import EADDRINUSE
import json
import logging
import os
from pathlib import Path
import re
import socket
import sys
from tempfile import NamedTemporaryFile

from .devices import CAMERA_SOURCE_ID
from .events import PERCEPTION, validate_event
from .service_types import PerceptionStatus


LOG = logging.getLogger(__name__)
RETRY_SECONDS = (1, 2, 5)
FAILURE_WINDOW_SECONDS = 60
FAILURE_LIMIT = 5
SNAPSHOT_MS = 3000
SHUTDOWN_SECONDS = 5
LOG_BYTES = 1 << 20
LOG_FILES = 3
HUMAN_EXIT_CODES = {40: "needs_enrollment", 42: "camera_denied"}
SOURCE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_:-]{0,63}")


def port_available(port):
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError as error:
            if error.errno != EADDRINUSE:
                raise
            return False
    return True


class ChildLog:
    def __init__(self, path):
        self.path = path

    def write(self, data):
        size = self.path.stat().st_size if self.path.exists() else 0
        while data:
            if size >= LOG_BYTES:
                for index in range(LOG_FILES - 1, 0, -1):
                    previous = self.path if index == 1 else self.path.with_suffix(f".log.{index - 1}")
                    if previous.exists():
                        previous.replace(self.path.with_suffix(f".log.{index}"))
                size = 0
            chunk, data = data[:LOG_BYTES - size], data[LOG_BYTES - size:]
            with self.path.open("ab") as stream:
                stream.write(chunk)
            size += len(chunk)

    async def drain(self, reader):
        failed = False
        while chunk := await reader.read(65_536):
            if not failed:
                try:
                    self.write(chunk)
                except OSError:
                    LOG.exception("Could not write the local perception log")
                    failed = True


class PerceptionSupervisor:
    def __init__(self, settings, clock, publish, *, command=None, camera_stream=None):
        self.settings = settings
        self.clock = clock
        self.publish = publish
        self.command = command or (sys.executable, "-u", "-m", "perception.main")
        self.camera_stream = camera_stream
        self.path = Path(settings.perception_file) if settings.perception_managed else None
        self.log = ChildLog(Path("data/local/perception.log"))
        self.process = None
        self.task = None
        self.stop_requested = asyncio.Event()
        self.lock = asyncio.Lock()
        self.failures = deque()
        self.latest_event = None
        self.status = PerceptionStatus(
            managed=settings.perception_managed,
            status="stopped" if settings.perception_managed else "disabled",
            reason="disabled_by_flag" if settings.personal_source == "disabled" else None,
            source_id=self.configured_source_id() if settings.perception_managed else None,
            hint="托管感知尚未启动。" if settings.perception_managed else "感知托管已关闭。",
        )

    def configured_source_id(self):
        source = self.settings.perception_source
        return source if SOURCE_ID.fullmatch(source) else None

    def update(self, status, reason=None, **fields):
        current = self.status.model_copy(update={"status": status, "reason": reason, **fields})
        mismatch_hint = "当前视频源与校准来源不同。可切回原视频源，或用当前视频源重新校准。"
        fallback_hint = "未做个人校准，当前只按是否在座和键鼠活动判断，分不出看纸和暂停。"
        if status == "needs_enrollment":
            hint = (
                "请面对摄像头并运行 "
                f"curl -X POST http://127.0.0.1:{self.settings.perception_port}/control/enroll"
            )
            if current.calibration == "source_mismatch":
                hint += "。 " + mismatch_hint
            elif current.calibration == "fallback":
                hint += "。 " + fallback_hint
        elif status == "running" and current.calibration == "fallback":
            hint = fallback_hint
        elif status == "running" and current.calibration == "missing":
            source = current.source_id or self.settings.perception_source
            camera = source.partition(":")[2]
            camera_arg = f" --camera {camera}" if source.startswith("camera:") and camera.isascii() and camera.isdigit() else ""
            hint = "预览和登记可用。请运行 uv run --locked --extra perception python -m perception.target_calibration" + camera_arg
        elif status == "running" and current.calibration == "source_mismatch":
            hint = mismatch_hint
        else:
            hint = {
                "disabled": "感知托管已关闭。",
                "starting": "感知端口暂被占用，正在等待重试。" if reason == "port_in_use" else "正在等待感知快照。",
                "running": "本机感知正在运行。",
                "camera_denied": "请在系统设置中授予启动服务的终端摄像头权限，再重启感知。",
                "failed": "感知端口已占用，请释放后重启。" if reason == "port_in_use" else "请检查感知日志，再重启感知。",
                "stopped": "托管感知已停止。",
            }[status]
        current = current.model_copy(update={"hint": hint})
        if current != self.status:
            self.status = current
            self.publish(current)

    def start(self):
        if self.status.managed and (self.task is None or self.task.done()):
            self.stop_requested.clear()
            self.update("starting", "awaiting_snapshot", calibration=None)
            self.task = asyncio.create_task(self.run())

    async def stop(self):
        async with self.lock:
            await self.stop_process()

    async def restart(self):
        async with self.lock:
            if self.status.managed:
                await self.stop_process()
                self.failures.clear()
                self.update("starting", "awaiting_snapshot", restarts=0, last_exit_code=None, started_ms=None,
                            source_id=self.configured_source_id())
                self.start()
            return self.status

    async def stop_process(self):
        if self.task is not None:
            self.stop_requested.set()
            try:
                await asyncio.shield(self.task)
            except asyncio.CancelledError:
                await asyncio.shield(self.task)
                raise
        if self.status.managed:
            self.update("stopped", calibration=None)

    def refresh(self, now):
        proc = self.process
        if proc is None or proc.returncode is not None or self.stop_requested.is_set():
            return None
        try:
            event = validate_event(json.loads(self.path.read_bytes()))
            if event["type"] != PERCEPTION or not self.status.started_ms <= event["ts_ms"] <= now:
                event = None
        except (OSError, ValueError, RecursionError):
            event = None
        if event is not None and (self.latest_event is None or event["ts_ms"] >= self.latest_event["ts_ms"]):
            self.latest_event = event
        if not self.fresh(now):
            self.update("starting", "awaiting_snapshot" if self.latest_event is None else "snapshot_stale")
            return None
        snapshot = self.latest_event["snapshot"]
        source = snapshot.get("source_id")
        source_id = source if isinstance(source, str) and SOURCE_ID.fullmatch(source) else self.status.source_id
        calibration = snapshot.get("calibration")
        if calibration not in ("ready", "missing", "source_mismatch", "fallback"):
            if snapshot.get("reason") == "needs_calibration":
                calibration = "missing"
            else:
                calibration = "source_mismatch" if snapshot.get("calibration_source_mismatch") is True else "ready"
        if calibration == "missing":
            self.update("running", "needs_calibration", source_id=source_id, calibration=calibration)
            return self.latest_event
        if snapshot.get("enrolled") is not True:
            self.update("needs_enrollment", "not_enrolled", source_id=source_id, calibration=calibration)
            return None
        self.update("running", source_id=source_id, calibration=calibration)
        return self.latest_event

    def fresh(self, now):
        return self.latest_event is not None and 0 <= now - self.latest_event["ts_ms"] <= SNAPSHOT_MS

    async def spawn(self):
        # A stale payload can be younger than the agent's ordinary signal TTL.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.log.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.unlink(missing_ok=True)
        started = self.clock()
        source = self.settings.perception_source
        if source.startswith(("http://", "https://")):
            source = f"http:{source}"
        sources_args = []
        if self.camera_stream:
            destination = self.path.with_name("perception-device-sources.toml")
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=destination.parent, delete=False) as stream:
                stream.write(
                    f'[[sources]]\nid = "{CAMERA_SOURCE_ID}"\nkind = "http"\n'
                    f'value = {json.dumps(self.camera_stream, ensure_ascii=False)}\nlabel = "摄像头板"\n',
                )
            Path(stream.name).replace(destination)
            sources_args = ["--sources-config", str(destination)]
        self.process = await asyncio.create_subprocess_exec(
            *self.command, "--no-window", "--source", source, *sources_args,
            "--preview-port", str(self.settings.perception_port), "--state-path", str(self.path),
            "--uncalibrated-idle-seconds", str(self.settings.perception_uncalibrated_idle_seconds),
            *(["--no-uncalibrated-fallback"] if not self.settings.perception_uncalibrated_fallback else []),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            env=os.environ | {"STUDYMATE_PERCEPTION_PARENT_PID": str(os.getpid())}, start_new_session=True,
        )
        self.update("starting", "awaiting_snapshot", started_ms=started, source_id=self.configured_source_id())

    async def wait_child(self, stopping):
        proc = self.process
        drain = asyncio.create_task(self.log.drain(proc.stdout))
        exited = asyncio.create_task(proc.wait())
        await asyncio.wait((exited, stopping), return_when=asyncio.FIRST_COMPLETED)
        if not exited.done() and self.stop_requested.is_set():
            with suppress(ProcessLookupError):
                proc.terminate()
            if not (await asyncio.wait((exited,), timeout=SHUTDOWN_SECONDS))[0]:
                with suppress(ProcessLookupError):
                    proc.kill()
        code = await exited
        await drain
        self.process = None
        return code

    async def run(self):
        stopping = asyncio.create_task(self.stop_requested.wait())
        try:
            while not self.stop_requested.is_set():
                self.latest_event = None
                failure = None
                code = None
                try:
                    if not port_available(self.settings.perception_port):
                        failure = "port_in_use"
                    else:
                        await self.spawn()
                except OSError:
                    LOG.exception("Could not start the local perception process")
                else:
                    if failure is None:
                        code = await self.wait_child(stopping)
                if self.stop_requested.is_set():
                    self.update("stopped", calibration=None, last_exit_code=code)
                    return
                if code in HUMAN_EXIT_CODES:
                    status = HUMAN_EXIT_CODES[code]
                    self.update(status, status, last_exit_code=code)
                    return
                now = asyncio.get_running_loop().time()
                self.failures.append(now)
                while self.failures[0] <= now - FAILURE_WINDOW_SECONDS:
                    self.failures.popleft()
                if len(self.failures) >= FAILURE_LIMIT:
                    self.update("failed", failure or "restart_limit", calibration=None, last_exit_code=code)
                    return
                delay = RETRY_SECONDS[min(len(self.failures) - 1, len(RETRY_SECONDS) - 1)]
                self.update("starting", failure or "restarting", calibration=None, last_exit_code=code)
                await asyncio.wait((stopping,), timeout=delay)
                if not self.stop_requested.is_set():
                    self.update("starting", "awaiting_snapshot", restarts=self.status.restarts + 1, calibration=None)
        finally:
            stopping.cancel()
            await asyncio.gather(stopping, return_exceptions=True)
