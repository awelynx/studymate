"""The camera board's authenticated, single-listener PCM stream."""

import asyncio
from array import array
from collections import deque
import math
import sys
from urllib.parse import urlsplit, urlunsplit

import httpx

from .devices import TIMEOUT_SECONDS

RATE = 16_000
FRAME_MS = 30
FRAME_BYTES = RATE * 2 * FRAME_MS // 1000
WAKE_QUEUE_FRAMES = 10
GAIN_WINDOW_FRAMES = 1000 // FRAME_MS
GAIN_TARGET_RMS = 32768 * 10 ** (-20 / 20)
MAX_GAIN = 10 ** (30 / 20)
NOISE_POWER_RATIO = 10 ** (6 / 10)
DC_FILTER = math.exp(-2 * math.pi * 70 / RATE)


class BoardMicError(OSError):
    pass


class BoardGain:
    """Remove board DC offset and normalize only candidate speech frames."""

    def __init__(self, vad):
        self.vad = vad
        self.powers = deque(maxlen=GAIN_WINDOW_FRAMES)
        self.previous_sample = None
        self.previous_filtered = 0.0

    def process(self, frame):
        samples = array("h", frame)
        if sys.byteorder != "little":
            samples.byteswap()
        previous = self.previous_sample if self.previous_sample is not None else samples[0]
        filtered = self.previous_filtered
        power = 0.0
        for index, sample in enumerate(samples):
            filtered = DC_FILTER * (filtered + sample - previous)
            previous = sample
            samples[index] = max(-32768, min(32767, round(filtered)))
            power += filtered * filtered
        self.previous_sample, self.previous_filtered = previous, filtered
        power /= len(samples)
        self.powers.append(power)
        noise = sorted(self.powers)[(len(self.powers) - 1) // 5]
        if sys.byteorder != "little":
            samples.byteswap()
        centered = samples.tobytes()
        possible_speech = self.vad.is_speech(centered, RATE) or power > NOISE_POWER_RATIO * max(1, noise)
        if not possible_speech:
            return centered
        rms = math.sqrt(sum(self.powers) / len(self.powers))
        gain = min(MAX_GAIN, GAIN_TARGET_RMS / max(1, rms))
        if sys.byteorder != "little":
            samples.byteswap()
        for index, sample in enumerate(samples):
            samples[index] = max(-32768, min(32767, round(sample * gain)))
        if sys.byteorder != "little":
            samples.byteswap()
        return samples.tobytes()


class BufferedAudio:
    """Keep one microphone connection and a bounded, in-memory pre-roll."""

    input_error = OSError
    FRAMES_OF_HISTORY = 20

    def __init__(self):
        self.task = None
        self.subscriber = None
        self.persistent = self.closed = False
        self.history = deque(maxlen=self.FRAMES_OF_HISTORY)
        self.last_frame_at = None

    def set_persistent(self, enabled):
        self.persistent = enabled
        if enabled:
            self.start()
        elif self.subscriber is None and self.task is not None:
            self.task.cancel()

    def start(self):
        if not self.closed and (self.task is None or self.task.done()):
            self.task = asyncio.create_task(self.pump())
            self.task.add_done_callback(self.finished)

    def finished(self, task):
        if self.task is task:
            self.task = None
            if self.persistent and task.cancelled():
                self.start()

    async def close(self):
        self.closed = True
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.history.clear()
        self.last_frame_at = None

    def wake_frames(self):
        return self.frames(queue_limit=WAKE_QUEUE_FRAMES)

    async def frames(self, *, queue_limit=200):
        if self.closed:
            raise self.input_error("board_mic_offline")
        if self.subscriber is not None:
            raise self.input_error("board_mic_busy")
        queue = asyncio.Queue(maxsize=queue_limit)
        self.subscriber = queue
        try:
            if self.task is not None and self.task.cancelling():
                await asyncio.gather(self.task, return_exceptions=True)
            self.start()
            while True:
                item = await queue.get()
                if isinstance(item, OSError):
                    raise item
                yield item
        finally:
            self.subscriber = None
            if not self.persistent and self.task is not None:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)

    def pre_roll(self):
        now = asyncio.get_running_loop().time()
        if self.last_frame_at is None or now - self.last_frame_at > 0.15:
            return ()
        return tuple(self.history)

    def publish(self, item):
        if isinstance(item, OSError):
            self.history.clear()
            self.last_frame_at = None
        else:
            self.history.append(item)
            self.last_frame_at = asyncio.get_running_loop().time()
        queue = self.subscriber
        if queue is None:
            return
        if isinstance(item, OSError):
            while not queue.empty():
                queue.get_nowait()
        elif queue.full():
            queue.get_nowait()
        queue.put_nowait(item)


class BoardAudio(BufferedAudio):
    input_error = BoardMicError

    def __init__(self, service):
        super().__init__()
        self.service = service
        self.connected = False
        self.error = None

    async def pump(self):
        while not self.closed:
            try:
                await self.stream()
                raise BoardMicError("board_mic_offline")
            except (OSError, httpx.HTTPError, TimeoutError, ValueError) as error:
                self.error = str(error) if isinstance(error, BoardMicError) else "board_mic_offline"
                self.publish(BoardMicError(self.error))
            finally:
                self.connected = False
            if not self.persistent:
                return
            await asyncio.sleep(TIMEOUT_SECONDS)

    async def endpoint(self, client):
        devices = self.service.devices
        camera = devices.camera
        if not camera.url:
            raise BoardMicError("board_mic_offline")
        if not camera.report or camera.report.audio_port is None:
            await devices.read(client, camera, "status")
        if not camera.report or camera.report.audio_port is None:
            raise BoardMicError("board_mic_offline")
        address = urlsplit(camera.url)
        host = "[" + address.hostname + "]" if ":" in address.hostname else address.hostname
        return urlunsplit((address.scheme, f"{host}:{camera.report.audio_port}", "/audio", "", ""))

    async def stream(self):
        token = self.service.settings.main_action_token
        if not token:
            raise BoardMicError("board_mic_unauthorized")
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS, trust_env=False, follow_redirects=False) as client:
            url = await self.endpoint(client)
            async with client.stream("GET", url, headers={"X-StudyMate-Token": token.get_secret_value()}) as response:
                if response.status_code == 401:
                    raise BoardMicError("board_mic_unauthorized")
                if response.status_code == 503:
                    await response.aread()
                    detail = response.json()
                    if isinstance(detail, dict) and detail.get("error") == "busy":
                        raise BoardMicError("board_mic_busy")
                response.raise_for_status()
                if (response.headers.get("X-Audio-Format"), response.headers.get("X-Audio-Sample-Rate"),
                        response.headers.get("X-Audio-Channels")) != ("pcm_s16le", str(RATE), "1"):
                    raise BoardMicError("board_mic_offline")
                self.connected = True
                self.error = None
                pending = bytearray()
                gain = None
                if self.service.settings.voice_board_agc:
                    import webrtcvad

                    gain = BoardGain(webrtcvad.Vad(2))
                async for data in response.aiter_bytes():
                    pending.extend(data)
                    complete = len(pending) // FRAME_BYTES * FRAME_BYTES
                    for start in range(0, complete, FRAME_BYTES):
                        frame = bytes(pending[start:start + FRAME_BYTES])
                        if gain is not None:
                            frame = gain.process(frame)
                        self.publish(frame)
                    del pending[:complete]
