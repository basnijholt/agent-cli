"""Tests for the Wyoming Whisper server handler."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from huggingface_hub.errors import LocalEntryNotFoundError
from wyoming.asr import Transcribe
from wyoming.audio import AudioChunk, AudioStop
from wyoming.error import Error
from wyoming.info import Describe, Info

from agent_cli import constants
from agent_cli.server.whisper.backends.base import (
    IncompatibleDependencyError,
    UnsupportedRequestError,
)
from agent_cli.server.whisper.backends.transformers import get_checkpoint_languages
from agent_cli.server.whisper.languages import WHISPER_LANGUAGE_CODES
from agent_cli.server.whisper.model_manager import WhisperModelConfig
from agent_cli.server.whisper.model_registry import create_whisper_registry
from agent_cli.server.whisper.wyoming_handler import WyomingWhisperHandler

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.asyncio
async def test_audio_chunks_are_accumulated_in_place() -> None:
    """Long streams should not copy the complete audio buffer per chunk."""
    handler = WyomingWhisperHandler(MagicMock(), MagicMock(), MagicMock())
    audio_buffer = handler._audio_bytes

    for audio in (b"first", b"second"):
        event = AudioChunk(audio=audio, **constants.WYOMING_AUDIO_CONFIG).event()
        assert await handler.handle_event(event) is True

    assert handler._audio_bytes is audio_buffer
    assert handler._audio_bytes == b"firstsecond"


@pytest.mark.asyncio
async def test_describe_uses_only_default_model_checkpoint_languages(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Home Assistant must not see other models' languages when using Cohere."""
    model = "CohereLabs/cohere-transcribe-2.0-nano"
    registry = create_whisper_registry(default_model=model)
    registry.register(WhisperModelConfig(model_name="large-v3", backend_type="transformers"))
    registry.register(
        WhisperModelConfig(model_name=model, backend_type="transformers", cache_dir=tmp_path)
    )
    languages = ["en", "uk"]  # A future checkpoint may add languages.
    config = tmp_path / "processor_config.json"
    config.write_text(
        json.dumps({"prompt_slots": {"language": {"values": languages}}}), encoding="utf-8"
    )
    download = Mock(return_value=str(config))
    monkeypatch.setattr("huggingface_hub.hf_hub_download", download)
    handler = WyomingWhisperHandler(registry, MagicMock(), MagicMock())
    with patch.object(handler, "write_event", new_callable=AsyncMock) as write:
        assert await handler.handle_event(Describe().event()) is True

    models = Info.from_event(write.call_args.args[0]).asr[0].models
    assert [(entry.name, entry.languages) for entry in models] == [(model, languages)]
    download.assert_called_once_with(
        model, "processor_config.json", cache_dir=tmp_path, local_files_only=True
    )
    assert not registry.get_manager().is_loaded


_COHERE_CODES = ["ar", "de", "el", "en", "es", "fr", "it", "ja", "ko", "nl", "pl", "pt", "vi", "zh"]


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("CohereLabs/cohere-transcribe-2.0", _COHERE_CODES),
        ("CohereLabs/cohere-transcribe-2.0-nano", _COHERE_CODES),
        ("CohereLabs/cohere-transcribe-2.9", []),
        ("primeline/whisper-large-v3-german", None),
        ("Qwen/Qwen3-ASR-1.7B-hf", None),
    ],
)
def test_checkpoint_languages_on_cache_miss(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, model: str, expected: list[str] | None
) -> None:
    """Discovery must not fetch metadata or lose official Cohere languages on startup."""
    download = Mock(side_effect=LocalEntryNotFoundError("processor_config.json not cached"))
    monkeypatch.setattr("huggingface_hub.hf_hub_download", download)

    assert get_checkpoint_languages(model, tmp_path) == expected
    download.assert_called_once_with(
        model, "processor_config.json", cache_dir=tmp_path, local_files_only=True
    )


@pytest.mark.asyncio
async def test_describe_preserves_whisper_languages_without_processor_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Local Whisper checkpoints need not provide processor_config.json."""
    model = str(tmp_path)
    download = Mock()
    monkeypatch.setattr("huggingface_hub.hf_hub_download", download)
    registry = create_whisper_registry()
    registry.register(WhisperModelConfig(model_name=model, backend_type="transformers"))
    handler = WyomingWhisperHandler(registry, MagicMock(), MagicMock())
    with patch.object(handler, "write_event", new_callable=AsyncMock) as write:
        assert await handler.handle_event(Describe().event()) is True

    models = Info.from_event(write.call_args.args[0]).asr[0].models
    assert [(entry.name, entry.languages) for entry in models] == [(model, WHISPER_LANGUAGE_CODES)]
    download.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (UnsupportedRequestError("Supported languages: en, uk"), "Supported languages: en, uk"),
        (
            IncompatibleDependencyError("Upgrade to transformers>=5.27.0."),
            "Upgrade to transformers>=5.27.0.",
        ),
        (RuntimeError("internal details"), "Transcription failed."),
    ],
)
async def test_audio_stop_reports_transcription_errors(failure: Exception, message: str) -> None:
    """A rejected language or backend failure is not a successful empty transcript."""
    registry = create_whisper_registry()
    registry.register(
        WhisperModelConfig(
            model_name="CohereLabs/cohere-transcribe-2.0", backend_type="transformers"
        )
    )
    handler = WyomingWhisperHandler(registry, MagicMock(), MagicMock())
    with (
        patch.object(handler, "write_event", new_callable=AsyncMock) as write,
        patch.object(registry.get_manager(), "transcribe", side_effect=failure) as transcribe,
    ):
        await handler.handle_event(Transcribe(language="ru").event())
        await handler.handle_event(
            AudioChunk(audio=b"\x00\x00", **constants.WYOMING_AUDIO_CONFIG).event()
        )
        assert await handler.handle_event(AudioStop().event()) is False

    assert transcribe.call_args.kwargs["language"] == "ru"
    write.assert_awaited_once_with(Error(text=message).event())
