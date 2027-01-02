"""Tests for the transformers Whisper backend helpers."""

from __future__ import annotations

import asyncio
import io
import sys
import traceback
import wave
import weakref
from concurrent.futures import Future
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import Mock, patch

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator
    from concurrent.futures import ProcessPoolExecutor

from agent_cli.server.whisper.backends import audio as audio_preparation
from agent_cli.server.whisper.backends import transformers as backend
from agent_cli.server.whisper.backends.base import (
    BackendConfig,
    IncompatibleDependencyError,
    InvalidAudioError,
)


class _FakeTemplateError(Exception):
    """Stand-in for Jinja2's TemplateError without needing the inference extra."""


class _FakeLoadedModel:
    """Minimal model double for exercising backend model selection."""

    def __init__(self) -> None:
        self.generation_config = SimpleNamespace(max_length=512)

    def to(self, device: str) -> None:
        self.device = device

    def eval(self) -> None:
        self.is_eval = True


class _FakeTensor:
    def __init__(self, values: list[list[float | int]]) -> None:
        self.values = values
        self.shape = (len(values), len(values[0]))

    def to(self, *_args: object, **_kwargs: object) -> _FakeTensor:
        return self

    def __getitem__(self, key: tuple[slice, slice]) -> _FakeTensor:
        rows, columns = key
        return _FakeTensor([row[columns] for row in self.values[rows]])

    def tolist(self) -> list[list[float | int]]:
        return self.values


