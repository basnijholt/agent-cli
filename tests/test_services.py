"""Tests for the services module."""

from __future__ import annotations

import wave
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent_cli import config, constants
from agent_cli.services import (
    _is_wav_file,
    asr,
    pcm_to_wav,
    synthesize_speech_gemini,
    synthesize_speech_openai,
    transcribe_audio_openai,
    tts,
)

# --- Tests for PCM/WAV helper functions ---


def test_is_wav_file_with_valid_wav() -> None:
    """Test that _is_wav_file returns True for valid WAV headers."""
    # Minimal WAV header starts with "RIFF"
    wav_data = b"RIFF\x00\x00\x00\x00WAVEfmt "
    assert _is_wav_file(wav_data) is True


def test_is_wav_file_with_raw_pcm() -> None:
    """Test that _is_wav_file returns False for raw PCM data."""
    pcm_data = b"\x00\x00\x01\x00\x02\x00"  # Raw audio samples
    assert _is_wav_file(pcm_data) is False


def test_is_wav_file_with_empty_data() -> None:
    """Test that _is_wav_file returns False for empty data."""
    assert _is_wav_file(b"") is False


def test_is_wav_file_with_short_data() -> None:
    """Test that _is_wav_file returns False for data shorter than header."""
    assert _is_wav_file(b"RIF") is False


def test_pcm_to_wav_creates_valid_wav() -> None:
    """Test that pcm_to_wav creates a valid WAV file with correct headers."""
    pcm_data = b"\x00\x00" * 100  # 100 samples of silence

    wav_data = pcm_to_wav(
        pcm_data,
        sample_rate=constants.AUDIO_RATE,
        sample_width=constants.AUDIO_FORMAT_WIDTH,
        channels=constants.AUDIO_CHANNELS,
    )

    # Check WAV header
    assert wav_data[:4] == b"RIFF"
    assert wav_data[8:12] == b"WAVE"
    assert wav_data[12:16] == b"fmt "

    # Verify it's now detected as WAV
    assert _is_wav_file(wav_data) is True


def test_pcm_to_wav_roundtrip() -> None:
    """Test that PCM data can be converted to WAV and read back."""
    pcm_data = b"\x00\x01\x02\x03" * 50  # Some test PCM data

    wav_data = pcm_to_wav(
        pcm_data,
        sample_rate=constants.AUDIO_RATE,
        sample_width=constants.AUDIO_FORMAT_WIDTH,
        channels=constants.AUDIO_CHANNELS,
    )

    # Read back the WAV file and verify the audio data
    with wave.open(BytesIO(wav_data), "rb") as wav_file:
        assert wav_file.getnchannels() == 1  # Mono
        assert wav_file.getsampwidth() == 2  # 16-bit
        assert wav_file.getframerate() == 16000  # 16kHz
        frames = wav_file.readframes(wav_file.getnframes())
        assert frames == pcm_data


@pytest.mark.asyncio
@patch("agent_cli.services._get_openai_client")
async def test_transcribe_audio_openai(mock_openai_client: MagicMock) -> None:
    """Test the transcribe_audio_openai function."""
    mock_audio = b"test audio"
    mock_logger = MagicMock()
    mock_client_instance = mock_openai_client.return_value
    mock_transcription = MagicMock()
    mock_transcription.text = "test transcription"
    mock_client_instance.audio.transcriptions.create = AsyncMock(
        return_value=mock_transcription,
    )
    openai_asr_cfg = config.OpenAIASR(
        asr_openai_model="whisper-1",
        openai_api_key="test_api_key",
    )

    result = await transcribe_audio_openai(mock_audio, openai_asr_cfg, mock_logger)

    assert result == "test transcription"
    mock_openai_client.assert_called_once_with(api_key="test_api_key", base_url=None)
    mock_client_instance.audio.transcriptions.create.assert_called_once_with(
        model="whisper-1",
        file=mock_client_instance.audio.transcriptions.create.call_args[1]["file"],
    )


