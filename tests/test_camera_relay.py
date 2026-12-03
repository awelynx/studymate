import asyncio
from contextlib import asynccontextmanager
import socket

from fastapi import FastAPI
from fastapi.responses import JSONResponse, StreamingResponse
import httpx
import pytest
import uvicorn

from studymate.agent import camera_relay, devices
from studymate.agent.http_service import create_app
from studymate.agent.service_cli import StudyMateServer
from studymate.agent.service_types import ServiceSettings


PREVIEW = "/dashboard/camera-preview"
STATUS = PREVIEW + "/status"
BROWSER = {"X-StudyMate-Preview": "1"}


@asynccontextmanager
async def serve(app_factory, server_type=uvicorn.Server):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        config = uvicorn.Config(app_factory(port), log_level="warning", ws="none")
        server = server_type(config)
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(3):
                while not server.started:
                    await asyncio.sleep(0.005)
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, timeout=4)


class FakeCamera:
    def __init__(self, script):
        self.requests = []
        self.closed = asyncio.Event()
        self.app = FastAPI()

        @self.app.get("/stream")
        async def stream():
            self.requests.append(asyncio.get_running_loop().time())
            return script(self, len(self.requests))

    def stream(self, body):
        async def parts():
            try:
                async for item in body:
                    yield item
            finally:
                self.closed.set()

        return StreamingResponse(parts(), media_type='multipart/x-mixed-replace; boundary="fake"')

    @staticmethod
    def cooling(remaining, thermal_hold):
        return JSONResponse(status_code=503, headers={"Retry-After": "1"},
                            content={"error": "cooling", "remaining_seconds": remaining, "thermal_hold": thermal_hold})


def part(data, boundary=b"fake"):
    return (b"--" + boundary + b"\r\nContent-Type: image/jpeg\r\n"
            + f"Content-Length: {len(data)}\r\n\r\n".encode("ascii") + data + b"\r\n")


async def one_frame(data):
    packet = part(data)
    yield packet[:28]
    await asyncio.sleep(0.02)
    yield packet[28:]
    await asyncio.Event().wait()


@asynccontextmanager
async def run_relay(monkeypatch, script):
    monkeypatch.setattr(devices.Devices, "begin", lambda self: None)
    board = FakeCamera(script)
    async with serve(lambda _: board.app) as upstream:
        def service(port):
            settings = ServiceSettings(port=port, environment_source="http", personal_source="http",
                                       camera_url=upstream, decision_model_dir="missing")
            return create_app(":memory:", settings=settings, force_fake=True)

        async with (serve(service, StudyMateServer) as base,
                    httpx.AsyncClient(base_url=base, trust_env=False, timeout=12) as client):
            yield client, board


async def status_is(client, expected):
    async with asyncio.timeout(3):
        while True:
            status = (await client.get(STATUS)).raise_for_status().json()
            if status["status"] == expected:
                return status
            await asyncio.sleep(0.01)


def test_camera_preview_and_perception_share_frames_and_idle_disconnect(monkeypatch):
    assert camera_relay.IDLE_SECONDS == 10
    monkeypatch.setattr(camera_relay, "IDLE_SECONDS", 0.35)
    picture = b"\xff\xd8shared\xff\xd9"

    async def run():
        async with run_relay(monkeypatch, lambda camera, _: camera.stream(one_frame(picture))) as (client, board):
            assert (await client.get(STATUS)).json()["status"] == "idle"
            assert not board.requests
            listing = (await client.get("/dashboard/video-sources")).raise_for_status().json()
            source, = listing["sources"]
            assert source["id"] == "device-camera"
            local_stream = "http://" + source["value"]
            assert local_stream == str(client.base_url.join(camera_relay.LOCAL_CAMERA_PATH))
            browser = {"Sec-Fetch-Site": "cross-site"}
            assert (await client.get(local_stream, headers=browser)).status_code == 403
            async with (client.stream("GET", PREVIEW, headers=BROWSER) as preview,
                        client.stream("GET", local_stream) as perception):
                assert preview.headers["cache-control"] == "no-store"
                frames = await asyncio.gather(*(anext(camera_relay.jpeg_frames(item)) for item in (preview, perception)))
                assert frames == [picture, picture]
                assert len(board.requests) == 1
            await asyncio.sleep(0.08)
            assert not board.closed.is_set()
            async with client.stream("GET", PREVIEW, headers=BROWSER) as preview:
                assert await anext(camera_relay.jpeg_frames(preview)) == picture
                await asyncio.sleep(0.35)
                assert not board.closed.is_set()
            async with asyncio.timeout(2):
                await board.closed.wait()
            await status_is(client, "idle")
            assert len(board.requests) == 1

    asyncio.run(run())


