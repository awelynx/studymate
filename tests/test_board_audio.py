import asyncio
from contextlib import aclosing, asynccontextmanager
import math
import struct
from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from studymate.agent.board_audio import BoardAudio, BoardGain, BoardMicError, FRAME_BYTES, MAX_GAIN, RATE


@asynccontextmanager
async def microphone(status=200, *, gain=False):
    requests = asyncio.Queue()
    writers = set()

    async def handler(reader, writer):
        writers.add(writer)
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            assert head.splitlines()[0] == b"GET /audio HTTP/1.1"
            assert b"x-studymate-token: test-token" in head.lower()
            if status == 503:
                writer.write(b"HTTP/1.1 503 Service Unavailable\r\n"
                             b"Content-Type: application/json\r\nContent-Length: 16\r\n\r\n"
                             b'{"error":"busy"}')
                await writer.drain()
                return
            writer.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n"
                         b"X-Audio-Format: pcm_s16le\r\nX-Audio-Sample-Rate: 16000\r\nX-Audio-Channels: 1\r\n\r\n")
            await writer.drain()
            await requests.put(writer)
            await reader.read()
        finally:
            writers.discard(writer)
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        camera = SimpleNamespace(url="http://127.0.0.1:80", report=SimpleNamespace(audio_port=port))
        service = SimpleNamespace(devices=SimpleNamespace(camera=camera),
                                  settings=SimpleNamespace(main_action_token=SecretStr("test-token"), voice_board_agc=gain))
        source = BoardAudio(service)
        try:
            yield source, requests
        finally:
            await source.close()
            for writer in list(writers):
                writer.close()
                await writer.wait_closed()


async def send(writer, data):
    writer.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
    await writer.drain()


def tone(amplitude, *, dc=400):
    samples = [dc + round(amplitude * math.sin(2 * math.pi * 800 * i / RATE)) for i in range(FRAME_BYTES // 2)]
    return struct.pack(f"<{len(samples)}h", *samples)


def rms(pcm):
    samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
    return math.sqrt(sum(value * value for value in samples) / len(samples))


def test_board_gain_removes_dc_preserves_floor_and_limits_weak_speech_boost():
    gain = BoardGain(SimpleNamespace(is_speech=lambda *_: False))
    assert gain.process(tone(0)) == bytes(FRAME_BYTES)
    quiet = tone(10)
    for _ in range(35):
        processed = gain.process(quiet)
    quiet_rms = rms(processed)
    assert 6 < quiet_rms < 8
    loud = rms(gain.process(tone(40)))
    assert quiet_rms * 4 * (MAX_GAIN - 2) < loud <= rms(tone(40, dc=0)) * MAX_GAIN


def test_board_gain_can_follow_vad_at_steady_speech_level():
    gain = BoardGain(SimpleNamespace(is_speech=lambda *_: True))
    for _ in range(35):
        processed = gain.process(tone(1000))
    assert rms(processed) == pytest.approx(3276.8, rel=.01)


def test_board_mic_can_condition_pcm_at_the_stream_boundary():
    pytest.importorskip("webrtcvad")

    async def run():
        async with microphone(gain=True) as (source, requests):
            async with aclosing(source.frames()) as frames:
                receiving = asyncio.create_task(anext(frames))
                writer = await asyncio.wait_for(requests.get(), 1)
                await send(writer, tone(0))
                assert await asyncio.wait_for(receiving, 1) == bytes(FRAME_BYTES)

    asyncio.run(run())


def test_board_mic_frames_open_and_close_with_window():
    async def run():
        async with microphone() as (source, requests):
            assert source.task is None
            async with aclosing(source.frames()) as frames:
                receiving = asyncio.create_task(anext(frames))
                writer = await asyncio.wait_for(requests.get(), 1)
                await send(writer, b"a" * 347)
                await send(writer, b"b" * (FRAME_BYTES - 347))
                assert await asyncio.wait_for(receiving, 1) == b"a" * 347 + b"b" * (FRAME_BYTES - 347)
                assert source.connected
            assert not source.connected and source.task is None

    asyncio.run(run())


def test_board_mic_wake_reuses_connection_and_idle_audio_is_separate_from_subscribers():
    async def run():
        async with microphone() as (source, requests):
            source.set_persistent(True)
            writer = await asyncio.wait_for(requests.get(), 1)
            await send(writer, b"x" * FRAME_BYTES)
            await asyncio.sleep(0.02)
            assert source.pre_roll() == (b"x" * FRAME_BYTES,)
            for value in (b"a", b"b"):
                async with aclosing(source.wake_frames()) as frames:
                    read = asyncio.create_task(anext(frames))
                    await asyncio.sleep(0)
                    await send(writer, value * FRAME_BYTES)
                    assert await asyncio.wait_for(read, 1) == value * FRAME_BYTES
                    async with aclosing(source.frames()) as simultaneous:
                        with pytest.raises(BoardMicError, match="board_mic_busy"):
                            await anext(simultaneous)
                assert source.connected and requests.empty()
            assert source.pre_roll() == tuple(value * FRAME_BYTES for value in (b"x", b"a", b"b"))
            task = source.task
            source.set_persistent(False)
            await asyncio.gather(task, return_exceptions=True)
            assert not source.connected and source.task is None
            await source.close()
            assert not source.pre_roll()

    asyncio.run(run())


def test_board_mic_busy_offline_and_auth_do_not_switch_audio_source():
    async def run():
        async with microphone(503) as (source, _):
            cases = (("board_mic_busy", {}), ("board_mic_offline", {"camera": None}),
                     ("board_mic_unauthorized", {"token": None}))
            for code, changes in cases:
                if "camera" in changes:
                    source.service.devices.camera.url = None
                if "token" in changes:
                    source.service.settings.main_action_token = None
                async with aclosing(source.frames()) as frames:
                    with pytest.raises(BoardMicError, match=code):
                        await asyncio.wait_for(anext(frames), 1)
                assert source.error == code and not source.connected

    asyncio.run(run())
