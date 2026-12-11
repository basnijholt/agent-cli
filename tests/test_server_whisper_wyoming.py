"""Tests for the Wyoming Whisper server handler."""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from wyoming.asr import Transcribe
from wyoming.audio import AudioChunk, AudioStop
from wyoming.error import Error
from wyoming.info import Describe, Info

from agent_cli import constants
from agent_cli.server.whisper.backends.base import UnsupportedRequestError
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


class _ProxyError(Exception):
    """Stand-in for a Hub transport failure outside the OSError/httpx hierarchy."""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [None, OSError("offline"), _ProxyError("proxy rejected request")],
    ids=["metadata-available", "offline", "proxy-error"],
)
async def test_describe_uses_only_default_model_checkpoint_languages(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: Exception | None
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
    download = Mock(return_value=str(config), side_effect=failure)
    monkeypatch.setitem(sys.modules, "huggingface_hub", SimpleNamespace(hf_hub_download=download))
    handler = WyomingWhisperHandler(registry, MagicMock(), MagicMock())
    with patch.object(handler, "write_event", new_callable=AsyncMock) as write:
        assert await handler.handle_event(Describe().event()) is True

    models = Info.from_event(write.call_args.args[0]).asr[0].models
    assert [(entry.name, entry.languages) for entry in models] == [
        (model, languages if failure is None else [])
    ]
    download.assert_called_once_with(
        model, "processor_config.json", cache_dir=tmp_path, etag_timeout=3
    )
    assert not registry.get_manager().is_loaded


@pytest.mark.asyncio
@pytest.mark.parametrize("repo_id", [None, "primeline/whisper-large-v3-german"])
async def test_describe_preserves_whisper_languages_without_processor_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo_id: str | None
) -> None:
    """Whisper snapshots and fine-tunes need not provide processor_config.json."""
    if repo_id is None:
        (tmp_path / "config.json").write_text('{"model_type": "whisper"}', encoding="utf-8")
        (tmp_path / "generation_config.json").write_text(
            '{"lang_to_id": {"<|en|>": 50259}}', encoding="utf-8"
        )
    model = repo_id or str(tmp_path)
    download = Mock(side_effect=FileNotFoundError("processor_config.json"))
    monkeypatch.setitem(sys.modules, "huggingface_hub", SimpleNamespace(hf_hub_download=download))
    registry = create_whisper_registry()
    registry.register(WhisperModelConfig(model_name=model, backend_type="transformers"))
    handler = WyomingWhisperHandler(registry, MagicMock(), MagicMock())
    with patch.object(handler, "write_event", new_callable=AsyncMock) as write:
        assert await handler.handle_event(Describe().event()) is True

    models = Info.from_event(write.call_args.args[0]).asr[0].models
    assert [(entry.name, entry.languages) for entry in models] == [(model, WHISPER_LANGUAGE_CODES)]
    if repo_id is None:
        download.assert_not_called()
    else:
        download.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (UnsupportedRequestError("Supported languages: en, uk"), "Supported languages: en, uk"),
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
