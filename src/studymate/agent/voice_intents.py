"""Local nearest-neighbor voice intents and extraction from the original transcript."""

import asyncio
from functools import cache
from importlib.resources import files
import json
from pathlib import Path
import re

import httpx


EXAMPLES = json.loads(files(__package__).joinpath("voice_intent_examples.json").read_text())
INTENTS = tuple(EXAMPLES)
SMALL = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
TENS = "zero ten twenty thirty forty fifty sixty seventy eighty ninety".split()
VALUES = {word: i for i, word in enumerate(SMALL)} | {word: i * 10 for i, word in enumerate(TENS[2:], 2)}
NUMBER_WORD = r"\d+(?:\.\d+)?|" + "|".join(VALUES) + "|a|an|hundred|thousand|and"
NUMBER = rf"(?:{NUMBER_WORD})(?:[ -]+(?:{NUMBER_WORD}))*"
DURATION = re.compile(rf"\b(?P<number>{NUMBER}|half(?:[ -]+(?:an?|one))?|a quarter of an?)"
                      r"[ -]+(?P<unit>minutes?|mins?|hours?|hrs?)\b", re.IGNORECASE)
TOPIC = re.compile(
    r"\b(?:study|studying|review|reviewing|revise|revising|practice|practicing|go over|work on|working on|do some|do|read|reading|"
    r"of|on|for)\s+(.+?)\s*$", re.IGNORECASE,
)


def normalized(text):
    return " ".join(re.findall(r"[^\W_]+", text.casefold().replace("’", "'").replace("'", "")))


def number_value(text):
    words = text.casefold().replace("-", " ").split()
    while words and words[0] in ("a", "and") and len(words) > 1:
        words.pop(0)
    if len(words) == 1:
        if words[0] in ("a", "an"):
            return 1
        if re.fullmatch(r"\d+(?:\.\d+)?", words[0]):
            value = float(words[0])
            return value if value <= 100_000 else None
    total = current = 0
    for word in words:
        if word == "and":
            continue
        if word == "hundred":
            current = (current or 1) * 100
        elif word == "thousand":
            total += (current or 1) * 1000
            current = 0
        elif word in VALUES:
            current += VALUES[word]
        elif word in ("a", "an"):
            current += 1
        else:
            return None
    return total + current if words else None


def duration_and_topic(text, *, awaiting=False):
    matches = tuple(DURATION.finditer(text))
    amount = None
    if matches:
        amount = 0
        for match in matches:
            word = match["number"].casefold()
            value = .5 if word.startswith("half") else .25 if "quarter" in word else number_value(word)
            if value is None:
                return None, None
            amount += value * (60 if match["unit"].lower().startswith(("h",)) else 1)
        before = text[:matches[0].start()].rstrip(" .,-")
        after = text[matches[-1].end():].lstrip(" .,-")
        before = re.sub(r"\s+(?:for|and|a|an|the)$", "", before, flags=re.IGNORECASE)
        after = re.sub(r"^(?:study )?(?:session|block|period)\b\s*", "", after, flags=re.IGNORECASE)
        text = after if TOPIC.search(after) else before
    elif awaiting:
        amount = number_value(re.sub(r"[ ,]+please$", "", text.strip(" .,!?"), flags=re.IGNORECASE))
    text = re.sub(r"\s+(?:for a while|for now|today|now|please)[ .!?]*$", "", text, flags=re.IGNORECASE)
    if match := TOPIC.search(text):
        topic = match[1].strip(" .!?,")
        if normalized(topic) not in {"", "session", "a session", "the session", "block", "period", "with me"}:
            return amount, topic[:300]
    return amount, None


