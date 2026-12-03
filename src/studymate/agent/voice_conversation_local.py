"""Local VAD, speech recognition, Ollama tools, and sentence playback."""

import asyncio
from collections import deque
from contextlib import aclosing
import math

from .board_audio import FRAME_MS, RATE
from .chat import DialogueUnavailable
from .model import ModelError
from .speech_detection import StreamingSilero
from .storage import encode
from .voice_cloud import TOOLS, context_instructions, execute_tool
from .voice_commands import IntentState
from .voice_dialogue import context_for
from .voice_model import OllamaVoice, take_sentence
from .voice_session import ACTION_TOOLS, UNVERIFIED, spoken_action_claims


class LocalConversationEngine:
    def __init__(self, service):
        self.service = service
        self.settings = service.settings
        self.model = OllamaVoice(self.settings.voice_llm_url, self.settings.voice_llm_model)
        self.intent_state = IntentState()

    async def prepare(self):
        voice = self.service.voice
        if not voice.vad or not voice.recognizer:
            raise DialogueUnavailable("voice_input_unavailable")
        await self.service.voice_commands.classifier.prepare()
        try:
            await self.model.require_tools()
        except ModelError as error:
            raise DialogueUnavailable(error.code) from None
        dialogue = self.service.voice_dialogue
        if dialogue.model is not None and dialogue.loader is not None:
            await asyncio.shield(dialogue.loader)
        if not dialogue.synth.ready:
            try:
                await dialogue.ensure_synth()
            except Exception:
                raise DialogueUnavailable(dialogue.synth_unavailable) from None

    def capped(self):
        return False

    async def run(self, conversation, tone_ended):
        if conversation.reason is not None:
            return
        await conversation.echo_guard(tone_ended)
        conversation.listen()
        vad_silence_ms = self.settings.voice_conversation_vad_silence_ms
        detector = self.service.voice.speech_detector(silence_ms=vad_silence_ms)
        preroll_frames = math.ceil(self.settings.voice_conversation_preroll_ms / FRAME_MS)
        preroll = deque(maxlen=preroll_frames)
        endpoint_ms = getattr(detector, "endpoint_ms", vad_silence_ms)
        hangover = vad_silence_ms if isinstance(detector, StreamingSilero) else 0
        tail_bytes = self.settings.voice_conversation_tail_ms * RATE // 1000 * 2
        tail_remaining = 0
        vad_ended_at = None
        capture = bytearray()
        silence = 0
        async with asyncio.TaskGroup() as jobs, aclosing(conversation.frames()) as frames:
            async for frame in frames:
                if frame is None:
                    preroll.clear()
                    continue
                if vad_ended_at is not None:
                    capture.extend(frame[:tail_remaining])
                    tail_remaining -= len(frame)
                    if tail_remaining > 0:
                        continue
                else:
                    speaking = detector.is_speech(frame, RATE)
                    if conversation.phase == "listening":
                        if speaking:
                            conversation.begin_turn()
                            capture.extend(b"".join(preroll))
                            capture.extend(frame)
                        else:
                            preroll.append(frame)
                        continue
                    capture.extend(frame)
                    silence = 0 if speaking else silence + FRAME_MS
                    if silence < endpoint_ms:
                        continue
                    vad_ended_at = conversation.loop.time()
                    tail_remaining = tail_bytes
                    if tail_remaining:
                        continue
                turn = conversation.turn
                conversation.speech_ended(turn, hangover + silence, vad_ended_at=vad_ended_at)
                jobs.create_task(self.reply(conversation, turn, bytes(capture)))
                capture.clear()
                preroll.clear()
                silence, tail_remaining, vad_ended_at = 0, 0, None
                if reset := getattr(detector, "reset", None):
                    reset()

    async def reply(self, conversation, turn, pcm):
        recognize = self.service.voice.recognizer.recognize
        started = conversation.loop.time()
        text = (await asyncio.to_thread(recognize, pcm)).strip()
        conversation.measure(turn, "recognition_elapsed_ms", started)
        conversation.user_final(turn, text)
        if not text:
            if await conversation.complete(turn):
                conversation.listen()
            return

        queue = asyncio.Queue(maxsize=1)
        turn.generation_started = conversation.loop.time()
        async with asyncio.TaskGroup() as jobs:
            jobs.create_task(self.generate(conversation, turn, queue))
            while (sentence := await queue.get()) is not None:
                effect = self.service.voice_effect
                started = conversation.loop.time()
                audio = await self.service.voice_dialogue.synthesize_live(
                    sentence, segmented=True, steps=self.settings.voice_conversation_voicestudio_steps,
                )
                conversation.measure(turn, "first_synthesis_elapsed_ms", started)
                await conversation.play_pcm(turn, sentence, audio, effect=effect)
        if not turn.assistant:
            raise ModelError("empty_ollama_reply")
        played_at = conversation.loop.time()
        await self.service.voice_commands.play_cue(self.intent_state)
        if await conversation.complete(turn):
            await conversation.echo_guard(played_at)
            conversation.listen()

    def history(self, conversation_id):
        rows = self.service.db.execute(
            "SELECT user_message,reply FROM chat_turns WHERE conversation_id=? AND status='completed' "
            "ORDER BY turn_id DESC", (conversation_id,),
        )
        newest_first = []
        remaining = self.settings.voice_conversation_history_max_chars
        for user, reply in rows:
            length = len(user) + len(reply or "")
            if length > remaining:
                break
            remaining -= length
            newest_first.extend(({"role": "assistant", "content": reply or ""}, {"role": "user", "content": user}))
        return list(reversed(newest_first))

    async def generate(self, conversation, turn, queue):
        if reply := await self.service.voice_commands.reply(turn.user, self.intent_state):
            while reply:
                sentence, reply = take_sentence(reply, final=True)
                if sentence:
                    await self.emit_sentence(conversation, turn, queue, sentence)
        else:
            system = context_instructions(self.service.db, include_recent=False) + "\n\n" + context_for(self.service, None)
            if target := self.settings.voice_conversation_first_sentence_words:
                system += f"\nUse at most {target} words in the first sentence. Put the answer first."
            system += "\nOnly the service can change study sessions after explicit commands. The listed tools only read data."
            messages = [{"role": "system", "content": system}, *self.history(conversation.id),
                        {"role": "user", "content": turn.user}]
            await self.generate_with_tools(conversation, turn, queue, messages)
        if turn.assistant:
            conversation.transcripts.add(turn.number, "assistant", "final", turn.assistant)
        await queue.put(None)

    async def generate_with_tools(self, conversation, turn, queue, messages):
        tools = [{"type": "function", "function": {key: value for key, value in tool.items() if key != "type"}}
                 for tool in TOOLS if tool["name"] not in ACTION_TOOLS]
        reported_unverified = False

        async def speak(sentence):
            nonlocal reported_unverified
            if spoken_action_claims(sentence):
                if reported_unverified:
                    return
                reported_unverified = True
                sentence = UNVERIFIED
            await self.emit_sentence(conversation, turn, queue, sentence)

        for tool_round in range(self.settings.max_tool_rounds + 1):
            content, pending = "", ""
            calls = []
            async with aclosing(self.model.messages(messages, tools=tools)) as stream:
                async for message in stream:
                    calls.extend(message.get("tool_calls") or [])
                    token = message.get("content", "")
                    content += token
                    pending += token
                    while True:
                        sentence, pending = take_sentence(pending)
                        if not sentence:
                            break
                        await speak(sentence)
            if sentence := pending.strip():
                await speak(sentence)
            if calls and tool_round == self.settings.max_tool_rounds:
                raise ModelError("tool_loop_limit")
            if calls:
                messages.append({"role": "assistant", "content": content, "tool_calls": calls})
            for call in calls:
                function = call["function"]
                name = function["name"]
                # Reject unsolicited mutations even if the model emits a tool that wasn't offered.
                if name in ACTION_TOOLS:
                    result = {"error": "explicit_study_command_required"}
                else:
                    result = execute_tool(self.service, {"name": name, "arguments": encode(function["arguments"])})
                messages.append({"role": "tool", "tool_name": name, "content": encode(result)})
            if not calls:
                return

    @staticmethod
    async def emit_sentence(conversation, turn, queue, sentence):
        conversation.measure(turn, "first_sentence_elapsed_ms", turn.generation_started)
        delta = " " + sentence if turn.assistant else sentence
        turn.assistant += delta
        conversation.transcripts.add(turn.number, "assistant", "delta", delta, merge=False)
        await queue.put(sentence)