@pytest.mark.asyncio
@patch("agent_cli.services._get_openai_client")
async def test_synthesize_speech_openai(mock_openai_client: MagicMock) -> None:
    """Test the synthesize_speech_openai function."""
    mock_text = "test text"
    mock_logger = MagicMock()
    mock_client_instance = mock_openai_client.return_value
    mock_response = MagicMock()
    mock_response.content = b"test audio"
    mock_client_instance.audio.speech.create = AsyncMock(return_value=mock_response)
    openai_tts_cfg = config.OpenAITTS(
        tts_openai_model="tts-1",
        tts_openai_voice="alloy",
        openai_api_key="test_api_key",
    )

    result = await synthesize_speech_openai(mock_text, openai_tts_cfg, mock_logger)

    assert result == b"test audio"
    mock_openai_client.assert_called_once_with(api_key="test_api_key", base_url=None)
    mock_client_instance.audio.speech.create.assert_called_once_with(
        model="tts-1",
        voice="alloy",
        input=mock_text,
        response_format="wav",
    )


def test_create_transcriber_wyoming() -> None:
    """Test that create_transcriber returns the Wyoming transcriber."""
    provider_cfg = config.ProviderSelection(
        asr_provider="wyoming",
        llm_provider="ollama",
        tts_provider="wyoming",
    )
    audio_input_cfg = config.AudioInput()
    wyoming_asr_cfg = config.WyomingASR(asr_wyoming_ip="localhost", asr_wyoming_port=1234)
    openai_asr_cfg = config.OpenAIASR(asr_openai_model="whisper-1", openai_api_key="fake-key")

    transcriber = asr.create_transcriber(
        provider_cfg,
        audio_input_cfg,
        wyoming_asr_cfg,
        openai_asr_cfg,
    )
    assert transcriber.func == asr._transcribe_live_audio_wyoming  # type: ignore[attr-defined]


def test_create_synthesizer_wyoming() -> None:
    """Test that create_synthesizer returns the Wyoming synthesizer."""
    provider_cfg = config.ProviderSelection(
        asr_provider="wyoming",
        llm_provider="ollama",
        tts_provider="wyoming",
    )
    audio_output_cfg = config.AudioOutput(enable_tts=True)
    wyoming_tts_cfg = config.WyomingTTS(
        tts_wyoming_ip="localhost",
        tts_wyoming_port=1234,
    )
    openai_tts_cfg = config.OpenAITTS(tts_openai_model="tts-1", tts_openai_voice="alloy")
    kokoro_tts_cfg = config.KokoroTTS(
        tts_kokoro_model="tts-1",
        tts_kokoro_voice="alloy",
        tts_kokoro_host="http://localhost:8000/v1",
    )
    synthesizer = tts.create_synthesizer(
        provider_cfg,
        audio_output_cfg,
        wyoming_tts_cfg,
        openai_tts_cfg,
        kokoro_tts_cfg,
    )
    assert synthesizer.func == tts._synthesize_speech_wyoming  # type: ignore[attr-defined]


def test_create_synthesizer_kokoro() -> None:
    """Test that create_synthesizer returns the Kokoro synthesizer."""
    provider_cfg = config.ProviderSelection(
        asr_provider="wyoming",
        llm_provider="ollama",
        tts_provider="kokoro",
    )
    audio_output_cfg = config.AudioOutput(enable_tts=True)
    wyoming_tts_cfg = config.WyomingTTS(
        tts_wyoming_ip="localhost",
        tts_wyoming_port=1234,
    )
    openai_tts_cfg = config.OpenAITTS(tts_openai_model="tts-1", tts_openai_voice="alloy")
    kokoro_tts_cfg = config.KokoroTTS(
        tts_kokoro_model="tts-1",
        tts_kokoro_voice="alloy",
        tts_kokoro_host="http://localhost:8000/v1",
    )
    synthesizer = tts.create_synthesizer(
        provider_cfg,
        audio_output_cfg,
        wyoming_tts_cfg,
        openai_tts_cfg,
        kokoro_tts_cfg,
    )
    assert synthesizer.func == tts._synthesize_speech_kokoro  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_transcribe_audio_openai_no_key():
    """Test that transcribe_audio_openai fails without an API key."""
    with pytest.raises(ValueError, match="OpenAI API key is not set"):
        await transcribe_audio_openai(
            b"test audio",
            config.OpenAIASR(asr_openai_model="whisper-1", openai_api_key=None),
            MagicMock(),
        )