class SentenceEncoder:
    def __init__(self, directory):
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        directory = Path(directory)
        self.np = np
        self.tokens = Tokenizer.from_file(str(directory / "tokenizer.json"))
        self.tokens.enable_truncation(max_length=128)
        self.tokens.enable_padding()
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1
        self.model = ort.InferenceSession(str(directory / "model.onnx"), options, providers=["CPUExecutionProvider"])

    def embed(self, texts):
        np = self.np
        encoded = self.tokens.encode_batch(texts)
        inputs = {field: np.asarray([getattr(e, attribute) for e in encoded], dtype=np.int64)
                  for field, attribute in (("input_ids", "ids"), ("attention_mask", "attention_mask"), ("token_type_ids", "type_ids"))}
        hidden = self.model.run(None, {i.name: inputs[i.name] for i in self.model.get_inputs()})[0]
        mask = inputs["attention_mask"][..., None]
        means = (hidden * mask).sum(axis=1) / mask.sum(axis=1).clip(min=1)
        return means / np.linalg.norm(means, axis=1, keepdims=True).clip(min=1e-9)


class Neighbors:
    def __init__(self, directory):
        self.encoder = SentenceEncoder(directory)
        self.examples = {intent: self.encoder.embed([normalized(t) for t in texts]) for intent, texts in EXAMPLES.items()}

    def score(self, text):
        vector = self.encoder.embed([normalized(text)])[0]
        return sorted(((float((vectors @ vector).max()), intent) for intent, vectors in self.examples.items()), reverse=True)


@cache
def load_neighbors(directory):
    if not all(Path(directory, name).is_file() for name in ("model.onnx", "tokenizer.json")):
        return None
    try:
        return Neighbors(directory)
    except ImportError:
        return None


CLASSIFY = """Classify only the user's current utterance for a study timer. Return exactly JSON with keys intent, duration_minutes, topic, and answer (yes/no/null).
Intent choices: start_session, stop_session, today_stats, yesterday_summary, pause, resume, accept, decline, mode_focus, mode_buddy, none.
Only classify an actual request to do it now. Hypothetical, descriptive, mentions, fragments, advice, unrelated topics and unclear requests are none. Never infer a command from garbled speech.
start_session starts timing a new study session. stop_session ends the active study session permanently. pause temporarily suspends it, including a request to stop the timer for a short time or take a breather. resume continues it after a pause, including asking to end the pause.
today_stats asks about the user's tracked study today. yesterday_summary asks about their study yesterday, including whether you remember the material they studied. A direct request to use silent focus is mode_focus and a request for chatty companion mode is mode_buddy.
accept and decline are direct agreement or refusal of a suggestion. Deferring a suggestion is decline; pausing specifically asks to suspend an ongoing timer or study session. Requests about air quality or CO2 and general study tips are none. Use null for unspoken slots."""


class IntentClassifier:
    def __init__(self, settings, *, transport=None):
        self.settings = settings
        self.transport = transport
        self.neighbors = None

    async def prepare(self):
        if self.neighbors is None:
            self.neighbors = await asyncio.to_thread(load_neighbors, self.settings.voice_intent_model_dir)

    async def classify(self, text):
        if not text.strip():
            return "none", "empty"
        if self.neighbors is not None:
            (score, intent), (second, _) = (await asyncio.to_thread(self.neighbors.score, text))[:2]
            if score >= self.settings.voice_intent_threshold and score - second >= self.settings.voice_intent_margin:
                return intent, "embedding"
        return await self.fallback(text), "ollama"

    async def fallback(self, text):
        try:
            async with httpx.AsyncClient(base_url=self.settings.voice_llm_url, timeout=8, trust_env=False,
                                         transport=self.transport) as client:
                response = await client.post("/api/chat", json={
                    "model": self.settings.voice_llm_model, "stream": False, "think": False, "format": "json",
                    "options": {"temperature": 0, "num_predict": 100},
                    "messages": [{"role": "system", "content": CLASSIFY}, {"role": "user", "content": text}],
                })
                intent = json.loads(response.raise_for_status().json()["message"]["content"]).get("intent")
                return intent if intent in INTENTS else "none"
        except (httpx.HTTPError, ValueError, TypeError, AttributeError, KeyError):
            return "none"