def test_perception_decoder_reads_the_shared_relay(monkeypatch):
    cv2 = pytest.importorskip("cv2")
    from perception.video_sources import OpenCVInput, VideoSource, np

    image = np.full((24, 32, 3), 128, dtype=np.uint8)
    ok, encoded = cv2.imencode(".jpg", image)
    assert ok

    async def pictures():
        while True:
            yield part(encoded.tobytes())
            await asyncio.sleep(0.03)

    def read(url):
        capture = OpenCVInput(VideoSource("device-camera", "http", url, "Camera board"))
        try:
            capture.open()
            return capture.read()
        finally:
            capture.release()

    async def run():
        async with run_relay(monkeypatch, lambda camera, _: camera.stream(pictures())) as (client, board):
            async with client.stream("GET", PREVIEW, headers=BROWSER) as preview:
                assert await anext(camera_relay.jpeg_frames(preview)) == encoded.tobytes()
                url = str(client.base_url.join(camera_relay.LOCAL_CAMERA_PATH))
                ok, frame = await asyncio.to_thread(read, url)
                assert ok and np.array_equal(frame, image)
                assert len(board.requests) == 1

    asyncio.run(run())


def test_camera_preview_reconnects_after_firmware_cooldown_and_thermal_hold(monkeypatch):
    monkeypatch.setattr(camera_relay, "STALL_SECONDS", 0.40)
    monkeypatch.setattr(camera_relay, "RETRY_SECONDS", (0.04,))
    assert camera_relay.THERMAL_PROBE_SECONDS == 10
    monkeypatch.setattr(camera_relay, "THERMAL_PROBE_SECONDS", 0.30)

    async def run():
        protection = asyncio.Event()

        async def until_protected():
            yield part(b"before")
            await protection.wait()
            yield b"--fake--\r\n"

        def script(camera, attempt):
            if attempt == 1:
                return camera.stream(until_protected())
            if attempt == 2:
                return camera.cooling(2, thermal_hold=False)
            if attempt in (3, 4):
                return camera.cooling(0, thermal_hold=True)
            return camera.stream(one_frame(b"after"))

        async with run_relay(monkeypatch, script) as (client, board):
            async with client.stream("GET", PREVIEW, headers=BROWSER) as preview:
                frames = camera_relay.jpeg_frames(preview)
                assert await anext(frames) == b"before"
                protection.set()
                cooling = await status_is(client, "cooling")
                assert 1 <= cooling["remaining_seconds"] <= 2
                assert cooling["retrying"] and cooling["reason"] is None
                assert 0 < cooling["next_retry_ms"] - cooling["server_now_ms"] <= 1000
                hold = await status_is(client, "thermal_hold")
                assert hold["remaining_seconds"] == 0 and hold["retrying"]
                assert hold["since_ms"] > cooling["since_ms"]
                assert 0 < hold["next_retry_ms"] - hold["server_now_ms"] <= 300
                assert await anext(frames) == b"after"
                resumed = await status_is(client, "streaming")
                assert not resumed["retrying"] and resumed["next_retry_ms"] is None
                _, cooling_at, hold_at, next_probe_at, resumed_at = board.requests
                assert hold_at - cooling_at >= 0.99
                assert next_probe_at - hold_at >= 0.29
                assert resumed_at - next_probe_at >= 0.29

    asyncio.run(run())


def test_camera_preview_stops_after_eight_seconds_without_a_complete_frame(monkeypatch):
    async def trickle():
        yield part(b"first-frame")
        while True:
            await asyncio.sleep(0.25)
            yield b"x"

    async def run():
        async with run_relay(monkeypatch, lambda camera, _: camera.stream(trickle())) as (client, board):
            async with client.stream("GET", PREVIEW, headers=BROWSER) as preview:
                frames = camera_relay.jpeg_frames(preview)
                assert await anext(frames) == b"first-frame"
                clock = asyncio.get_running_loop().time
                started = clock()
                end = asyncio.create_task(anext(frames, None))
                await asyncio.wait((end,), timeout=5.25)
                assert not end.done()
                assert await end is None
                assert 7.8 <= clock() - started < 9.5
                terminal = await status_is(client, "camera_unavailable")
                assert not terminal["retrying"] and terminal["next_retry_ms"] is None
                assert terminal["reason"] == "camera_stalled"
                assert len(board.requests) == 1

    asyncio.run(run())