@pytest.mark.asyncio
async def test_synthesize_speech_openai_no_key():
    """Test that synthesize_speech_openai fails without an API key."""
    with pytest.raises(ValueError, match="OpenAI API key is not set"):
        await synthesize_speech_openai(
            "test text",
            config.OpenAITTS(
                tts_openai_model="tts-1",
                tts_openai_voice="alloy",
                openai_api_key=None,
            ),
            MagicMock(),
        )


@pytest.mark.asyncio
@patch("agent_cli.services._get_openai_client")
async def test_synthesize_speech_openai_custom_base_url(
    mock_openai_client: MagicMock,
) -> None:
    """Test synthesize_speech_openai with a custom base URL.

    Verifies that:
    1. The client is initialized with the base URL.
    2. No API key is required (dummy key is used/ignored).
    """
    mock_text = "test text"
    mock_logger = MagicMock()
    mock_client_instance = mock_openai_client.return_value
    mock_response = MagicMock()
    mock_response.content = b"custom url audio"
    mock_client_instance.audio.speech.create = AsyncMock(return_value=mock_response)

    # Config with base URL and NO API key
    openai_tts_cfg = config.OpenAITTS(
        tts_openai_model="tts-1",
        tts_openai_voice="alloy",
        tts_openai_base_url="http://my-custom-tts:8000/v1",
        openai_api_key=None,
    )

    result = await synthesize_speech_openai(mock_text, openai_tts_cfg, mock_logger)

    assert result == b"custom url audio"

    # Check client initialization
    # Should be called with base_url provided
    # API key might be "dummy-api-key" or whatever _get_openai_client defaults to if None passed
    mock_openai_client.assert_called_once()
    call_kwargs = mock_openai_client.call_args[1]
    assert call_kwargs["base_url"] == "http://my-custom-tts:8000/v1"
    # We expect None passed to the helper, which then handles the dummy key internally
    assert call_kwargs["api_key"] is None

    # Check that the logger info was called with the custom URL message
    mock_logger.info.assert_any_call(
        "Synthesizing speech with custom OpenAI-compatible endpoint: %s",
        "http://my-custom-tts:8000/v1",
    )


@pytest.mark.asyncio
@patch("agent_cli.services.tts.synthesize_speech_openai")
async def test_synthesize_speech_kokoro_delegates_to_openai(
    mock_synthesize_speech_openai: MagicMock,
) -> None:
    """Test that _synthesize_speech_kokoro delegates to synthesize_speech_openai."""
    mock_synthesize_speech_openai.return_value = b"kokoro audio"
    mock_logger = MagicMock()

    kokoro_tts_cfg = config.KokoroTTS(
        tts_kokoro_model="kokoro-v1",
        tts_kokoro_voice="af_bell",
        tts_kokoro_host="http://localhost:8880/v1",
    )

    result = await tts._synthesize_speech_kokoro(
        text="hello kokoro",
        kokoro_tts_cfg=kokoro_tts_cfg,
        logger=mock_logger,
    )

    assert result == b"kokoro audio"

    # Verify synthesize_speech_openai was called with mapped config
    mock_synthesize_speech_openai.assert_called_once()
    call_args = mock_synthesize_speech_openai.call_args
    assert call_args.kwargs["text"] == "hello kokoro"
    assert call_args.kwargs["logger"] == mock_logger

    openai_cfg_arg = call_args.kwargs["openai_tts_cfg"]
    assert isinstance(openai_cfg_arg, config.OpenAITTS)
    assert openai_cfg_arg.tts_openai_model == "kokoro-v1"
    assert openai_cfg_arg.tts_openai_voice == "af_bell"
    assert openai_cfg_arg.tts_openai_base_url == "http://localhost:8880/v1"
    # api_key should be optional/None since base_url is provided
    assert openai_cfg_arg.openai_api_key is None