def test_download_model_resolves_alias(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Ensure download uses resolved model names and honors cache_dir."""
    calls: dict[str, object] = {}

    def snapshot_download(*, repo_id: str, cache_dir: str | None = None) -> None:
        calls["repo_id"] = repo_id
        calls["cache_dir"] = cache_dir

    monkeypatch.setitem(
        sys.modules,
        "huggingface_hub",
        SimpleNamespace(snapshot_download=snapshot_download),
    )

    resolved = backend.download_model("tiny", cache_dir=tmp_path)
    assert resolved == "openai/whisper-tiny"
    assert calls["repo_id"] == "openai/whisper-tiny"
    assert calls["cache_dir"] == str(tmp_path)


def test_download_model_preserves_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure explicit repo IDs are passed through unchanged."""
    calls: dict[str, object] = {}

    def snapshot_download(*, repo_id: str, cache_dir: str | None = None) -> None:
        calls["repo_id"] = repo_id
        calls["cache_dir"] = cache_dir

    monkeypatch.setitem(
        sys.modules,
        "huggingface_hub",
        SimpleNamespace(snapshot_download=snapshot_download),
    )

    resolved = backend.download_model("custom/whisper")
    assert resolved == "custom/whisper"
    assert calls["repo_id"] == "custom/whisper"
    assert calls["cache_dir"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [RuntimeError, asyncio.CancelledError])
async def test_failed_load_shuts_down_executor(error_type: type[BaseException]) -> None:
    """A failed or cancelled load must not leave the backend marked as loaded."""
    whisper_backend = backend.TransformersWhisperBackend(BackendConfig(model_name="tiny"))
    failed_load: Future[str] = Future()
    failed_load.set_exception(error_type("model load failed"))

    with patch.object(backend, "ProcessPoolExecutor", autospec=True) as pool:
        executor = pool.return_value
        executor.submit.return_value = failed_load
        with pytest.raises(error_type, match="model load failed"):
            await whisper_backend.load()

    assert not whisper_backend.is_loaded
    assert whisper_backend.device is None
    executor.shutdown.assert_called_once_with(wait=False, cancel_futures=True)


def test_load_qwen3_asr_uses_multimodal_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Qwen3-ASR must not be loaded through the speech-seq2seq auto class."""
    calls: dict[str, object] = {}

    class AutoConfig:
        @staticmethod
        def from_pretrained(model_name: str, **kwargs: object) -> SimpleNamespace:
            calls["config"] = (model_name, kwargs)
            return SimpleNamespace(model_type="qwen3_asr")

    class AutoProcessor:
        @staticmethod
        def from_pretrained(model_name: str, **kwargs: object) -> object:
            calls["processor"] = (model_name, kwargs)
            return object()

    class AutoModelForMultimodalLM:
        @staticmethod
        def from_pretrained(model_name: str, **kwargs: object) -> _FakeLoadedModel:
            calls["multimodal_model"] = (model_name, kwargs)
            return _FakeLoadedModel()

    class AutoModelForSpeechSeq2Seq:
        @staticmethod
        def from_pretrained(_model_name: str, **_kwargs: object) -> object:
            raise AssertionError

    fake_torch = SimpleNamespace(
        backends=SimpleNamespace(mps=SimpleNamespace(is_available=lambda: False)),
        cuda=SimpleNamespace(is_available=lambda: False),
        float16="float16",
        float32="float32",
    )
    fake_transformers = SimpleNamespace(
        AutoConfig=AutoConfig,
        AutoModelForMultimodalLM=AutoModelForMultimodalLM,
        AutoModelForSpeechSeq2Seq=AutoModelForSpeechSeq2Seq,
        AutoProcessor=AutoProcessor,
    )
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setitem(sys.modules, "transformers", fake_transformers)
    monkeypatch.setattr(backend, "_state", backend._SubprocessState())
    monkeypatch.setattr(backend, "set_process_title", lambda _title: None)

    device = backend._load_model_in_subprocess(
        "Qwen/Qwen3-ASR-1.7B-hf",
        "auto",
        None,
        False,
    )

    assert device == "cpu"
    assert calls["multimodal_model"][0] == "Qwen/Qwen3-ASR-1.7B-hf"  # type: ignore[index]
    assert backend._state.is_qwen3_asr is True


@pytest.mark.parametrize(
    ("config_error", "unsupported_cohere"),
    [
        (ValueError("Unsupported model type cohere_asr_v2"), True),
        (KeyError("cohere_asr_v2"), True),
        (ValueError("Invalid model configuration"), False),
        (KeyError("model_type"), False),
    ],
)
def test_load_model_config_error(
    monkeypatch: pytest.MonkeyPatch,
    config_error: ValueError | KeyError,
    unsupported_cohere: bool,
) -> None:
    """Report unsupported cohere_asr_v2 even without the newer multimodal class."""
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace())
    monkeypatch.setitem(
        sys.modules,
        "transformers",
        SimpleNamespace(
            AutoConfig=SimpleNamespace(from_pretrained=Mock(side_effect=config_error)),
            AutoModelForSpeechSeq2Seq=object(),
            AutoProcessor=object(),
        ),
    )
    monkeypatch.setattr(backend, "set_process_title", lambda _title: None)

    error_type = IncompatibleDependencyError if unsupported_cohere else type(config_error)
    with pytest.raises(error_type) as raised:
        backend._load_model_in_subprocess("CohereLabs/cohere-transcribe-2.0", "cpu", None, False)

    if unsupported_cohere:
        assert raised.value.__cause__ is config_error
        message = str(raised.value)
        assert "transformers>=5.27.0" in message
        assert "torch>=2.6" in message
        assert "jinja2>=3.1.6" in message
        assert 'pip install -U "agent-cli[whisper-transformers]"' in message
    else:
        assert raised.value is config_error


@pytest.mark.parametrize(
    ("model_name", "model_type", "expects_remote_code", "device", "bf16_supported", "dtype"),
    [
        ("openai/whisper-tiny", "whisper", False, "auto", None, "float32"),
        ("CohereLabs/cohere-transcribe-03-2026", "cohere_asr", True, "auto", None, "float32"),
        ("CohereLabs/cohere-transcribe-2.0", "cohere_asr_v2", False, "cuda:0", True, "bfloat16"),
        ("CohereLabs/cohere-transcribe-2.0", "cohere_asr_v2", False, "cuda", False, "float16"),
        ("CohereLabs/cohere-transcribe-2.0-nano", "cohere_asr_v2", False, "mps", None, "float16"),
        ("CohereLabs/cohere-transcribe-2.0-nano", "cohere_asr_v2", False, "cpu", None, "float32"),
    ],
)
def test_load_non_qwen_models_preserves_speech_seq2seq_path(
    monkeypatch: pytest.MonkeyPatch,
    model_name: str,
    model_type: str,
    expects_remote_code: bool,
    device: str,
    bf16_supported: bool | None,
    dtype: str,
) -> None:
    """Load Whisper and both Cohere generations through the speech-seq2seq auto class."""
    config = SimpleNamespace(model_type=model_type)
    config_kwargs_seen: dict[str, object] = {}
    model_kwargs_seen: dict[str, object] = {}

    class AutoConfig:
        @staticmethod
        def from_pretrained(name: str, **kwargs: object) -> SimpleNamespace:
            assert name == model_name
            config_kwargs_seen.update(kwargs)
            return config

    class AutoProcessor:
        @staticmethod
        def from_pretrained(name: str, **kwargs: object) -> object:
            assert name == model_name
            assert kwargs["trust_remote_code"] is expects_remote_code
            return object()

    class AutoModelForSpeechSeq2Seq:
        @staticmethod
        def from_pretrained(name: str, **kwargs: object) -> _FakeLoadedModel:
            assert name == model_name
            model_kwargs_seen.update(kwargs)
            return _FakeLoadedModel()

    class AutoModelForMultimodalLM:
        @staticmethod
        def from_pretrained(_name: str, **_kwargs: object) -> object:
            raise AssertionError

    fake_torch = SimpleNamespace(
        backends=SimpleNamespace(mps=SimpleNamespace(is_available=lambda: False)),
        cuda=SimpleNamespace(is_available=lambda: False),
        float16="float16",
        float32="float32",
    )
    if bf16_supported is not None:
        fake_torch.cuda.is_bf16_supported = lambda: bf16_supported
        fake_torch.bfloat16 = "bfloat16"
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setitem(
        sys.modules,
        "transformers",
        SimpleNamespace(
            AutoConfig=AutoConfig,
            AutoModelForMultimodalLM=AutoModelForMultimodalLM,
            AutoModelForSpeechSeq2Seq=AutoModelForSpeechSeq2Seq,
            AutoProcessor=AutoProcessor,
        ),
    )
    monkeypatch.setattr(backend, "_state", backend._SubprocessState())
    monkeypatch.setattr(backend, "set_process_title", lambda _title: None)

    backend._load_model_in_subprocess(model_name, device, None, False)

    assert config_kwargs_seen["trust_remote_code"] is expects_remote_code
    assert model_kwargs_seen["config"] is config
    assert model_kwargs_seen["dtype"] == backend._state.dtype == dtype
    assert model_kwargs_seen["trust_remote_code"] is expects_remote_code
    assert backend._state.is_cohere_asr is expects_remote_code
    assert backend._state.is_qwen3_asr is False
    is_cohere_asr_v2 = model_type == "cohere_asr_v2"
    assert backend._state.is_cohere_asr_v2 is is_cohere_asr_v2
    assert backend._state.model.generation_config.max_length == (None if is_cohere_asr_v2 else 512)


@pytest.mark.parametrize(
    ("device", "native_bf16_device", "dtype"),
    [
        pytest.param("cuda:1", "cuda:1", "bfloat16", id="native-bf16"),
        pytest.param("cuda:1", "cuda:0", "float16", id="emulation-only"),
        pytest.param("cuda", "cuda:0", "bfloat16", id="implicit-device"),
    ],
)
def test_load_cohere_v2_uses_native_bf16_on_selected_cuda_device(
    monkeypatch: pytest.MonkeyPatch,
    device: str,
    native_bf16_device: str,
    dtype: str,
) -> None:
    """Probe the selected GPU, not a different current GPU or emulated support."""
    current_device = "cuda:0"
    probes: list[tuple[str, bool]] = []

    @contextmanager
    def cuda_device(device: str) -> Iterator[None]:
        nonlocal current_device
        previous_device = current_device
        current_device = device
        try:
            yield
        finally:
            current_device = previous_device

    def is_bf16_supported(*, including_emulation: bool = True) -> bool:
        probes.append((current_device, including_emulation))
        return including_emulation or current_device == native_bf16_device

    cuda = SimpleNamespace(device=cuda_device, is_bf16_supported=is_bf16_supported)
    load_model = Mock(return_value=_FakeLoadedModel())
    config = SimpleNamespace(model_type="cohere_asr_v2")
    monkeypatch.setitem(
        sys.modules,
        "torch",
        SimpleNamespace(cuda=cuda, float16="float16", bfloat16="bfloat16"),
    )
    monkeypatch.setitem(
        sys.modules,
        "transformers",
        SimpleNamespace(
            AutoConfig=SimpleNamespace(from_pretrained=Mock(return_value=config)),
            AutoModelForSpeechSeq2Seq=SimpleNamespace(from_pretrained=load_model),
            AutoProcessor=SimpleNamespace(from_pretrained=Mock()),
        ),
    )
    monkeypatch.setattr(backend, "_state", backend._SubprocessState())
    monkeypatch.setattr(backend, "set_process_title", lambda _title: None)

    backend._load_model_in_subprocess("CohereLabs/cohere-transcribe-2.0", device, None, False)

    assert load_model.call_args.kwargs["dtype"] == dtype
    assert probes == [("cuda:0" if device == "cuda" else device, False)]
    assert current_device == "cuda:0"


def test_transcribe_qwen3_asr_returns_parsed_transcription(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Qwen3-ASR should receive request hints and return its parsed output."""
    audio_input = object()

    class Processor:
        def apply_transcription_request(
            self,
            *,
            audio: object,
            language: str | None,
            prompt: str | None,
        ) -> dict[str, _FakeTensor]:
            if audio is not audio_input or language != "en" or prompt != "Vocabulary: Agent CLI":
                return {"input_ids": _FakeTensor([[99]])}
            return {
                "input_ids": _FakeTensor([[1, 2, 3]]),
                "input_features": _FakeTensor([[0.25]]),
            }

        def decode(
            self,
            generated_ids: _FakeTensor,
            *,
            return_format: str,
        ) -> list[dict[str, str]]:
            if generated_ids.tolist() != [[41, 42]] or return_format != "parsed":
                return [{"language": "Wrong", "transcription": "Wrong"}]
            return [{"language": "English", "transcription": "Agent CLI"}]

    class Model:
        generation_config = SimpleNamespace(eos_token_id=[42, 99])

        def generate(self, **inputs: _FakeTensor | int | bool) -> _FakeTensor:
            assert inputs["max_new_tokens"] == 2
            return _FakeTensor([[1, 2, 3, 41, 42]])

    monkeypatch.setitem(
        sys.modules,
        "torch",
        SimpleNamespace(inference_mode=nullcontext),
    )
    monkeypatch.setattr(
        backend,
        "_state",
        backend._SubprocessState(
            model=Model(),
            processor=Processor(),
            dtype="float32",
            device="cpu",
            is_qwen3_asr=True,
        ),
    )

    result = backend._transcribe_qwen3_asr(
        audio_array=audio_input,
        effective_language="en",
        task="transcribe",
        initial_prompt="Vocabulary: Agent CLI",
        duration=1.5,
        max_new_tokens=2,
    )

    assert result == {
        "text": "Agent CLI",
        "language": "English",
        "language_probability": 1.0,
        "duration": 1.5,
        "segments": [],
        "supports_segments": False,
    }


def test_transcribe_qwen3_asr_rejects_truncated_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Qwen3-ASR must not return partial text when generation exhausts its limit."""

    class Processor:
        def apply_transcription_request(self, **_kwargs: object) -> dict[str, _FakeTensor]:
            return {"input_ids": _FakeTensor([[1, 2, 3]])}

        def decode(self, *_args: object, **_kwargs: object) -> list[dict[str, str]]:
            raise AssertionError

    class Model:
        def generate(self, **_kwargs: object) -> _FakeTensor:
            return _FakeTensor([[1, 2, 3, 41, 42]])

    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(inference_mode=nullcontext))
    monkeypatch.setattr(
        backend,
        "_state",
        backend._SubprocessState(
            model=Model(),
            processor=Processor(),
            dtype="float32",
            device="cpu",
            is_qwen3_asr=True,
        ),
    )

    with pytest.raises(backend.TranscriptionTruncatedError, match="max_new_tokens=2"):
        backend._transcribe_qwen3_asr(
            audio_array=object(),
            effective_language=None,
            task="transcribe",
            initial_prompt=None,
            duration=180.0,
            max_new_tokens=2,
        )


def test_transcribe_qwen3_asr_rejects_translation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Qwen3-ASR should reject translation before invoking its processor."""

    class Processor:
        def apply_transcription_request(self, **_kwargs: object) -> object:
            raise AssertionError

    monkeypatch.setitem(
        sys.modules,
        "torch",
        SimpleNamespace(inference_mode=nullcontext),
    )
    monkeypatch.setattr(
        backend,
        "_state",
        backend._SubprocessState(processor=Processor()),
    )

    with pytest.raises(backend.UnsupportedRequestError, match="Translation is not supported"):
        backend._transcribe_qwen3_asr(
            audio_array=object(),
            effective_language=None,
            task="translate",
            initial_prompt=None,
            duration=1.0,
            max_new_tokens=4096,
        )


@pytest.fixture
def cohere_asr_v2(monkeypatch: pytest.MonkeyPatch) -> backend._SubprocessState:
    """Prepare the native adapter with doubles for the processor and model."""
    state = backend._SubprocessState(
        model=Mock(generation_config=SimpleNamespace(eos_token_id=[8, 9])),
        processor=Mock(),
        dtype="float32",
        device="cpu",
        is_cohere_asr_v2=True,
    )
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(inference_mode=nullcontext))
    monkeypatch.setitem(sys.modules, "jinja2", SimpleNamespace(TemplateError=_FakeTemplateError))
    monkeypatch.setattr(backend, "_state", state)
    return state