def test_camera_relay_limits_upstream_connection_duration(monkeypatch):
    assert camera_relay.MAX_CONNECTION_SECONDS == 300
    monkeypatch.setattr(camera_relay, "MAX_CONNECTION_SECONDS", 0.18)
    monkeypatch.setattr(camera_relay, "RETRY_SECONDS", (0.04,))

    async def run():
        async with run_relay(monkeypatch, lambda camera, n: camera.stream(one_frame(str(n).encode()))) as (client, board):
            async with client.stream("GET", PREVIEW, headers=BROWSER) as preview:
                frames = camera_relay.jpeg_frames(preview)
                assert await anext(frames) == b"1"
                assert await anext(frames) == b"2"
                assert board.closed.is_set()

    asyncio.run(run())


def test_camera_preview_keeps_waiting_and_retries_at_capped_intervals(monkeypatch):
    assert camera_relay.RETRY_SECONDS == (1, 2, 5, 10)
    delays = (0.06, 0.12, 0.30, 0.60)
    monkeypatch.setattr(camera_relay, "RETRY_SECONDS", delays)
    monkeypatch.setattr(camera_relay, "STALL_SECONDS", 0.15)

    def script(camera, attempt):
        if attempt <= 6:
            return JSONResponse(status_code=503, content={"error": "stream_busy"})
        return camera.stream(one_frame(b"recovered"))

    async def run():
        async with run_relay(monkeypatch, script) as (client, board):
            async with client.stream("GET", PREVIEW, headers=BROWSER) as preview:
                first = await status_is(client, "camera_unavailable")
                assert first["server_now_ms"] >= first["since_ms"] > 1_700_000_000_000
                assert first["retrying"] is True and first["reason"] == "stream_busy"
                async with asyncio.timeout(2):
                    while len(board.requests) < 5:
                        await asyncio.sleep(0.02)
                later = await status_is(client, "camera_unavailable")
                assert later["since_ms"] == first["since_ms"] and later["retrying"]
                assert 0 < later["next_retry_ms"] - later["server_now_ms"] <= 600
                assert await anext(camera_relay.jpeg_frames(preview)) == b"recovered"
                resumed = await status_is(client, "streaming")
                assert resumed["since_ms"] > later["since_ms"]
                intervals = [right - left for left, right in zip(board.requests, board.requests[1:])]
                assert len(intervals) == 6
                for measured, expected in zip(intervals, (*delays, delays[-1], delays[-1]), strict=True):
                    assert expected - 0.01 <= measured <= expected + 0.20

    asyncio.run(run())


def test_camera_preview_stops_retries_when_no_viewer_remains(monkeypatch):
    monkeypatch.setattr(camera_relay, "RETRY_SECONDS", (0.35,))

    async def run():
        unavailable = JSONResponse(status_code=500, content={})
        async with run_relay(monkeypatch, lambda *_: unavailable) as (client, board):
            async with client.stream("GET", PREVIEW, headers=BROWSER):
                active = await status_is(client, "camera_unavailable")
                assert active["retrying"] and active["next_retry_ms"] is not None
            await asyncio.sleep(0.50)
            idle = await status_is(client, "camera_unavailable")
            assert not idle["retrying"] and idle["reason"] == "no_subscribers"
            assert idle["next_retry_ms"] is None and len(board.requests) == 1

    asyncio.run(run())


@pytest.mark.parametrize("http_status", [401, 403])
def test_camera_preview_auth_failure_is_terminal(monkeypatch, http_status):
    async def run():
        async with run_relay(monkeypatch, lambda *_: JSONResponse(status_code=http_status, content={})) as (client, board):
            async with client.stream("GET", PREVIEW, headers=BROWSER) as preview:
                assert await preview.aread() == b""
                status = await status_is(client, "camera_unavailable")
                assert status["reason"] == "camera_unauthorized" and not status["retrying"]
                assert status["next_retry_ms"] is None and len(board.requests) == 1

    asyncio.run(run())
