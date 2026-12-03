"""Apply independent pitch, formant and duration changes to board speech."""

import asyncio
import logging

from .board_audio import RATE

LOG = logging.getLogger(__name__)
PRESETS = {"light": (2.0, 1.04), "medium": (4.0, 1.08), "strong": (6.0, 1.12)}


class VoiceEffect:
    def __init__(self, settings, preset=None):
        self.preset = settings.voice_effect_preset if preset is None else preset
        self.enabled = self.preset != "off"
        if not self.enabled:
            return
        import numpy
        import parselmouth

        self.np = numpy
        self.praat = parselmouth
        pitch, formant = PRESETS[self.preset]
        self.pitch = pitch if settings.voice_effect_pitch_semitones is None else settings.voice_effect_pitch_semitones
        self.formant = formant if settings.voice_effect_formant_ratio is None else settings.voice_effect_formant_ratio
        self.speed = settings.voice_effect_speed

    async def apply(self, pcm):
        if self.enabled and pcm:
            return await asyncio.to_thread(self.process, pcm)
        return pcm

    def process(self, pcm):
        np = self.np
        samples = np.frombuffer(pcm, dtype="<i2").reshape(-1, 2)
        sound = self.praat.Sound(samples.mean(axis=1) / 32768, sampling_frequency=RATE)
        try:
            pitch = sound.to_pitch_ac(pitch_floor=75, pitch_ceiling=600)
            frequency = pitch.selected_array["frequency"]
            voiced = frequency[frequency > 0]
            if not voiced.size:
                return pcm
            median = float(np.median(voiced)) * 2 ** (self.pitch / 12)
            shifted = self.praat.praat.call([sound, pitch], "Change gender", self.formant, median, 1.0, 1 / self.speed)
        except self.praat.PraatError:
            LOG.warning("Could not apply the configured voice effect to a speech clip")
            return pcm
        values = shifted.values[0]
        peak = max(1, np.max(np.abs(values)))
        stereo = np.repeat(np.rint(values * (32766 / peak)).astype("<i2"), 2)
        return stereo.tobytes()
