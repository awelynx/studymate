"""Build and read offline board PCM for the selected synthesis provider."""

import asyncio
from array import array
from contextlib import closing, contextmanager
from hashlib import sha256
import json
from importlib.resources import files
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
import time

import httpx

from .action_types import default_action_map

CACHE = Path("data/local/voice")
FILLERS = ("Hmm, let me think.", "One moment.", "Let me check.")
VOICE_ERROR = "Sorry, something went wrong."
SESSION_STARTED = "Your study session has started."
SESSION_ENDED = "Your study session has ended."
SESSION_ACTIVE = "A session is already running."
SESSION_ABSENT = "There is no session to end."
DIALOGUE_CLIPS = (*FILLERS, VOICE_ERROR, SESSION_STARTED, SESSION_ENDED, SESSION_ACTIVE, SESSION_ABSENT)
SELFTEST_VOICE = "Demo Voice"
SELFTEST_PHRASES = (("okay, sure", "accept"), ("not now, later", "wait"))
PCM_BYTES_PER_SECOND = 16_000 * 2 * 2
MAX_BYTES = 9 * PCM_BYTES_PER_SECOND
SYNTHESIS = {"model": "omnivoice", "language": "en", "response_format": "wav"}
KOKORO_VOICE = "af_heart"
REPLIES = {
    "accept": "Okay, enjoy your break.",
    "ventilate_accept": "Thanks. I'll let you know when the air is fresh.",
    "wait": "Okay. I'll check back later.",
    "unknown": "Sorry, I didn't catch that.",
}
BUDDY_MODE_PHRASES = tuple(
    line for line in files(__package__).joinpath("buddy_mode_phrases.txt").read_text(encoding="utf-8").splitlines()
    if line
)


def phrases(settings):
    # Manual test groups can still use the factory short-rest wording.
    texts = [group.voice for group in settings.action_map.values()]
    texts.extend((default_action_map()["short_rest"].voice, *REPLIES.values(), *BUDDY_MODE_PHRASES))
    return tuple(dict.fromkeys(text for text in texts if text))


def digest(data):
    return sha256(data).hexdigest()


def speech_payload(voice_id, text, steps, words_per_second):
    payload = {**SYNTHESIS, "voice": voice_id, "input": text, "num_step": steps}
    if words_per_second is not None:
        duration = len(text.split()) / words_per_second
        payload["duration"] = round(min(8.0, max(1.0, duration)), 2)
    return payload


def samples_from_pcm(data):
    samples = array("h", data)
    if sys.byteorder != "little":
        samples.byteswap()
    return samples


def scale_pcm(data, volume):
    if volume == 1:
        return data
    samples = samples_from_pcm(data)
    for index, sample in enumerate(samples):
        samples[index] = round(sample * volume)
    if sys.byteorder != "little":
        samples.byteswap()
    return samples.tobytes()


def validate_pcm(data, *, max_bytes=MAX_BYTES):
    if not data or (max_bytes is not None and len(data) > max_bytes) or len(data) % 4:
        raise ValueError("voice clip must be between 0 and 9 seconds of board PCM")
    samples = samples_from_pcm(data)
    lo, hi = min(samples), max(samples)
    if lo == hi:
        raise ValueError("voice clip is silent")
    if lo <= -32768 or hi >= 32767:
        raise ValueError("voice clip is clipped")
    return len(data) / PCM_BYTES_PER_SECOND


def convert_wav(wav, channels=2):
    try:
        return subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-f", "wav", "-i", "pipe:0",
             "-ar", "16000", "-ac", str(channels), "-f", "s16le", "pipe:1"],
            input=wav, capture_output=True, check=True, timeout=30,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise ValueError("voice PCM conversion failed; check that FFmpeg is installed") from None


def _write(path, data):
    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(data)
            handle.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


