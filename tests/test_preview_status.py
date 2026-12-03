import asyncio
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Event, Thread
from time import monotonic

import httpx
import pytest

from studymate.agent.http_service import create_app
from studymate.agent.preview_status import status_url
from studymate.agent.service_types import ServiceSettings

NOW = 1_800_000_000_000
UNREACHABLE = {
    "configured": True, "reachable": False, "last_frame_ms": None, "age_ms": None, "stalled": False,
}


def test_perception_preview_status_updates_without_encoding(monkeypatch):
    pytest.importorskip("cv2")
    from perception import local_preview

    clock = [NOW]
    monkeypatch.setattr(local_preview, "time_ns", lambda: clock[0] * 1_000_000)

    def encode(*args):
        pytest.fail("status tracking must not encode an image")

    monkeypatch.setattr(local_preview.cv2, "imencode", encode)
    server = local_preview.LocalPerceptionServer(0, preview=True)
    server.start()
    stream = HTTPConnection(*server.server_address, timeout=2)

    def status():
        with httpx.Client(trust_env=False) as client:
            response = client.get(f"http://{server.authority}/preview/status")
            assert response.headers["Content-Type"] == "application/json"
            return response.raise_for_status().json()

    try:
        assert server.server_address[0] == "127.0.0.1"
        assert status() == {"running": True, "last_frame_ms": None, "clients": 0}
        server.publish_frame(object())
        assert status() == {"running": True, "last_frame_ms": NOW, "clients": 0}
        stream.request("GET", "/preview.mjpg")
        assert stream.getresponse().status == 200
        clock[0] += 500
        server.publish_frame(None)
        assert status() == {"running": True, "last_frame_ms": NOW + 500, "clients": 1}
    finally:
        stream.close()
        server.close()
    assert not server.preview_status()["running"]


@contextmanager
def fake_preview():
    requests = []
    state = {"status": 200, "body": {"running": True, "last_frame_ms": NOW - 500, "clients": 2}, "gate": None}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            gate = state["gate"]
            if gate is not None:
                gate.wait(4)
            body = json.dumps(state["body"]).encode()
            self.send_response(state["status"])
            if 300 <= state["status"] < 400:
                self.send_header("Location", "/redirected")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state, requests
    finally:
        if state["gate"] is not None:
            state["gate"].set()
        server.shutdown()
        server.server_close()
        thread.join()


def dashboard(video_url, clock, **overrides):
    settings = ServiceSettings(
        personal_source="http", environment_source="http", video_preview_url=video_url, **overrides,
    )
    app = create_app(":memory:", settings=settings, force_fake=True, clock=lambda: clock[0])
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def read(client):
    response = await client.get("/dashboard/preview-status")
    assert response.headers["Cache-Control"] == "no-store"
    return response.raise_for_status().json()


def test_dashboard_preview_status_cache_recovers_and_age_keeps_advancing(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    clock = [NOW]
    cache_clock = [100.0]
    monkeypatch.setattr("studymate.agent.preview_status.monotonic", lambda: cache_clock[0])

    async def run():
        with fake_preview() as (url, state, requests):
            async with dashboard(url + "/preview.mjpg?discard=this#also-discarded", clock) as client:
                one, two = await asyncio.gather(read(client), read(client))
                assert one == two == {
                    "configured": True, "reachable": True, "last_frame_ms": NOW - 500,
                    "age_ms": 500, "stalled": False,
                }
                assert requests == ["/preview/status"]

                clock[0] += 2500
                assert (await read(client))["stalled"] is False
                clock[0] += 1
                assert (await read(client))["stalled"] is True
                assert requests == ["/preview/status"]

                cache_clock[0] += 1
                state["body"]["last_frame_ms"] = clock[0]
                assert (await read(client))["age_ms"] == 0
                assert requests == ["/preview/status"] * 2

                cache_clock[0] += 1
                state["body"]["last_frame_ms"] = None
                waiting = await read(client)
                assert waiting == UNREACHABLE | {"reachable": True}
    asyncio.run(run())


def test_dashboard_preview_status_handles_unconfigured_blocked_and_stopped(monkeypatch):
    cache_clock = [100.0]
    monkeypatch.setattr("studymate.agent.preview_status.monotonic", lambda: cache_clock[0])

    async def run():
        async with dashboard(None, [NOW]) as client:
            assert await read(client) == UNREACHABLE | {"configured": False}
        with fake_preview() as (url, state, requests):
            remote = url.replace("127.0.0.1", "example.test")
            async with dashboard(remote, [NOW]) as client:
                assert await read(client) == UNREACHABLE
            assert requests == []

            async with dashboard(url + "/preview.mjpg", [NOW], video_preview_stall_seconds=0.25) as client:
                assert (await read(client))["stalled"] is True
                cache_clock[0] += 1
                state["body"]["running"] = False
                assert await read(client) == UNREACHABLE
                cache_clock[0] += 1
                state["status"] = 302
                assert await read(client) == UNREACHABLE
                assert await read(client) == UNREACHABLE
                assert requests == ["/preview/status"] * 3
    asyncio.run(run())


def test_dashboard_preview_status_times_out_within_one_second():
    async def run():
        with fake_preview() as (url, state, requests):
            state["gate"] = Event()
            async with dashboard(url, [NOW]) as client:
                started = monotonic()
                assert await read(client) == UNREACHABLE
                assert 0.9 <= monotonic() - started < 2.5
                assert await read(client) == UNREACHABLE
            assert requests == ["/preview/status"]
    asyncio.run(run())


def test_preview_status_url_accepts_only_loopback():
    assert status_url("http://localhost:8765/preview.mjpg") == "http://127.0.0.1:8765/preview/status"
    assert status_url("http://[::1]:8765/preview.mjpg") == "http://[::1]:8765/preview/status"
    assert all(status_url(url) is None for url in (
        "http://0.0.0.0:8765/preview.mjpg", "http://localhost.example.test:8765/",
        "http://127.0.0.1@example.test/", "http://user@127.0.0.1/",
        "http://127.0.0.1:bad/", "http://[::1%lo0]:8765/", "file://127.0.0.1/",
    ))
