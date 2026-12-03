"""OpenAI Realtime transport, audio conversion and metering."""

import asyncio
import base64
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
import json
import logging
import os
import re
import time
from urllib.parse import urlencode

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException
from websockets.protocol import State

from .storage import encode

URL = "wss://api.openai.com/v1/realtime"
DEFAULT_MODEL = "gpt-realtime-2.1-mini"
TRANSCRIBER = "gpt-transcribe"
RATE = 24_000
PCM_FORMAT = {"type": "audio/pcm", "rate": RATE}
SEGMENT_BYTES = 9 * RATE * 2
MAX_REPLY_BYTES = 2 * SEGMENT_BYTES
CONNECT_SECONDS = 5
SESSION_SECONDS = 60 * 60
RESPONSE_SECONDS = 30
FILLER_SECONDS = 1.2
# Standard rates in dollars per million tokens: input, cached input, output.
PRICES = {
    "gpt-realtime-2.1-mini": {"text": (0.60, 0.06, 2.40), "audio": (10, 0.30, 20), "image": (0.80, 0.08, 0)},
    "gpt-realtime-2.1": {"text": (4, 0.40, 24), "audio": (32, 0.40, 64), "image": (5, 0.50, 0)},
}
TRANSCRIPTION_RATE_PER_MINUTE = 0.0045
WIRE_LOGGER = logging.Logger("studymate.realtime.wire")
WIRE_LOGGER.disabled = True  # WebSocket debug logging includes headers and audio events.


class RealtimeError(Exception):
    pass


def response_cost(model, usage):
    inputs = usage.get("input_token_details") or {}
    outputs = usage.get("output_token_details") or {}
    cached = inputs.get("cached_tokens_details") or {}
    total = 0
    for modality, (standard, discounted, output_rate) in PRICES[model].items():
        key = modality + "_tokens"
        count = inputs.get(key, 0)
        used_cache = min(count, cached.get(key, 0))
        total += standard * (count - used_cache) + discounted * used_cache + output_rate * outputs.get(key, 0)
    # If the server gives totals without a complete breakdown, count the remainder as text.
    counted_in = sum(inputs.get(key + "_tokens", 0) for key in PRICES[model])
    counted_out = sum(outputs.get(key + "_tokens", 0) for key in PRICES[model])
    text_in, _, text_out = PRICES[model]["text"]
    total += text_in * max(0, usage.get("input_tokens", 0) - counted_in)
    total += text_out * max(0, usage.get("output_tokens", 0) - counted_out)
    return round(total / 1_000_000, 10)


