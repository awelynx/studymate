"""Streaming Silero VAD via sherpa-onnx."""

from array import array

from .board_audio import RATE
from .voice_cache import samples_from_pcm


class Silero:
    def __init__(self, sherpa, settings):
        self.sherpa = sherpa
        self.settings = settings
        self.config = self.configure(settings, settings.voice_vad_min_speech_ms, settings.voice_vad_min_silence_ms)
        # The ambient check measures pauses itself, so it needs the shortest model hangover.
        self.ambient_config = self.configure(settings, 1, 1)
        self.detector()  # Load the model before reporting the microphone ready.

    def configure(self, settings, speech_ms, silence_ms):
        config = self.sherpa.VadModelConfig()
        silero = config.silero_vad
        silero.model = settings.voice_vad_model
        silero.threshold = settings.voice_vad_threshold
        silero.min_speech_duration = speech_ms / 1000
        silero.min_silence_duration = silence_ms / 1000
        silero.window_size = 512
        config.sample_rate = RATE
        config.provider = "cpu"
        config.num_threads = 1
        if not config.validate():
            raise ValueError("Invalid Silero model configuration")
        return config

    def detector(self, *, ambient=False, silence_ms=None):
        config = self.ambient_config if ambient else self.config
        if not ambient and silence_ms is not None and silence_ms != self.settings.voice_vad_min_silence_ms:
            config = self.configure(self.settings, self.settings.voice_vad_min_speech_ms, silence_ms)
        return StreamingSilero(self.sherpa.VoiceActivityDetector(config, buffer_size_in_seconds=30),
                               round(config.silero_vad.min_speech_duration * 1000))


class StreamingSilero:
    # Each decision already includes Silero's configured endpoint silence.
    endpoint_ms = 30

    def __init__(self, detector, onset_ms):
        self.detector = detector
        self.preroll_ms = onset_ms + 96

    def is_speech(self, pcm, rate):
        assert rate == RATE
        samples = array("f", (sample / 32768 for sample in samples_from_pcm(pcm)))
        self.detector.accept_waveform(samples)
        while not self.detector.empty():
            self.detector.pop()
        return self.detector.is_speech_detected()

    def reset(self):
        self.detector.reset()
