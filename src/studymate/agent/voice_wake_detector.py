"""Local VAD, bounded Parakeet probes and wake-question alignment."""

from collections import deque
from dataclasses import dataclass
from importlib.resources import files
import re

from .board_audio import FRAME_MS, RATE, WAKE_QUEUE_FRAMES

BUFFER_MS = 3000 - WAKE_QUEUE_FRAMES * FRAME_MS
PCM_BYTES_MS = RATE * 2 // 1000
ENDPOINT_MS = 300
FIRST_PROBE_MS = 900
PROBE_INTERVAL_MS = 600
DEFAULT_PHRASE = ("hey", "minion")
GREETINGS = frozenset(("hey", "hi", "hay", "a", "okay"))
WORD = re.compile(r"[^\W_]+(?:['’][^\W_]+)*")
NAMES = frozenset(files(__package__).joinpath("voice_wake_names.txt").read_text(encoding="utf-8").split())


def normalized(word):
    return word.casefold().replace("’", "'")


@dataclass(frozen=True)
class Probe:
    pcm: bytes
    ended: bool


@dataclass(frozen=True)
class Match:
    tail: bytes
    phrase_end_ago_ms: int


class SpeechProbes:
    def __init__(self, vad):
        self.vad = vad
        self.frames = deque(maxlen=BUFFER_MS // FRAME_MS)
        self.age = self.quiet_ms = 0
        self.next_probe = FIRST_PROBE_MS

    def push(self, frame):
        self.frames.append(frame)
        if self.vad.is_speech(frame, RATE):
            self.age += FRAME_MS
            self.quiet_ms = 0
            if self.next_probe <= self.age <= BUFFER_MS:
                self.next_probe += PROBE_INTERVAL_MS
                return Probe(b"".join(self.frames), False)
        elif self.age:
            self.age += FRAME_MS
            self.quiet_ms += FRAME_MS
            if self.quiet_ms >= getattr(self.vad, "endpoint_ms", ENDPOINT_MS):
                # Do not reinterpret the end of a long sentence after its initial words left the ring.
                probe = Probe(b"".join(self.frames), True) if self.age <= BUFFER_MS else None
                self.frames.clear()
                self.age = self.quiet_ms = 0
                self.next_probe = FIRST_PROBE_MS
                return probe
        return None


def matched_word(words, phrase, names):
    prefix = words[:4]
    if phrase == DEFAULT_PHRASE:
        for index, (greeting, name) in enumerate(zip(prefix, prefix[1:])):
            if greeting in GREETINGS and name in names:
                return index + 1
    elif phrase:
        for index in range(len(prefix) - len(phrase) + 1):
            if tuple(prefix[index:index + len(phrase)]) == phrase:
                return index + len(phrase) - 1
    return None


def token_end_ms(result, char_offset):
    chars = 0
    for token, start, duration in zip(result.tokens, result.timestamps, result.durations):
        chars += len(token)
        if chars >= char_offset:
            return max(0, round((start + duration) * 1000))
    return None


class WakeDetector:
    def __init__(self, recognizer, vad, phrase, *, names=NAMES):
        self.recognizer = recognizer
        self.probes = SpeechProbes(vad)
        self.phrase = tuple(normalized(word) for word in WORD.findall(phrase))
        self.names = names

    def match(self, probe):
        result = self.recognizer.decode(probe.pcm)
        spans = list(WORD.finditer("".join(result.tokens)))
        words = [normalized(span.group()) for span in spans]
        index = matched_word(words, self.phrase, self.names)
        if index is None:
            return None
        has_tail = len(words) > index + 1
        # Partial audio can turn a prefix of a longer name into a complete word.
        if not probe.ended and not has_tail:
            return None
        end_ms = token_end_ms(result, spans[index].end())
        if end_ms is None:
            return None
        end = min(len(probe.pcm), end_ms * PCM_BYTES_MS)
        return Match(probe.pcm[end:] if has_tail else b"", (len(probe.pcm) - end) // PCM_BYTES_MS)
