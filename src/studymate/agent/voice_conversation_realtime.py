"""OpenAI Realtime engine for continuous voice conversation."""

import asyncio
from base64 import b64decode
from contextlib import aclosing, suppress
from struct import iter_unpack, pack

from .board_audio import RATE as INPUT_RATE
from .chat import DialogueUnavailable
from .storage import encode
from .voice_cloud import TOOLS, CloudDialogue, context_instructions, execute_tool
from .voice_commands import IntentState
from .voice_model import take_sentence
from .voice_session import ACTION_TOOLS
from .voice_realtime import (
    CONNECT_SECONDS, PRICES, RATE, TRANSCRIPTION_RATE_PER_MINUTE, RealtimeError,
    realtime_socket, require_key, resample, response_cost,
)


class MicResampler:
    """Convert 16 kHz mono PCM to 24 kHz using linear interpolation across frames."""

    previous = None

    def convert(self, frame):
        samples = iter_unpack("<h", frame)
        output = []
        previous = self.previous
        for (first,), (second,) in zip(samples, samples, strict=True):
            if previous is None:
                previous = first
            output.extend(((previous + 2 * first) // 3, (2 * first + second) // 3, second))
            previous = second
        self.previous = previous
        return pack(f"<{len(output)}h", *output)


class RealtimeConversationEngine:
    def __init__(self, service):
        self.service = service
        self.store = service.store
        self.settings = service.settings
        self.cloud = service.voice_dialogue.cloud or CloudDialogue(service.voice_dialogue)
        self.voice = service.voice_profiles.realtime_voice
        self.intent_state = IntentState()

    async def prepare(self):
        try:
            self.key = require_key()
        except RealtimeError as error:
            raise DialogueUnavailable(str(error)) from None
        if self.cloud.model not in PRICES:
            raise DialogueUnavailable("openai_model_price_unknown")
        if self.capped():
            raise DialogueUnavailable("cloud_cap_reached")
        await self.service.voice_commands.classifier.prepare()
        self.local_intents = self.service.voice_commands.classifier.neighbors is not None

    def capped(self):
        return self.cloud.capped()

    async def run(self, conversation, tone_ended):
        self.conversation = conversation
        if conversation.reason is not None:
            return
        async with realtime_socket(self.cloud.model, self.key) as connection:
            try:
                async with asyncio.timeout(CONNECT_SECONDS):
                    tools = [t for t in TOOLS if not self.local_intents or t["name"] not in ACTION_TOOLS]
                    await connection.configure(
                        self.voice, context_instructions(self.service.db), tools,
                        turn_detection={"type": "server_vad", "threshold": self.settings.voice_vad_threshold,
                                        "silence_duration_ms": self.settings.voice_vad_min_silence_ms,
                                        "create_response": False, "interrupt_response": False},
                    )
                await conversation.echo_guard(tone_ended)
                if conversation.reason is not None:
                    return
                conversation.listen()
                async with asyncio.TaskGroup() as jobs:
                    jobs.create_task(self.capture(connection))
                    await self.receive(connection, jobs)
            except asyncio.CancelledError:
                if conversation.reason is None:
                    raise

    async def capture(self, connection):
        converter = MicResampler()
        async with aclosing(self.conversation.frames()) as frames:
            async for frame in frames:
                if frame is None:
                    converter.previous = None
                else:
                    await connection.append_audio(converter.convert(frame))

    async def receive(self, connection, jobs):
        try:
            while True:
                event = await connection.receive()
                await self.handle(connection, event, jobs)
        except asyncio.CancelledError:
            if self.conversation.turn and self.conversation.turn.pending_response:
                await self.cancel_response(connection)
            raise

    async def handle(self, connection, event, jobs):
        kind = event["type"]
        if kind == "input_audio_buffer.speech_started" and self.conversation.phase == "listening":
            self.conversation.begin_turn(item_id=event["item_id"], audio_start_ms=event.get("audio_start_ms"))
            return
        turn = self.conversation.turn
        if turn is None:
            return
        if kind == "input_audio_buffer.speech_stopped" and event["item_id"] == turn.item_id:
            self.conversation.speech_ended(turn, self.settings.voice_vad_min_silence_ms)
            if turn.audio_start_ms is not None and "audio_end_ms" in event:
                self.charge_input(turn, max(0, event["audio_end_ms"] - turn.audio_start_ms) / 1000)
        elif kind == "input_audio_buffer.committed" and event["item_id"] == turn.item_id:
            if not self.conversation.reason:
                turn.committed = True
                if self.local_intents:
                    await self.route_reply(connection, turn, jobs)
                else:
                    await self.request_response(connection, turn)
        elif self.input_transcript(turn, event):
            if turn.transcribed and not self.conversation.reason and turn.played_at is not None:
                jobs.create_task(self.next_turn(connection, turn))
            elif self.local_intents and not self.conversation.reason:
                await self.route_reply(connection, turn, jobs)
        elif kind == "response.output_audio.delta":
            turn.audio.extend(b64decode(event["delta"], validate=True))
        elif kind == "response.output_audio_transcript.delta":
            turn.response_text += event["delta"]
            self.conversation.transcripts.add(turn.number, "assistant", "delta", event["delta"])
            sentence, _ = take_sentence(turn.response_text)
            if sentence:
                self.conversation.measure(turn, "first_sentence_elapsed_ms", turn.generation_started)
        elif kind == "response.output_audio_transcript.done":
            turn.response_text = event["transcript"]
            if turn.response_text:
                self.conversation.measure(turn, "first_sentence_elapsed_ms", turn.generation_started)
        elif kind == "response.done":
            await self.response_done(connection, turn, event["response"], jobs)

    async def route_reply(self, connection, turn, jobs):
        if not (turn.committed and turn.transcribed) or turn.routed:
            return
        turn.routed = True
        reply = await self.service.voice_commands.reply(turn.user, self.intent_state)
        if reply:
            jobs.create_task(self.play_intent(connection, turn, reply))
        else:
            await self.request_response(connection, turn)

    async def play_intent(self, connection, turn, reply):
        pending = reply
        while pending:
            sentence, pending = take_sentence(pending, final=True)
            delta = " " + sentence if turn.assistant else sentence
            turn.assistant += delta
            self.conversation.transcripts.add(turn.number, "assistant", "delta", delta, merge=False)
            effect = self.service.voice_effect
            started = self.conversation.loop.time()
            pcm = await self.service.voice_dialogue.synthesize(sentence)
            self.conversation.measure(turn, "first_synthesis_elapsed_ms", started)
            await self.conversation.play_pcm(turn, sentence, pcm, effect=effect)
        turn.played_at = self.conversation.loop.time()
        self.conversation.transcripts.add(turn.number, "assistant", "final", turn.assistant)
        await connection.send("conversation.item.create", item={"type": "message", "role": "assistant",
                              "content": [{"type": "output_text", "text": reply}]})
        await self.service.voice_commands.play_cue(self.intent_state)
        await self.next_turn(connection, turn)

    async def request_response(self, connection, turn):
        if turn.generation_started is None:
            turn.generation_started = self.conversation.loop.time()
        turn.pending_response = True
        turn.effect = self.service.voice_effect
        await connection.send("response.create")

    async def response_done(self, connection, turn, response, jobs):
        turn.pending_response = False
        self.charge_response(response)
        if turn.response_text:
            turn.assistant += turn.response_text
            turn.response_text = ""
        requested = [item for item in response["output"] if item["type"] == "function_call"]
        if response["status"] == "completed" and not requested:
            self.conversation.transcripts.add(turn.number, "assistant", "final", turn.assistant)
        if self.conversation.reason is not None:
            return
        if response["status"] != "completed":
            raise RealtimeError("openai_realtime_response_incomplete")
        if requested:
            if turn.tool_rounds >= self.settings.max_tool_rounds:
                raise RealtimeError("tool_loop_limit")
            turn.tool_rounds += 1
            for call in requested:
                call_id = call["call_id"]
                if call_id not in turn.calls:
                    turn.calls[call_id] = ({"error": "explicit_study_command_required"}
                                           if self.local_intents and call["name"] in ACTION_TOOLS else execute_tool(self.service, call))
                    await connection.send("conversation.item.create", item={
                        "type": "function_call_output", "call_id": call_id, "output": encode(turn.calls[call_id]),
                    })
            await self.request_response(connection, turn)
        else:
            if not turn.audio:
                raise RealtimeError("openai_realtime_empty_audio")
            jobs.create_task(self.play_reply(connection, turn))

    def input_transcript(self, turn, event):
        if event.get("item_id") != turn.item_id:
            return False
        kind = event["type"]
        if kind == "conversation.item.input_audio_transcription.delta":
            turn.user += event["delta"]
            self.conversation.transcripts.add(turn.number, "user", "partial", turn.user)
        elif kind == "conversation.item.input_audio_transcription.completed":
            usage = event.get("usage") or {}
            if usage.get("type") == "duration":
                self.charge_input(turn, usage["seconds"])
            self.conversation.measure(turn, "recognition_elapsed_ms", turn.endpoint_at)
            self.conversation.user_final(turn, event["transcript"])
        elif kind == "conversation.item.input_audio_transcription.failed":
            self.conversation.end("error")
        else:
            return False
        return True

    async def cancel_response(self, connection):
        # Meter any terminal usage already earned by the interrupted response.
        with suppress(Exception):
            async with asyncio.timeout(1):
                await connection.send("response.cancel")
                while True:
                    event = await connection.receive()
                    if event["type"] == "response.done":
                        self.charge_response(event["response"])
                        return
                    self.input_transcript(self.conversation.turn, event)

    def charge_input(self, turn, seconds):
        self.charge("transcription:" + turn.item_id, seconds * TRANSCRIPTION_RATE_PER_MINUTE / 60)

    def charge_response(self, response):
        if usage := response.get("usage"):
            self.charge(response["id"], response_cost(self.cloud.model, usage))

    def charge(self, item_id, usd):
        with self.store.transaction():
            self.store.voice_cloud_cost(self.conversation.id, item_id, self.cloud.day(), usd)
            self.service.db.execute(
                "UPDATE voice_conversations SET cost_usd_estimate=(SELECT ROUND(SUM(estimated_usd),10) "
                "FROM voice_cloud_costs WHERE voice_turn_id=?) WHERE conversation_id=?", (self.conversation.id, self.conversation.id),
            )
        if self.cloud.capped():
            self.conversation.end("cost_cap")

    async def play_reply(self, connection, turn):
        pcm = await resample(bytes(turn.audio), RATE, INPUT_RATE, 2)
        turn.audio.clear()
        await self.conversation.play_pcm(turn, turn.assistant, pcm, effect=turn.effect)
        turn.played_at = self.conversation.loop.time()
        if turn.transcribed and self.conversation.reason is None:
            await self.next_turn(connection, turn)

    async def next_turn(self, connection, turn):
        if await self.conversation.complete(turn):
            await self.conversation.echo_guard(turn.played_at)
            await connection.send("input_audio_buffer.clear")
            self.conversation.listen()
