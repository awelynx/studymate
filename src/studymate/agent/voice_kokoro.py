"""Offline English synthesis using the Kokoro-82M sherpa-onnx bundle."""

from array import array
import asyncio
from functools import lru_cache
from hashlib import file_digest, sha256
from io import BytesIO
from pathlib import Path
import sys
from threading import Lock
import wave

from .voice_cache import KOKORO_VOICE, MAX_BYTES, convert_wav, validate_pcm

SPEAKER_ID = 3  # af_heart in the v1.0 sherpa-onnx bundle.
PHONEMIZER_LOCK = Lock()
MODEL_FILES = ("model.onnx", "voices.bin", "tokens.txt", "lexicon-us-en.txt")


def english_speakers(directory):
    paths = [Path(directory) / name for name in MODEL_FILES]
    if not all(path.is_file() for path in paths):
        return {}
    # The bundle records its own name-to-speaker mapping in ONNX metadata.
    model = paths[0]
    return _english_speakers(model, model.stat().st_mtime_ns)


@lru_cache(maxsize=4)
def _english_speakers(model, mtime_ns):
    import onnxruntime

    options = onnxruntime.SessionOptions()
    options.intra_op_num_threads = 1
    options.graph_optimization_level = onnxruntime.GraphOptimizationLevel.ORT_DISABLE_ALL
    session = onnxruntime.InferenceSession(str(model), sess_options=options, providers=["CPUExecutionProvider"])
    metadata = session.get_modelmeta().custom_metadata_map
    speakers = dict(pair.split("->", maxsplit=1) for pair in metadata.get("speaker2id", "").split(",") if pair)
    return {name: int(sid) for name, sid in speakers.items() if name.startswith(("af_", "am_", "bf_", "bm_"))}


class KokoroStudio:
    def __init__(self, directory):
        import espeakng_loader
        from phonemizer.backend import EspeakBackend
        from phonemizer.backend.espeak.wrapper import EspeakWrapper
        import sherpa_onnx

        directory = Path(directory)
        self.files = [directory / name for name in MODEL_FILES]
        if not all(path.is_file() for path in self.files):
            raise ValueError("Install the Kokoro model bundle in voice_kokoro_model_dir")
        model, voices, tokens, lexicon = map(str, self.files)
        kokoro = sherpa_onnx.OfflineTtsKokoroModelConfig(model=model, voices=voices, tokens=tokens, lexicon=lexicon)
        config = sherpa_onnx.OfflineTtsConfig(
            model=sherpa_onnx.OfflineTtsModelConfig(kokoro=kokoro, num_threads=2, provider="cpu"),
        )
        if not config.validate():
            raise ValueError("Invalid Kokoro model bundle")
        self.engine = sherpa_onnx.OfflineTts(config)
        self.generation_config = sherpa_onnx.GenerationConfig
        # eSpeak's shared library has global state. Keep setup and phonemization serialized.
        with PHONEMIZER_LOCK:
            EspeakWrapper.set_library(espeakng_loader.get_library_path())
            EspeakWrapper.set_data_path(espeakng_loader.get_data_path())
            self.phonemizer = EspeakBackend("en-us", preserve_punctuation=True, with_stress=True)
        self.british_phonemizer = None
        self.lock = Lock()

    def select_voice(self, name):
        speaker = SPEAKER_ID if name == KOKORO_VOICE else english_speakers(self.files[0].parent).get(name)
        if speaker is None:
            raise ValueError("Unknown Kokoro voice")
        fingerprint = sha256(name.encode())
        fingerprint.update(b"espeak-en-gb" if name.startswith(("bf_", "bm_")) else b"espeak-en-us")
        for path in self.files:
            with path.open("rb") as stream:
                fingerprint.update(file_digest(stream, "sha256").digest())
        return speaker, fingerprint.hexdigest()

    def synthesize(self, voice_id, text, *, steps=None, british=False):
        with PHONEMIZER_LOCK:
            phonemizer = self.phonemizer
            if british:
                if self.british_phonemizer is None:
                    from phonemizer.backend import EspeakBackend

                    self.british_phonemizer = EspeakBackend("en-gb", preserve_punctuation=True, with_stress=True)
                phonemizer = self.british_phonemizer
            phonemes = phonemizer.phonemize([text], strip=True)
        config = self.generation_config()
        config.sid = voice_id
        config.phoneme_codepoints = [[ord(char) for char in line] for line in phonemes]
        with self.lock:
            audio = self.engine.generate(text, config)
        samples = array("h", (max(-32767, min(32767, round(value * 32767))) for value in audio.samples))
        if sys.byteorder != "little":
            samples.byteswap()
        buffer = BytesIO()
        with wave.open(buffer, "wb") as wav:
            wav.setparams((1, 2, audio.sample_rate, 0, "NONE", "not compressed"))
            wav.writeframes(samples.tobytes())
        return buffer.getvalue()


class KokoroSynth:
    def __init__(self, settings):
        self.directory = settings.voice_kokoro_model_dir
        self.name = settings.voice_kokoro_voice
        self.studio = None
        self.voice_id = SPEAKER_ID

    def render(self, studio, text):
        options = {"british": True} if self.name.startswith(("bf_", "bm_")) else {}
        return studio.synthesize(self.voice_id, text, **options)

    async def start(self):
        studio = await asyncio.to_thread(KokoroStudio, self.directory)
        if self.name != KOKORO_VOICE:
            self.voice_id = (await asyncio.to_thread(studio.select_voice, self.name))[0]
        await asyncio.to_thread(self.render, studio, "All set.")
        self.studio = studio

    @property
    def ready(self):
        return self.studio is not None

    async def fingerprint(self):
        return (await asyncio.to_thread(self.studio.select_voice, self.name))[1]

    async def synthesize(self, text, *, segmented=False):
        wav = await asyncio.to_thread(self.render, self.studio, text)
        pcm = await asyncio.to_thread(convert_wav, wav)
        if not segmented and len(pcm) > MAX_BYTES:
            return None
        validate_pcm(pcm, max_bytes=None if segmented else MAX_BYTES)
        return pcm

    async def close(self):
        self.studio = None