@pytest.mark.parametrize(("language", "normalized"), [(None, None), ("  ", None), (" JA ", "ja")])
def test_transcribe_cohere_asr_v2_reassembles_chunks(
    cohere_asr_v2: backend._SubprocessState,
    language: str | None,
    normalized: str | None,
) -> None:
    """A chunk padded after EOS is complete; decoding still needs its decoder prompt."""
    model, processor = cohere_asr_v2.model, cohere_asr_v2.processor
    audio = object()
    chunk_index = [(0, 0), (0, 1)]
    decoder_input_ids = _FakeTensor([[1, 2], [1, 2]])
    input_features = _FakeTensor([[0.5], [0.25]])
    processor.apply_transcription_request.return_value = {
        "decoder_input_ids": decoder_input_ids,
        "input_features": input_features,
        "audio_chunk_index": chunk_index,
    }
    output_ids = _FakeTensor([[1, 2, 9, 0, 0], [1, 2, 3, 4, 8]])
    model.generate.return_value = output_ids
    processor.decode.return_value = [" Agent CLI "]

    result = backend._transcribe_cohere_asr_v2(
        audio_array=audio,
        effective_language=language,
        task="transcribe",
        duration=40.0,
        max_new_tokens=3,
    )

    processor.apply_transcription_request.assert_called_once_with(audio=audio, language=normalized)
    model.generate.assert_called_once_with(
        decoder_input_ids=decoder_input_ids,
        input_features=input_features,
        max_new_tokens=3,
        do_sample=False,
    )
    processor.decode.assert_called_once_with(
        output_ids, skip_special_tokens=True, audio_chunk_index=chunk_index
    )
    assert result == {
        "text": "Agent CLI",
        "language": normalized or "unknown",
        "language_probability": 1.0 if normalized else 0.0,
        "duration": 40.0,
        "segments": [],
        "supports_segments": False,
    }