class VoiceCache:
    def __init__(self, name, path=None, *, provider="voicestudio", words_per_second=None):
        self.name = name
        self.path = path if path is not None else CACHE
        self.provider = provider
        self.words_per_second = words_per_second

    def synthesis_profile(self):
        profile = synthesis_profile(self.provider)
        if self.words_per_second is not None:
            profile = {**profile, "words_per_second": self.words_per_second}
        return profile

    def manifest(self):
        try:
            data = json.loads((self.path / "manifest.json").read_bytes())
            if (data["version"] == 1 and data["voice"] == self.name
                    and data.get("provider", "voicestudio") == self.provider
                    and isinstance(data["clips"], dict) and isinstance(data["voice_sha256"], str)):
                return data
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def read(self, text, manifest=None):
        manifest = manifest if manifest is not None else self.manifest()
        if not manifest:
            return None
        text_hash = digest(text.encode())
        try:
            clip = manifest["clips"][text_hash]
            synthesis = {key: value for key, value in clip["synthesis"].items() if key != "num_step"}
            if (clip["text"] != text or clip["text_sha256"] != text_hash
                    or clip["voice_sha256"] != manifest["voice_sha256"]
                    or synthesis != self.synthesis_profile()):
                return None
            name = clip["pcm_sha256"]
            if not re.fullmatch(r"[0-9a-f]{64}", name):
                return None
            with (self.path / (name + ".pcm")).open("rb") as handle:
                pcm = handle.read(MAX_BYTES + 1)
            if not pcm or len(pcm) % 4 or len(pcm) > MAX_BYTES or digest(pcm) != name:
                return None
        except (OSError, KeyError, TypeError, AttributeError):
            return None
        return pcm

    def remember(self, text, pcm, voice_hash, steps, elapsed):
        duration = validate_pcm(pcm)
        pcm_hash, text_hash = digest(pcm), digest(text.encode())
        manifest = self.manifest()
        if not manifest or manifest["voice_sha256"] != voice_hash:
            manifest = {"version": 1, "provider": self.provider, "voice": self.name,
                        "voice_sha256": voice_hash, "clips": {}}
        synthesis = self.synthesis_profile()
        if steps is not None:
            synthesis = {**synthesis, "num_step": steps}
        manifest["clips"][text_hash] = {
            "text": text, "text_sha256": text_hash, "voice": self.name, "voice_sha256": voice_hash,
            "pcm_sha256": pcm_hash, "synthesis": synthesis, "duration_s": duration, "synthesis_s": elapsed,
        }
        self.path.mkdir(parents=True, exist_ok=True)
        _write(self.path / (pcm_hash + ".pcm"), pcm)
        _write(self.path / "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2).encode())


def synthesis_profile(provider):
    if provider == "openai":
        from .voice_realtime import DEFAULT_MODEL

        return {"model": DEFAULT_MODEL, "language": "en", "response_format": "pcm"}
    if provider == "kokoro":
        return {"model": "kokoro-v1.0", "language": "en-us", "response_format": "wav"}
    return SYNTHESIS


def configured_cache(settings, provider=None, *, build=False):
    provider = provider or settings.voice_provider
    if provider == "openai":
        return VoiceCache(settings.voice_realtime_voice, CACHE / provider / settings.voice_realtime_voice, provider=provider)
    if provider == "kokoro":
        name = settings.voice_kokoro_voice
        key = name if name == KOKORO_VOICE else digest(name.encode())
        return VoiceCache(name, CACHE / provider / key, provider=provider)
    name = settings.voice_name
    path = CACHE / provider / digest(name.encode())
    rate = settings.voice_voicestudio_words_per_second
    selected = VoiceCache(name, path, words_per_second=rate)
    if not build and rate is None and selected.manifest() is None:
        return VoiceCache(name)
    return selected


def select_voice_id(payload, name):
    profiles = [voice for voice in payload["voices"] if voice["type"] == "profile"]
    matches = [voice["voice_id"] for voice in profiles if voice["name"] == name]
    if len(matches) != 1:
        names = ", ".join(voice["name"] for voice in profiles)
        raise ValueError(f"VoiceStudio saved voice {name!r} must resolve uniquely; available: {names or 'none'}")
    return matches[0]


class VoiceStudio:
    def __init__(self, client, snapshot):
        self.client = client
        self.snapshot = snapshot

    def select_voice(self, name):
        response = self.client.get("/v1/audio/voices")
        response.raise_for_status()
        voice_id = select_voice_id(response.json(), name)
        return voice_id, self._fingerprint(voice_id)

    def _fingerprint(self, voice_id):
        with closing(sqlite3.connect((self.snapshot / "omnivoice.db").as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM voice_profiles WHERE id=?", (voice_id,)).fetchone()
        if row is None:
            raise ValueError("VoiceStudio profile missing from isolated store")
        profile = dict(row)
        content = {key: profile.get(key) for key in (
            "id", "name", "ref_text", "instruct", "language", "seed", "is_locked", "kind", "design_recipe",
        )}
        for key in ("ref_audio_path", "locked_audio_path"):
            if profile.get(key):
                audio = self.snapshot / "voices" / Path(profile[key]).name
                content[key] = digest(audio.read_bytes())
        return digest(json.dumps(content, sort_keys=True).encode())

    def synthesize(self, voice_id, text, *, steps=16, words_per_second=None):
        response = self.client.post("/v1/audio/speech", json=speech_payload(voice_id, text, steps, words_per_second))
        response.raise_for_status()
        return response.content


def snapshot_voice_studio(source, target):
    db_path = target / "omnivoice.db"
    with closing(sqlite3.connect((source / "omnivoice.db").as_uri() + "?mode=ro", uri=True)) as original:
        with closing(sqlite3.connect(db_path)) as copy:
            original.backup(copy)
    voices = source / "voices"
    if voices.is_dir():
        shutil.copytree(voices, target / voices.name)
    prefs = source / "prefs.json"
    isolated_prefs = {"analytics_enabled": False}
    if prefs.is_file():
        configured = json.loads(prefs.read_bytes())
        for key in ("performance_profile", "watermark.invisible"):
            if key in configured:
                isolated_prefs[key] = configured[key]
    (target / "prefs.json").write_text(json.dumps(isolated_prefs))


@contextmanager
def voice_studio_environment():
    home = Path.home() / "Library/Application Support"
    entrypoint = Path("/Applications/VoiceStudio.app/Contents/Resources/backend/main.py")
    interpreter = home / "VoiceStudio/runtime/project/.venv/bin/python"
    source = home / "OmniVoice"
    if not all(path.is_file() for path in (entrypoint, interpreter, source / "omnivoice.db")):
        raise ValueError("Install VoiceStudio and create a saved voice before running sm voice build")
    with TemporaryDirectory(prefix="studymate-voice-build-") as directory:
        target = Path(directory)
        snapshot_voice_studio(source, target)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        env = {**os.environ, "OMNIVOICE_DATA_DIR": directory, "OMNIVOICE_BIND_HOST": "127.0.0.1",
               "OMNIVOICE_PORT": str(port), "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
               "HF_HUB_DISABLE_IMPLICIT_TOKEN": "1"}
        env.pop("OPENAI_API_KEY", None)
        yield [str(interpreter), str(entrypoint)], target, env, port


@contextmanager
def local_voice_studio():
    with voice_studio_environment() as (command, target, env, port):
        with subprocess.Popen(
            command, cwd=target, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ) as process:
            try:
                with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=120, trust_env=False) as client:
                    deadline = time.monotonic() + 30
                    while process.poll() is None and time.monotonic() < deadline:
                        try:
                            status = client.get("/startup/progress", timeout=1).json()["status"]
                        except (httpx.HTTPError, ValueError, KeyError):
                            status = "starting"
                        if status == "ready" and process.poll() is None:
                            yield VoiceStudio(client, target)
                            return
                        if status == "failed":
                            break
                        time.sleep(0.2)
                    raise ValueError("isolated VoiceStudio backend did not start")
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()


def _build_clips(cache, texts, studio, steps):
    cache.path.mkdir(parents=True, exist_ok=True)
    voice_id, voice_hash = studio.select_voice(cache.name)
    prior = cache.manifest()
    manifest = {"version": 1, "provider": cache.provider, "voice": cache.name, "voice_sha256": voice_hash, "clips": {}}
    result = []
    synthesis = cache.synthesis_profile()
    if steps is not None:
        synthesis = {**synthesis, "num_step": steps}
    for text in texts:
        text_hash = digest(text.encode())
        reused = (prior is not None and prior["voice_sha256"] == voice_hash and cache.read(text, prior) is not None
                  and prior["clips"][text_hash]["synthesis"] == synthesis)
        if reused:
            clip = prior["clips"][text_hash]
        else:
            start = time.monotonic()
            options = {"steps": steps}
            if cache.words_per_second is not None:
                options["words_per_second"] = cache.words_per_second
            if cache.provider == "kokoro" and cache.name.startswith(("bf_", "bm_")):
                options["british"] = True
            wav = studio.synthesize(voice_id, text, **options)
            synthesis_s = time.monotonic() - start
            pcm = convert_wav(wav)
            duration_s = validate_pcm(pcm)
            pcm_hash = digest(pcm)
            _write(cache.path / (pcm_hash + ".pcm"), pcm)
            clip = {"text": text, "text_sha256": text_hash, "voice": cache.name,
                    "voice_sha256": voice_hash, "pcm_sha256": pcm_hash, "synthesis": synthesis,
                    "duration_s": duration_s, "synthesis_s": round(synthesis_s, 3)}
        manifest["clips"][text_hash] = clip
        result.append({**clip, "reused": reused})
    data = json.dumps(manifest, ensure_ascii=False, indent=2).encode()
    _write(cache.path / "manifest.json", data)
    return result


async def build_openai(cache, texts):
    from websockets.exceptions import WebSocketException

    from .voice_realtime import RealtimeError, render_texts, require_key

    synthesis = synthesis_profile(cache.provider)
    voice_hash = digest(json.dumps([cache.provider, cache.name, synthesis], sort_keys=True).encode())
    prior = cache.manifest()
    clips, missing, reused = {}, [], set()
    cache.path.mkdir(parents=True, exist_ok=True)
    for text in texts:
        fingerprint = digest(text.encode())
        if prior and prior["voice_sha256"] == voice_hash and cache.read(text, prior):
            clips[fingerprint] = prior["clips"][fingerprint]
            reused.add(fingerprint)
        else:
            missing.append(text)
    try:
        if missing:
            require_key()
            async for text, pcm, cost, elapsed in render_texts(cache.name, missing):
                duration = validate_pcm(pcm)
                pcm_hash = digest(pcm)
                fingerprint = digest(text.encode())
                _write(cache.path / (pcm_hash + ".pcm"), pcm)
                clips[fingerprint] = {
                    "text": text, "text_sha256": fingerprint, "voice": cache.name, "voice_sha256": voice_hash,
                    "pcm_sha256": pcm_hash, "synthesis": synthesis,
                    "duration_s": duration, "synthesis_s": elapsed, "estimated_usd": cost,
                }
    except RealtimeError as error:
        raise ValueError(str(error)) from None
    except (WebSocketException, OSError, TimeoutError):
        raise ValueError("openai_realtime_unavailable") from None
    manifest = {"version": 1, "provider": cache.provider, "voice": cache.name, "voice_sha256": voice_hash, "clips": clips}
    _write(cache.path / "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2).encode())
    results = []
    for text in texts:
        key = digest(text.encode())
        clip = clips[key]
        results.append({**clip, "reused": key in reused, "estimated_usd": 0 if key in reused else clip["estimated_usd"]})
    return results


def build(settings, *, provider=None, cache=None, backend=local_voice_studio):
    provider = provider or settings.voice_provider
    cache = cache if cache is not None else configured_cache(settings, provider, build=True)
    if provider == "openai":
        return asyncio.run(build_openai(cache, tuple(dict.fromkeys((*phrases(settings), *DIALOGUE_CLIPS)))))
    if provider == "kokoro":
        from .voice_kokoro import KokoroStudio

        studio = KokoroStudio(settings.voice_kokoro_model_dir)
        dialogue = VoiceCache(cache.name, cache.path / "dialogue", provider=provider)
        return _build_clips(cache, phrases(settings), studio, None) + _build_clips(dialogue, DIALOGUE_CLIPS, studio, None)
    tests = VoiceCache(SELFTEST_VOICE, cache.path / "selftest")
    dialogue = VoiceCache(settings.voice_name, cache.path / "dialogue", words_per_second=cache.words_per_second)
    try:
        with backend() as studio:
            return _build_clips(cache, phrases(settings), studio, settings.voice_steps) + _build_clips(
                tests, (text for text, _ in SELFTEST_PHRASES), studio, settings.voice_steps,
            ) + _build_clips(dialogue, DIALOGUE_CLIPS, studio, settings.voice_steps)
    except (httpx.HTTPError, sqlite3.Error):
        raise ValueError("VoiceStudio request failed; check the local installation and cached model") from None