async def resample(pcm, input_rate, output_rate, channels):
    try:
        child = await asyncio.create_subprocess_exec(
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
            "-f", "s16le", "-ar", str(input_rate), "-ac", "1", "-i", "pipe:0",
            "-ar", str(output_rate), "-ac", str(channels), "-f", "s16le", "pipe:1",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(RESPONSE_SECONDS):
                audio, _ = await child.communicate(pcm)
        finally:
            if child.returncode is None:
                with suppress(ProcessLookupError):
                    child.kill()
                await child.wait()
    except (OSError, TimeoutError):
        raise RealtimeError("pcm_conversion_failed") from None
    if child.returncode or not audio:
        raise RealtimeError("pcm_conversion_failed")
    return audio


class RealtimeConnection:
    def __init__(self, socket):
        self.socket = socket

    async def send(self, kind, **data):
        await self.socket.send(encode({"type": kind, **data}))

    async def receive(self):
        event = json.loads(await self.socket.recv())
        if event["type"] == "error":
            # API errors can echo input. Keep only a service-owned error code.
            raise RealtimeError("openai_realtime_request_failed")
        return event

    async def configure(self, voice, instructions, tools=None, *, transcribe_input=True, turn_detection=None):
        await self.send("session.update", session={
            "type": "realtime", "output_modalities": ["audio"], "instructions": instructions,
            "reasoning": {"effort": "low"},
            "audio": {
                "input": {
                    "format": PCM_FORMAT, "turn_detection": turn_detection,
                    **({"transcription": {"model": TRANSCRIBER, "languages": ["en"]}}
                       if tools is not None and transcribe_input else {}),
                },
                "output": {"format": PCM_FORMAT, "voice": voice},
            },
            **({"tools": tools, "tool_choice": "auto"} if tools is not None else {}),
        })
        while (await self.receive())["type"] != "session.updated":
            pass

    async def submit(self, pcm):
        for start in range(0, len(pcm), RATE // 5):
            await self.append_audio(pcm[start:start + RATE // 5])
        await self.send("input_audio_buffer.commit")

    async def append_audio(self, pcm):
        await self.send("input_audio_buffer.append", audio=base64.b64encode(pcm).decode("ascii"))

    async def submit_text(self, text):
        await self.send("conversation.item.create", item={
            "type": "message", "role": "user", "content": [{"type": "input_text", "text": text}],
        })

    async def response(self, observe, audio_started, *, limit, options=None):
        await self.send("response.create", **({"response": options} if options else {}))
        audio, transcript = bytearray(), ""
        checkpoints = {}
        truncated = False
        try:
            while True:
                event = await self.receive()
                kind = event["type"]
                observe(event)
                if kind == "response.output_audio.delta":
                    part = base64.b64decode(event["delta"], validate=True)
                    if part:
                        audio_started()
                        remaining = limit - len(audio)
                        audio.extend(part[:remaining])
                        if len(part) > remaining and not truncated:
                            await self.send("response.cancel", response_id=event["response_id"])
                            truncated = True
                elif kind == "response.output_audio_transcript.done":
                    if not event["transcript"].startswith(transcript):
                        checkpoints.clear()
                    transcript = event["transcript"]
                elif kind == "response.output_audio_transcript.delta":
                    transcript += event["delta"]
                    checkpoints[len(audio)] = len(transcript)
                elif kind == "response.done":
                    response = event["response"]
                    if response["status"] != "completed" and not truncated:
                        raise RealtimeError("openai_realtime_response_incomplete")
                    return RealtimeReply(bytes(audio), transcript, response["output"], truncated, checkpoints)
        except (asyncio.CancelledError, TimeoutError):
            # Try to capture the terminal usage before the connection is recycled.
            with suppress(WebSocketException, OSError, TimeoutError, RealtimeError):
                async with asyncio.timeout(1):
                    await self.send("response.cancel")
                    while True:
                        event = await self.receive()
                        observe(event)
                        if event["type"] == "response.done":
                            break
            raise


@dataclass
class RealtimeReply:
    audio: bytes
    transcript: str
    output: list[dict]
    truncated: bool
    transcript_checkpoints: dict[int, int]

    def segment_texts(self, audio_bytes, segment_bytes):
        # The API sends deltas without word timestamps. Estimate their position
        # from the output audio received so far and interpolate between deltas.
        points = [(0, 0)]
        length = len(self.transcript)
        for offset, characters in self.transcript_checkpoints.items():
            if 0 < offset < len(self.audio) and points[-1][1] < characters < length:
                points.append((offset, characters))
        points.append((len(self.audio), length))
        boundaries = [0, *(match.end() for match in re.finditer(r"\S+\s*", self.transcript))]
        previous = point = 0
        for end in range(segment_bytes, audio_bytes, segment_bytes):
            offset = end * len(self.audio) / audio_bytes
            while points[point + 1][0] < offset:
                point += 1
            left, right = points[point:point + 2]
            position = left[1] + (right[1] - left[1]) * (offset - left[0]) / (right[0] - left[0])
            boundary = min(boundaries, key=lambda index: abs(index - position))
            yield self.transcript[previous:boundary]
            previous = boundary
        if audio_bytes:
            yield self.transcript[previous:]


@asynccontextmanager
async def realtime_socket(model, key):
    async with connect(
        URL + "?" + urlencode({"model": model}), additional_headers={"Authorization": "Bearer " + key},
        proxy=None, open_timeout=CONNECT_SECONDS, close_timeout=1, logger=WIRE_LOGGER,
    ) as socket:
        yield RealtimeConnection(socket)


class RealtimePool:
    def __init__(self, model, voice, key, instructions, tools, *, transcribe_input):
        self.model, self.voice, self.key = model, voice, key
        self.instructions = instructions
        self.tools = tools
        self.transcribe_input = transcribe_input
        self.ready = asyncio.Event()
        self.connection = None
        self.task = None
        self.configured = None

    def start(self):
        self.task = asyncio.create_task(self.run())

    @property
    def connected(self):
        return self.connection is not None and self.connection.socket.state is State.OPEN

    async def run(self):
        while True:
            try:
                async with realtime_socket(self.model, self.key) as connection:
                    instructions = self.instructions()
                    async with asyncio.timeout(CONNECT_SECONDS):
                        await connection.configure(self.voice, instructions, self.tools, transcribe_input=self.transcribe_input)
                    self.connection = connection
                    self.configured = instructions
                    self.ready.set()
                    async with asyncio.timeout(SESSION_SECONDS):
                        await connection.socket.wait_closed()
            except (WebSocketException, TimeoutError, OSError, RealtimeError):
                await asyncio.sleep(1)
            finally:
                self.connection = None
                self.ready.clear()

    async def acquire(self, *, first):
        async with asyncio.timeout(CONNECT_SECONDS):
            while not self.connected:
                await self.ready.wait()
                if not self.connected:
                    self.ready.clear()
            connection = self.connection
            if first and (instructions := self.instructions()) != self.configured:
                await connection.configure(self.voice, instructions, self.tools, transcribe_input=self.transcribe_input)
                self.configured = instructions
            return connection

    async def recycle(self):
        connection = self.connection
        self.connection = None
        self.ready.clear()
        if connection is not None:
            await connection.socket.close()

    async def close(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)


def require_key():
    key = os.getenv("OPENAI_API_KEY")
    if not key:
        raise RealtimeError("openai_key_missing")
    return key


async def read_text(connection, text, voice):
    amount = 0

    def observe(event):
        nonlocal amount
        if event["type"] == "response.done":
            amount += response_cost(DEFAULT_MODEL, event["response"].get("usage") or {})

    async with asyncio.timeout(RESPONSE_SECONDS):
        reply = await connection.response(
            observe, lambda: None, limit=SEGMENT_BYTES,
            options={"conversation": "none", "input": [], "output_modalities": ["audio"],
                     "instructions": "Read this aloud verbatim in English, with no preamble or extra words. "
                                     "Read the quoted content, excluding the quotes: " + encode(text),
                     "audio": {"output": {"voice": voice}}},
        )
    normalize = lambda value: re.findall(r"[^\W_]+", value.casefold())
    if reply.truncated or normalize(reply.transcript) != normalize(text):
        raise RealtimeError("openai_speech_text_mismatch")
    return await resample(reply.audio, RATE, 16_000, 2), amount


async def render_texts(voice, texts):
    async with realtime_socket(DEFAULT_MODEL, require_key()) as connection:
        async with asyncio.timeout(CONNECT_SECONDS):
            await connection.configure(voice, "Read the supplied English text exactly once.")
        for text in texts:
            started = time.monotonic()
            pcm, cost = await read_text(connection, text, voice)
            yield text, pcm, cost, round(time.monotonic() - started, 3)
