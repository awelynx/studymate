"""The local streaming model used exclusively for spoken replies."""

from collections.abc import AsyncIterator
from contextlib import aclosing
from importlib.resources import files
import json
import re
from typing import Protocol

import httpx

from .model import ModelError

SYSTEM = files(__package__).joinpath("voice_system_prompt.txt").read_text().strip()
PUNCTUATION = re.compile(r"[.!?]+")
ABBREVIATION = re.compile(r"\b(?:Mr|Mrs|Ms|Dr|St|e\.g|i\.e|vs)\.$", re.IGNORECASE)


SPOKEN_WORD = re.compile(r"\d+(?:[.,]\d+)+|[^\W_]+(?:['’][^\W_]+)*")
SUBORDINATOR = r"although|because|even though|if|since|unless|until|when|whereas|while|which"
CLAUSE_CUT = re.compile(
    rf"(?<!\d),|,(?!\d)|[;:]|\s+(?:{SUBORDINATOR})\b"
    r"|\s+(?:and|but|or|so|yet)\s+(?=(?:I|you|he|she|it|we|they|there|this|that)\b)",
    re.IGNORECASE,
)
LEADING_SUBORDINATE = re.compile(rf"^(?:{SUBORDINATOR})\b", re.IGNORECASE)
MAX_SENTENCE_WORDS = 20


def spoken_words(text):
    return SPOKEN_WORD.findall(text)


def limit_spoken_sentence(sentence):
    tokens = list(SPOKEN_WORD.finditer(sentence))
    if len(tokens) <= MAX_SENTENCE_WORDS:
        return sentence

    # An initial dependent clause needs its main clause, so skip its first comma.
    leading_clause = LEADING_SUBORDINATE.match(sentence.lstrip())
    first_comma = sentence.find(",") if leading_clause else -1
    if leading_clause and first_comma == -1:
        return None
    cutoff = tokens[MAX_SENTENCE_WORDS].start()
    for cut in reversed(list(CLAUSE_CUT.finditer(sentence))):
        if not first_comma < cut.start() <= cutoff:
            continue
        prefix = sentence[:cut.start()].strip()
        if spoken_words(prefix):
            return prefix.rstrip(" .!?") + "."
    return None


def take_sentence(buffer, final=False):
    for mark in PUNCTUATION.finditer(buffer):
        end = mark.end()
        prefix = buffer[:end]
        if mark[0] == ".":
            if ABBREVIATION.search(prefix):
                continue
            if mark.start() and buffer[mark.start() - 1].isdigit():
                if (end == len(buffer) and not final) or buffer[end:end + 1].isdigit():
                    continue
        end += len(buffer[end:]) - len(buffer[end:].lstrip('"”’'))
        return buffer[:end].strip(), buffer[end:]
    return (buffer.strip(), "") if final else (None, buffer)


class VoiceModel(Protocol):
    def tokens(self, context: str, question: str) -> AsyncIterator[str]: ...


class OllamaVoice:
    def __init__(self, url, model, *, transport=None):
        self.url, self.model, self.transport = url, model, transport

    async def tokens(self, context, question):
        messages = [{"role": "system", "content": SYSTEM + "\n\n" + context},
                    {"role": "user", "content": question}]
        async with aclosing(self.messages(messages)) as stream:
            async for message in stream:
                if content := message.get("content"):
                    yield content

    async def require_tools(self):
        try:
            async with httpx.AsyncClient(base_url=self.url, timeout=5, trust_env=False, transport=self.transport) as client:
                reply = (await client.post("/api/show", json={"model": self.model})).raise_for_status().json()
                if reply.get("remote_host") or reply.get("remote_model"):
                    raise ModelError("ollama_local_model_required")
                if "tools" not in reply.get("capabilities", ()):
                    raise ModelError("ollama_tools_unsupported")
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            raise ModelError("ollama_unavailable") from None

    async def messages(self, messages, *, tools=None):
        try:
            async with httpx.AsyncClient(base_url=self.url, timeout=30, trust_env=False, transport=self.transport) as client:
                payload = {
                    "model": self.model, "stream": True, "think": False,
                    "options": {"temperature": 0, "num_predict": 96},
                    "messages": messages,
                }
                if tools is not None:
                    payload["tools"] = tools
                async with client.stream("POST", "/api/chat", json=payload) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        if not line:
                            continue
                        item = json.loads(line)
                        if item.get("error"):
                            raise ModelError("ollama_generation_failed")
                        if message := item.get("message"):
                            if not isinstance(message, dict) or not isinstance(message.get("content", ""), str):
                                raise ModelError("invalid_ollama_stream")
                            yield message
                        if item.get("done") is True:
                            return
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            raise ModelError("ollama_unavailable") from None
        raise ModelError("incomplete_ollama_stream")


async def sentences(model: VoiceModel, context, question):
    buffer = ""
    emitted = 0
    async with aclosing(model.tokens(context, question)) as stream:
        async for token in stream:
            buffer += token
            while True:
                sentence, buffer = take_sentence(buffer)
                if not sentence:
                    break
                emitted += 1
                yield sentence
                if emitted == 2:
                    return
    # Text with no terminal punctuation is a complete sentence only when Ollama finishes.
    sentence, _ = take_sentence(buffer, final=True)
    if sentence and emitted < 2:
        yield sentence
    elif not emitted:
        raise ModelError("empty_ollama_reply")


VOICE_MODELS = {"ollama": lambda settings: OllamaVoice(settings.voice_llm_url, settings.voice_llm_model)}