@pytest.mark.parametrize("aligner", ["works", "missing"])
def test_transcribe_cohere_asr_v2_returns_word_times(
    cohere_asr_v2: backend._SubprocessState,
    aligner: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Word times come from the same decode, and a failing aligner never costs the transcript.

    `align_word_timestamps` takes one transcript per chunk plus the chunk index and returns one dict
    per audio (transformers 5.27, `processing_cohere_asr_v2.py`).
    """
    model, processor = cohere_asr_v2.model, cohere_asr_v2.processor
    chunk_index = [(0, 0), (0, 1)]
    processor.apply_transcription_request.return_value = {
        "decoder_input_ids": _FakeTensor([[1], [1]]),
        "attention_mask": "mask",
        "audio_chunk_index": chunk_index,
    }
    output = SimpleNamespace(
        sequences=_FakeTensor([[1, 3, 9], [1, 4, 9]]),
        alignment_logits="logits",
    )
    model.generate.return_value = output
    processor.decode.side_effect = lambda _ids, **kwargs: (
        ["Agent CLI"] if "audio_chunk_index" in kwargs else ["Agent", "CLI"]
    )
    processor.align_word_timestamps.return_value = [
        {
            "chunks": [
                {"text": "Agent", "timestamp": (0.1, 0.5)},
                {"text": "CLI", "timestamp": (35.2, 35.9)},
            ],
        },
    ]
    if aligner == "missing":
        processor.align_word_timestamps.side_effect = ImportError("torchaudio")

    result = backend._transcribe_cohere_asr_v2(
        audio_array=object(),
        effective_language="en",
        task="transcribe",
        duration=40.0,
        max_new_tokens=3,
        word_timestamps=True,
    )

    assert model.generate.call_args.kwargs["return_alignment_logits"] is True
    processor.align_word_timestamps.assert_called_once_with(
        ["Agent", "CLI"], "logits", "mask", language="en", audio_chunk_index=chunk_index
    )
    assert result["text"] == "Agent CLI"
    assert result["words"] == (
        [
            {"word": "Agent", "start": 0.1, "end": 0.5},
            {"word": "CLI", "start": 35.2, "end": 35.9},
        ]
        if aligner == "works"
        else []
    )
    assert ("install the build that matches your torch" in caplog.text) is (aligner == "missing")


@pytest.mark.parametrize(("eos_token_id", "last_token"), [(9, 5), ([8, 9], 5), (None, 8)])
def test_transcribe_cohere_asr_v2_rejects_unfinished_chunk(
    cohere_asr_v2: backend._SubprocessState,
    eos_token_id: int | list[int] | None,
    last_token: int,
) -> None:
    """EOS in another chunk or in the prompt cannot mark an unfinished chunk complete."""
    model, processor = cohere_asr_v2.model, cohere_asr_v2.processor
    model.generation_config.eos_token_id = eos_token_id
    processor.apply_transcription_request.return_value = {
        "decoder_input_ids": _FakeTensor([[1, 9], [1, 9]]),
    }
    model.generate.return_value = _FakeTensor([[1, 9, 9, 0, 0], [1, 9, 3, 4, last_token]])

    with pytest.raises(backend.TranscriptionTruncatedError, match="max_new_tokens=3"):
        backend._transcribe_cohere_asr_v2(
            audio_array=object(),
            effective_language=None,
            task="transcribe",
            duration=40.0,
            max_new_tokens=3,
        )
    processor.decode.assert_not_called()


@pytest.mark.parametrize("task", ["translate", "transcribe"])
def test_transcribe_cohere_asr_v2_reports_unsupported_request(
    cohere_asr_v2: backend._SubprocessState,
    task: str,
) -> None:
    """Report either the translation restriction or the processor's language error."""
    apply_request = cohere_asr_v2.processor.apply_transcription_request
    language_error = "Unsupported language 'xx'; supported languages: en, ja."
    apply_request.side_effect = _FakeTemplateError(language_error)
    expected = (
        language_error
        if task == "transcribe"
        else "Translation is not supported by Cohere Transcribe 2.0."
    )

    with pytest.raises(backend.UnsupportedRequestError) as exc_info:
        backend._transcribe_cohere_asr_v2(
            audio_array=object(),
            effective_language="xx",
            task=task,
            duration=1.0,
            max_new_tokens=4096,
        )
    assert str(exc_info.value) == expected
    if task == "translate":
        apply_request.assert_not_called()
    cohere_asr_v2.model.generate.assert_not_called()


@pytest.mark.parametrize("adapter", ["qwen3_asr", "cohere_asr_v2"])
def test_transcribe_dispatches_to_native_adapter(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    adapter: str,
) -> None:
    """Native processors should get 16 kHz mono audio even for non-16-bit WAVs."""
    wav_path = tmp_path / "24-bit.wav"
    with wave.open(str(wav_path), "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(3)
        wav_file.setframerate(2)
        wav_file.writeframes(b"\x00\x00\x00")

    state = backend._SubprocessState(model=object(), processor=object())
    setattr(state, f"is_{adapter}", True)
    monkeypatch.setattr(backend, "_state", state)
    monkeypatch.setattr(backend, "_read_wav_audio", Mock(side_effect=AssertionError))
    audio = object()
    load = Mock(return_value=(audio, 16000))
    monkeypatch.setitem(sys.modules, "librosa", SimpleNamespace(load=load))
    transcribe = Mock(return_value={"text": "native ASR"})
    monkeypatch.setattr(backend, f"_transcribe_{adapter}", transcribe)

    result = backend._transcribe_in_subprocess(
        {
            "wav_path": str(wav_path),
            "task": "transcribe",
            "initial_prompt": "Agent CLI",
            "max_new_tokens": 2048,
        },
    )

    load.assert_called_once_with(str(wav_path), sr=16000, mono=True)
    transcribe.assert_called_once_with(
        audio_array=audio,
        effective_language=None,
        task="transcribe",
        duration=0.5,
        max_new_tokens=2048,
        **(
            {"initial_prompt": "Agent CLI"}
            if adapter == "qwen3_asr"
            else {"word_timestamps": False}
        ),
    )
    assert result == {"text": "native ASR"}


@pytest.mark.parametrize("device", ["cuda", "cuda:0", "cpu", "mps"])
@pytest.mark.parametrize(
    "failure", [None, "direct", "interrupt", "cause", "context", "group", "cycle"]
)
def test_transcription_releases_unused_cuda_buffers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    device: str,
    failure: str | None,
) -> None:
    """A completed or failed request must not retain CUDA's peak working set.

    PyTorch's caching allocator keeps freed tensor storage reserved until
    empty_cache(), which releases unused storage without unloading live tensors:
    https://docs.pytorch.org/docs/stable/notes/cuda.html#memory-management
    The small allocator double models that external boundary without a GPU.
    """

    class Buffer:
        def __init__(self, size: int) -> None:
            self.size = size

    class Allocator:
        def __init__(self) -> None:
            self.live: weakref.WeakSet[Buffer] = weakref.WeakSet()
            self.reserved = 0

        def allocate(self, size: int) -> Buffer:
            buffer = Buffer(size)
            self.live.add(buffer)
            self.reserved += size
            return buffer

        def empty_cache(self) -> None:
            if not device.startswith("cuda"):
                pytest.fail("CPU/MPS transcription must not initialize CUDA")
            self.reserved = sum(buffer.size for buffer in self.live)

    allocator = Allocator()
    weights = allocator.allocate(100)
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(cuda=allocator))
    monkeypatch.setattr(
        backend,
        "_state",
        backend._SubprocessState(
            model=weights,
            processor=object(),
            device=device,
            is_qwen3_asr=True,
        ),
    )
    wav_path = tmp_path / "request.wav"
    with wave.open(str(wav_path), "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(16000)
        wav_file.writeframes(b"\x00\x00")
    monkeypatch.setattr(backend, "_load_qwen_audio", lambda _: object())

    def infer_inner() -> dict[str, object]:
        temporary = allocator.allocate(900)
        if failure:
            # Its traceback holds `temporary` until the worker clears frame locals.
            message = "inference failed"
            error_type = KeyboardInterrupt if failure == "interrupt" else RuntimeError
            raise error_type(message)
        return {"text": "transcribed", "working_set": temporary.size}

    def infer(**_kwargs: object) -> dict[str, object]:
        try:
            return infer_inner()
        except RuntimeError as exc:
            message = "inference failed"
            if failure == "cause":
                raise ValueError(message) from exc
            if failure == "context":
                raise ValueError(message) from None
            if failure == "group":
                raise ExceptionGroup(message, [exc]) from None
            if failure == "cycle":
                wrapped = ValueError(message)
                exc.__cause__ = wrapped
                raise wrapped from exc
            raise

    monkeypatch.setattr(backend, "_transcribe_qwen3_asr", infer)
    if failure:
        with pytest.raises(BaseException, match="inference failed") as error:
            backend._transcribe_in_subprocess({"wav_path": str(wav_path)})
        assert "infer" in [frame.name for frame in traceback.extract_tb(error.value.__traceback__)]
    else:
        assert backend._transcribe_in_subprocess({"wav_path": str(wav_path)}) == {
            "text": "transcribed",
            "working_set": 900,
        }

    assert allocator.reserved == (100 if device.startswith("cuda") else 1000)
    assert backend._state.model is weights


def _create_test_wav() -> bytes:
    """Create a tiny valid 16kHz mono 16-bit WAV file."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(16000)
        wav_file.writeframes(b"\x00\x00" * 160)
    return buffer.getvalue()


async def _transcribe_capturing_wav(audio: bytes, source_filename: str | None) -> bytes:
    """Run the backend against a stub executor and return the bytes it wrote to disk."""
    whisper_backend = backend.TransformersWhisperBackend(BackendConfig(model_name="tiny"))
    whisper_backend._executor = cast("ProcessPoolExecutor", object())
    written: dict[str, bytes] = {}

    async def mock_run_in_executor(
        _executor: object,
        _func: object,
        kwargs: dict[str, Any],
    ) -> dict[str, Any]:
        # Reading synchronously is deliberate: this double stands in for the
        # process pool, and the backend deletes the temp file once it returns.
        written["wav"] = Path(kwargs["wav_path"]).read_bytes()  # noqa: ASYNC240
        return {
            "text": "hello",
            "language": "en",
            "language_probability": 1.0,
            "duration": 0.01,
            "segments": [],
            "supports_segments": False,
        }

    with patch("asyncio.get_running_loop") as mock_loop:
        mock_loop.return_value.run_in_executor = mock_run_in_executor
        result = await whisper_backend.transcribe(audio, source_filename=source_filename)

    assert result.text == "hello"
    return written["wav"]


@pytest.mark.asyncio
async def test_transcribe_converts_non_wav_upload(monkeypatch: pytest.MonkeyPatch) -> None:
    """An m4a upload must reach the WAV-only subprocess parser as a WAV container."""
    converted = _create_test_wav()
    calls: dict[str, object] = {}

    async def fake_convert(audio: bytes, source_filename: str) -> bytes:
        calls["audio"] = audio
        calls["source_filename"] = source_filename
        return converted

    monkeypatch.setattr(audio_preparation, "convert_audio_to_wav_format", fake_convert)

    written = await _transcribe_capturing_wav(b"\x00\x00\x00 ftypM4A ", "voice.m4a")

    assert written == converted
    assert calls == {"audio": b"\x00\x00\x00 ftypM4A ", "source_filename": "voice.m4a"}


@pytest.mark.asyncio
async def test_transcribe_passes_wav_through_without_ffmpeg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real WAV upload must not pay for a pointless FFmpeg round-trip."""
    audio = _create_test_wav()
    monkeypatch.setattr(
        audio_preparation,
        "convert_audio_to_wav_format",
        lambda *_args, **_kwargs: pytest.fail("unexpected conversion"),
    )

    assert await _transcribe_capturing_wav(audio, "voice.wav") == audio


@pytest.mark.asyncio
async def test_transcribe_reports_conversion_failure_as_invalid_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed conversion surfaces a typed error instead of a raw WAV parser traceback."""

    async def fake_convert(audio: bytes, source_filename: str) -> bytes:  # noqa: ARG001
        msg = "FFmpeg not found in PATH."
        raise RuntimeError(msg)

    monkeypatch.setattr(audio_preparation, "convert_audio_to_wav_format", fake_convert)
    whisper_backend = backend.TransformersWhisperBackend(BackendConfig(model_name="tiny"))
    whisper_backend._executor = cast("ProcessPoolExecutor", object())

    with pytest.raises(InvalidAudioError, match="Unsupported audio format for transformers ASR"):
        await whisper_backend.transcribe(b"OggS\x00\x02", source_filename="voice.ogg")
