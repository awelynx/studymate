import asyncio
from uuid import uuid4

import httpx
import pytest

from studymate.agent.actions import Plan
from studymate.agent import voice_conversation
from studymate.agent.service_types import ServiceSettings
from studymate.agent.voice_cache import validate_pcm
from studymate.agent.voice_effect import VoiceEffect
from test_hardware_actions import action_api, main_board


def fixture_pcm(np):
    time = np.arange(16_000) / 16_000
    wave = (0.50 * np.sin(2 * np.pi * 165 * time) + 0.16 * np.sin(2 * np.pi * 330 * time))
    envelope = np.minimum(1, np.minimum(time, 1 - time) * 25)
    return np.repeat(np.rint(wave * envelope * 32766).astype("<i2"), 2).tobytes()


def test_voice_effect_disabled_keeps_audio_bytes():
    pcm = bytes(20)
    effect = VoiceEffect(ServiceSettings(voice_effect_pitch_semitones=2))
    assert asyncio.run(effect.apply(pcm)) is pcm


@pytest.mark.parametrize(("preset", "semitones"), [("light", 2), ("medium", 4), ("strong", 6)])
def test_voice_effect_shifts_pitch_and_supports_speed(preset, semitones):
    praat = pytest.importorskip("parselmouth")
    np = pytest.importorskip("numpy")
    pcm = fixture_pcm(np)
    effect = VoiceEffect(ServiceSettings(voice_effect_preset=preset, voice_effect_speed=1.08))
    transformed = asyncio.run(effect.apply(pcm))

    def median_pitch(data):
        samples = np.frombuffer(data, "<i2").reshape(-1, 2)
        assert np.array_equal(samples[:, 0], samples[:, 1])
        sound = praat.Sound(samples[:, 0] / 32768, sampling_frequency=16_000)
        frequency = sound.to_pitch_ac(pitch_floor=75, pitch_ceiling=600).selected_array["frequency"]
        return np.median(frequency[frequency > 0])

    assert validate_pcm(transformed) == pytest.approx(1 / 1.08, abs=0.03)
    applied = 12 * np.log2(median_pitch(transformed) / median_pitch(pcm))
    assert applied == pytest.approx(semitones, abs=0.6)


def test_main_board_transforms_speech_and_leaves_reference_audio_intact(main_board):
    pytest.importorskip("parselmouth")
    np = pytest.importorskip("numpy")
    pcm = fixture_pcm(np)

    async def run():
        async with action_api(main_board, voice_effect_preset="medium") as (_, service, _, __):
            async with httpx.AsyncClient(trust_env=False) as client:
                for text, active in (("Speech.", True), ("", True), ("Reference.", False)):
                    plan = Plan("voice", {"text": text, "volume": 1}, text, transform_voice=active)
                    result, _, count = await service.actions.send(client, uuid4().hex, plan, voice_pcm=pcm)
                    assert result == "ok" and count == len(main_board.audio_payloads[-1])
            speech, chime, reference = main_board.audio_payloads
            assert speech != pcm
            assert chime == reference == pcm

    asyncio.run(run())


def test_continuous_voice_transforms_a_sentence_before_board_chunking(main_board, monkeypatch):
    pytest.importorskip("parselmouth")
    np = pytest.importorskip("numpy")
    pcm = fixture_pcm(np)
    monkeypatch.setattr(voice_conversation, "MAX_BYTES", len(pcm) // 2)

    async def run():
        async with action_api(main_board, voice_effect_preset="light", voice_volume=1.0) as (_, service, _, __):
            conversation = voice_conversation.Conversation(service.voice_conversation, None)
            turn = conversation.begin_turn()
            conversation.speech_ended(turn, 0)
            rendered = []
            apply = service.voice_effect.apply

            async def observe(data):
                result = await apply(data)
                rendered.append(result)
                return result

            monkeypatch.setattr(service.voice_effect, "apply", observe)
            await conversation.play_pcm(turn, "A sentence.", pcm)
            assert len(main_board.audio_payloads) >= 2
            assert rendered == [b"".join(main_board.audio_payloads)]

    asyncio.run(run())