# --- Tests for Gemini TTS ---


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "api_version", "returns_wav"),
    [
        ("gemini-3.8-flash-lite-tts", "v1beta", True),
        ("gemini-3.8-flash-tts", "v1beta", True),
        ("gemini-3.8-flash-lite-tts", "v1beta", False),
        ("gemini-2.5-flash-preview-tts", None, False),
    ],
)
@patch("agent_cli.services._get_gemini_client")
async def test_synthesize_speech_gemini(
    mock_get_gemini_client: MagicMock,
    model: str,
    api_version: str | None,
    returns_wav: bool,
) -> None:
    """Pass WAV through intact and wrap legacy PCM exactly once."""
    text = "Test text."
    pcm_data = b"\x01\x02" * 100
    wav_data = pcm_to_wav(pcm_data, sample_rate=24000)
    mock_response = MagicMock()
    mock_part = mock_response.candidates.__getitem__(0).content.parts.__getitem__(0)
    mock_part.inline_data.data = wav_data if returns_wav else pcm_data
    generate_content = AsyncMock(return_value=mock_response)
    mock_get_gemini_client.return_value.aio.models.generate_content = generate_content
    gemini_tts_cfg = config.GeminiTTS(
        tts_gemini_model=model,
        tts_gemini_voice="Puck",
        gemini_api_key="test_api_key",
    )

    with patch("agent_cli.services._gemini_types_module") as mock_types:
        result = await synthesize_speech_gemini(text, gemini_tts_cfg, MagicMock())

    assert result == wav_data
    with wave.open(BytesIO(result), "rb") as wav:
        assert (wav.getframerate(), wav.getsampwidth(), wav.getnchannels()) == (24000, 2, 1)
        assert wav.readframes(100) == pcm_data
    if api_version:
        mock_get_gemini_client.assert_called_once_with("test_api_key", api_version=api_version)
    else:
        mock_get_gemini_client.assert_called_once_with("test_api_key")
    types = mock_types.return_value
    types.PrebuiltVoiceConfig.assert_called_once_with(voice_name="Puck")
    types.GenerateContentConfig.assert_called_once_with(
        response_modalities=["AUDIO"],
        speech_config=types.SpeechConfig.return_value,
    )
    generate_content.assert_awaited_once_with(
        model=model,
        contents=text,
        config=types.GenerateContentConfig.return_value,
    )


@pytest.mark.asyncio
async def test_synthesize_speech_gemini_no_key() -> None:
    """Test that synthesize_speech_gemini fails without an API key."""
    with pytest.raises(ValueError, match="Gemini API key is not set"):
        await synthesize_speech_gemini(
            "test text",
            config.GeminiTTS(
                tts_gemini_model="gemini-2.5-flash-preview-tts",
                tts_gemini_voice="Kore",
                gemini_api_key=None,
            ),
            MagicMock(),
        )


def test_create_synthesizer_gemini() -> None:
    """Test that create_synthesizer returns the Gemini synthesizer."""
    provider_cfg = config.ProviderSelection(
        asr_provider="wyoming",
        llm_provider="ollama",
        tts_provider="gemini",
    )
    audio_output_cfg = config.AudioOutput(enable_tts=True)
    wyoming_tts_cfg = config.WyomingTTS(
        tts_wyoming_ip="localhost",
        tts_wyoming_port=1234,
    )
    openai_tts_cfg = config.OpenAITTS(tts_openai_model="tts-1", tts_openai_voice="alloy")
    kokoro_tts_cfg = config.KokoroTTS(
        tts_kokoro_model="tts-1",
        tts_kokoro_voice="alloy",
        tts_kokoro_host="http://localhost:8000/v1",
    )
    gemini_tts_cfg = config.GeminiTTS(
        tts_gemini_model="gemini-2.5-flash-preview-tts",
        tts_gemini_voice="Kore",
        gemini_api_key="test-key",
    )
    synthesizer = tts.create_synthesizer(
        provider_cfg,
        audio_output_cfg,
        wyoming_tts_cfg,
        openai_tts_cfg,
        kokoro_tts_cfg,
        gemini_tts_cfg,
    )
    assert synthesizer.func == tts._synthesize_speech_gemini  # type: ignore[attr-defined]
