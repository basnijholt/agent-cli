"""Transformers ASR backend for HuggingFace models with safetensors support."""

from __future__ import annotations

import asyncio
import json
import logging
import tempfile
import time
import traceback
import wave
from concurrent.futures import ProcessPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass
from multiprocessing import get_context
from pathlib import Path
from typing import Any, Literal

from agent_cli.core.process import set_process_title
from agent_cli.server.whisper.backends.audio import prepare_wav_audio
from agent_cli.server.whisper.backends.base import (
    BackendConfig,
    IncompatibleDependencyError,
    TranscriptionResult,
    UnsupportedRequestError,
)

logger = logging.getLogger(__name__)

# Model name mapping: canonical name -> HuggingFace repo
_MODEL_MAP: dict[str, str] = {
    "tiny": "openai/whisper-tiny",
    "tiny.en": "openai/whisper-tiny.en",
    "base": "openai/whisper-base",
    "base.en": "openai/whisper-base.en",
    "small": "openai/whisper-small",
    "small.en": "openai/whisper-small.en",
    "medium": "openai/whisper-medium",
    "medium.en": "openai/whisper-medium.en",
    "large": "openai/whisper-large",
    "large-v2": "openai/whisper-large-v2",
    "large-v3": "openai/whisper-large-v3",
    "large-v3-turbo": "openai/whisper-large-v3-turbo",
    "turbo": "openai/whisper-large-v3-turbo",
    # Distil variants (smaller, faster)
    "distil-large-v2": "distil-whisper/distil-large-v2",
    "distil-large-v3": "distil-whisper/distil-large-v3",
    "distil-medium.en": "distil-whisper/distil-medium.en",
    "distil-small.en": "distil-whisper/distil-small.en",
}

_REMOTE_CODE_MODEL_PREFIXES = (
    "CohereLabs/cohere-transcribe-03-2026",
    "CohereLabs/cohere-transcribe-arabic-07-2026",
)


_COHERE_ASR_V2_DEFAULT_LANGUAGES: tuple[str, ...] = (
    "ar",
    "de",
    "el",
    "en",
    "es",
    "fr",
    "it",
    "ja",
    "ko",
    "nl",
    "pl",
    "pt",
    "vi",
    "zh",
)
_KNOWN_COHERE_ASR_V2_REPOS = frozenset(
    {"coherelabs/cohere-transcribe-2.0", "coherelabs/cohere-transcribe-2.0-nano"}
)


class TranscriptionTruncatedError(RuntimeError):
    """Raised when an autoregressive ASR model exhausts its output budget."""


def _resolve_model_name(model_name: str) -> str:
    """Resolve a model name to a HuggingFace repo."""
    if "/" in model_name:
        return model_name
    return _MODEL_MAP.get(model_name, f"openai/whisper-{model_name}")


def requires_remote_code(model_name: str) -> bool:
    """Return True for transformers ASR models this backend trusts by default."""
    resolved_model = _resolve_model_name(model_name)
    return resolved_model.startswith(_REMOTE_CODE_MODEL_PREFIXES)


def get_checkpoint_languages(model_name: str, cache_dir: Path | None) -> list[str] | None:
    """Read Wyoming language capabilities without network access or loading weights.

    Official Cohere 2.0 checkpoints have defaults when local metadata is unavailable.
    None preserves Wyoming's default languages for non-Cohere models, while an empty
    list means no languages could be determined for a Cohere 2.0 model.
    """
    resolved = _resolve_model_name(model_name)
    if resolved.startswith(("openai/whisper-", "distil-whisper/")) or requires_remote_code(
        resolved
    ):
        return None

    repo_id = resolved.lower()
    is_cohere_v2 = repo_id.startswith("coherelabs/cohere-transcribe-2.")
    path = Path(resolved)
    filename = "processor_config.json"
    try:
        if path.is_dir():
            path /= filename
        else:
            from huggingface_hub import hf_hub_download  # noqa: PLC0415

            path = Path(
                hf_hub_download(resolved, filename, cache_dir=cache_dir, local_files_only=True)
            )
        config = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        # A cache miss or unreadable metadata must not break discovery.
        logger.debug("Could not read language capabilities for %s", resolved, exc_info=True)
        config = None

    if not isinstance(config, dict):
        if repo_id in _KNOWN_COHERE_ASR_V2_REPOS:
            return list(_COHERE_ASR_V2_DEFAULT_LANGUAGES)
        return [] if is_cohere_v2 else None
    if not is_cohere_v2 and config.get("processor_class") != "CohereAsrV2Processor":
        return None
    try:
        languages = config["prompt_slots"]["language"]["values"]
    except (KeyError, TypeError):
        languages = None

    return (
        [code for code in languages if isinstance(code, str) and code]
        if isinstance(languages, list)
        else []
    )


def _is_cohere_asr_model() -> bool:
    """Return True when the loaded model is Cohere ASR."""
    return _state.is_cohere_asr


def download_model(model_name: str, cache_dir: Path | None = None) -> str:
    """Download a Whisper model from the HuggingFace Hub.

    Returns the resolved repo name.
    """
    from huggingface_hub import snapshot_download  # noqa: PLC0415

    resolved_model = _resolve_model_name(model_name)
    snapshot_download(
        repo_id=resolved_model,
        cache_dir=str(cache_dir) if cache_dir else None,
    )
    return resolved_model


# --- Subprocess state (only used within subprocess worker) ---


@dataclass
class _SubprocessState:
    """Container for subprocess-local state. Not shared with main process."""

    model: Any = None
    processor: Any = None
    model_name: str | None = None
    dtype: Any = None
    device: str | None = None
    is_cohere_asr: bool = False
    is_cohere_asr_v2: bool = False
    is_qwen3_asr: bool = False
    has_transcribe_helper: bool = False


_state = _SubprocessState()


# --- Subprocess worker functions (run in isolated process) ---


def _cuda_supports_bf16(torch_module: Any, device: str) -> bool:
    """Check native BF16 support on the selected CUDA device."""
    cuda = torch_module.cuda
    probe = getattr(cuda, "is_bf16_supported", None)
    if probe is None:
        return False

    device_context = (
        cuda.device(device) if device != "cuda" and hasattr(cuda, "device") else nullcontext()
    )
    with device_context:
        try:
            return bool(probe(including_emulation=False))
        except TypeError:
            # Older PyTorch versions don't accept the including_emulation argument.
            return bool(probe())


def _load_model_in_subprocess(
    model_name: str,
    device: str,
    download_root: str | None,
    trust_remote_code: bool,
) -> str:
    """Load model in subprocess. Returns actual device string."""
    import torch  # noqa: PLC0415
    from transformers import (  # noqa: PLC0415
        AutoConfig,
        AutoModelForSpeechSeq2Seq,
        AutoProcessor,
    )

    set_process_title("whisper-transformers")

    # Resolve device
    if device == "auto":
        if torch.cuda.is_available():
            device = "cuda"
        elif hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
            device = "mps"
        else:
            device = "cpu"

    allow_remote_code = trust_remote_code or requires_remote_code(model_name)

    try:
        model_config = AutoConfig.from_pretrained(
            model_name,
            cache_dir=download_root,
            trust_remote_code=allow_remote_code,
        )
    except (KeyError, ValueError) as exc:
        if "cohere_asr_v2" not in str(exc):
            raise
        msg = (
            "Cohere Transcribe 2.0 requires transformers>=5.27.0, torch>=2.6, and jinja2>=3.1.6. "
            'Run `pip install -U "agent-cli[whisper-transformers]"` or upgrade transformers '
            "and jinja2 in your existing PyTorch environment."
        )
        raise IncompatibleDependencyError(msg) from exc
    is_qwen3_asr = model_config.model_type == "qwen3_asr"
    is_cohere_asr_v2 = model_config.model_type == "cohere_asr_v2"
    if is_qwen3_asr:
        from transformers import AutoModelForMultimodalLM  # noqa: PLC0415

        model_class = AutoModelForMultimodalLM
    else:
        model_class = AutoModelForSpeechSeq2Seq

    _state.processor = AutoProcessor.from_pretrained(
        model_name,
        cache_dir=download_root,
        trust_remote_code=allow_remote_code,
    )
    dtype = torch.float16 if device != "cpu" else torch.float32
    if is_cohere_asr_v2 and device.startswith("cuda") and _cuda_supports_bf16(torch, device):
        dtype = torch.bfloat16
    _state.model = model_class.from_pretrained(
        model_name,
        config=model_config,
        cache_dir=download_root,
        dtype=dtype,
        low_cpu_mem_usage=True,
        trust_remote_code=allow_remote_code,
    )
    _state.model.to(device)
    _state.model.eval()
    _state.model_name = model_name
    _state.dtype = dtype
    _state.device = device
    _state.is_cohere_asr = requires_remote_code(model_name)
    _state.is_cohere_asr_v2 = is_cohere_asr_v2
    _state.is_qwen3_asr = is_qwen3_asr
    _state.has_transcribe_helper = hasattr(_state.model, "transcribe")

    if is_cohere_asr_v2:
        generation_config = getattr(_state.model, "generation_config", None)
        if generation_config is not None:
            # The checkpoint sets max_length, but the server supplies max_new_tokens instead.
            generation_config.max_length = None

    return device


def _read_wav_audio(wav_path: str) -> tuple[Any, int, float]:
    """Read a WAV file into a float32 numpy array."""
    import numpy as np  # noqa: PLC0415

    with wave.open(wav_path, "rb") as wav_file:
        sample_rate = wav_file.getframerate()
        audio_bytes = wav_file.readframes(wav_file.getnframes())
        duration = wav_file.getnframes() / sample_rate

    audio_array = np.frombuffer(audio_bytes, dtype=np.int16).astype(np.float32) / 32768.0
    return audio_array, sample_rate, duration


def _read_wav_duration(wav_path: str) -> float:
    """Read a WAV duration without decoding its sample format."""
    with wave.open(wav_path, "rb") as wav_file:
        return wav_file.getnframes() / wav_file.getframerate()


def _load_qwen_audio(wav_path: str) -> Any:
    """Decode and resample audio to 16 kHz mono for native ASR processors."""
    import librosa  # noqa: PLC0415

    audio_array, _ = librosa.load(wav_path, sr=16000, mono=True)
    return audio_array


def _make_result(
    *,
    text: str,
    language: str,
    language_probability: float,
    duration: float,
    supports_segments: bool = False,
) -> dict[str, Any]:
    """Build the serialized transcription result returned from the subprocess."""
    return {
        "text": text.strip(),
        "language": language,
        "language_probability": language_probability,
        "duration": duration,
        "segments": [],
        "supports_segments": supports_segments,
    }


def _move_inputs_to_device(inputs: Any) -> Any:
    """Move processor inputs to the loaded model device."""
    if hasattr(inputs, "to"):
        if _state.dtype is None:
            return inputs.to(_state.device)
        return inputs.to(_state.device, dtype=_state.dtype)
    return {k: v.to(_state.device) if hasattr(v, "to") else v for k, v in inputs.items()}


def _generation_eos_token_ids() -> set[int]:
    """Return the loaded model's configured end-of-sequence token IDs."""
    generation_config = getattr(_state.model, "generation_config", None)
    eos_token_ids = getattr(generation_config, "eos_token_id", None)
    if isinstance(eos_token_ids, int):
        return {eos_token_ids}
    return set(eos_token_ids) if eos_token_ids is not None else set()


def _qwen_generation_was_truncated(generated_ids: Any, max_new_tokens: int) -> bool:
    """Return whether Qwen exhausted its token budget without emitting EOS."""
    if generated_ids.shape[1] < max_new_tokens:
        return False

    eos_token_ids = _generation_eos_token_ids()
    return not eos_token_ids or generated_ids[:, -1:].tolist()[0][0] not in eos_token_ids


def _transcribe_cohere_asr(
    *,
    audio_array: Any,
    sample_rate: int,
    effective_language: str | None,
    task: str,
    duration: float,
) -> dict[str, Any]:
    """Transcribe with Cohere ASR's documented processor/generate/decode flow."""
    if not effective_language:
        msg = (
            "This model requires a language code. Pass `language` in the request "
            "or start the server with `--default-language`."
        )
        raise UnsupportedRequestError(msg)
    if task != "transcribe":
        msg = "Translation is not supported by this model."
        raise UnsupportedRequestError(msg)

    import torch  # noqa: PLC0415

    inputs = _state.processor(
        audio=audio_array,
        sampling_rate=sample_rate,
        return_tensors="pt",
        language=effective_language,
    )
    audio_chunk_index = inputs.get("audio_chunk_index")
    inputs = _move_inputs_to_device(inputs)

    with torch.no_grad():
        generated_ids = _state.model.generate(**inputs, max_new_tokens=256)
        text = _state.processor.decode(
            generated_ids,
            skip_special_tokens=True,
            audio_chunk_index=audio_chunk_index,
            language=effective_language,
        )
    if isinstance(text, list):
        text = text[0] if text else ""

    return _make_result(
        text=text,
        language=effective_language,
        language_probability=1.0,
        duration=duration,
    )


def _cohere_words(
    output: Any,
    attention_mask: Any,
    audio_chunk_index: Any,
    language: str | None,
) -> list[dict[str, Any]]:
    """Return the words the model's own aligner could time, in order."""
    try:
        aligned = _state.processor.align_word_timestamps(
            # The aligner expects one transcript per chunk, so do not rejoin them here.
            _state.processor.decode(output.sequences, skip_special_tokens=True),
            output.alignment_logits,
            attention_mask,
            language=language,
            audio_chunk_index=audio_chunk_index,
        )
        if isinstance(aligned, list):
            (aligned,) = aligned
        timed = [(chunk["text"], *chunk["timestamp"]) for chunk in aligned["chunks"]]
    except ImportError:
        logger.warning("Word times need torchaudio; install the build that matches your torch.")
        return []
    except Exception as exc:
        # The message may quote the transcript, so log only the type.
        logger.warning("Cohere word alignment failed (%s)", type(exc).__name__)
        return []
    return [
        {"word": word, "start": start, "end": end}
        for word, start, end in timed
        if start is not None and end is not None
    ]


def _transcribe_cohere_asr_v2(
    *,
    audio_array: Any,
    effective_language: str | None,
    task: str,
    duration: float,
    max_new_tokens: int,
    word_timestamps: bool = False,
) -> dict[str, Any]:
    """Transcribe with Cohere Transcribe 2.0's native transformers interface."""
    if task != "transcribe":
        msg = "Translation is not supported by Cohere Transcribe 2.0."
        raise UnsupportedRequestError(msg)

    import torch  # noqa: PLC0415
    from jinja2 import TemplateError  # noqa: PLC0415

    normalized_language = (effective_language or "").strip().lower() or None
    try:
        inputs = _state.processor.apply_transcription_request(
            audio=audio_array,
            language=normalized_language,
        )
    except TemplateError as exc:
        raise UnsupportedRequestError(str(exc)) from exc

    audio_chunk_index = inputs.pop("audio_chunk_index", None)
    inputs = _move_inputs_to_device(inputs)
    prompt_len = inputs["decoder_input_ids"].shape[1] if "decoder_input_ids" in inputs else 0
    with torch.inference_mode():
        output = _state.model.generate(
            **inputs,
            max_new_tokens=max_new_tokens,
            do_sample=False,
            **({"return_alignment_logits": True} if word_timestamps else {}),
        )
    output_ids = output.sequences if word_timestamps else output

    generated_ids = output_ids[:, prompt_len:]
    if generated_ids.shape[1] >= max_new_tokens:
        eos_token_ids = _generation_eos_token_ids()
        # Finished chunks can have padding after EOS; every chunk must have ended.
        if not eos_token_ids or any(
            eos_token_ids.isdisjoint(row) for row in generated_ids.tolist()
        ):
            msg = (
                "Cohere Transcribe 2.0 transcription reached "
                f"max_new_tokens={max_new_tokens} before completion. "
                "Restart the server with a higher --max-new-tokens value "
                "or split the audio into shorter chunks."
            )
            raise TranscriptionTruncatedError(msg)

    # The decoder prompt tells the processor how to rejoin chunks for each language.
    text = _state.processor.decode(
        output_ids, skip_special_tokens=True, audio_chunk_index=audio_chunk_index
    )
    if isinstance(text, list):
        text = text[0] if text else ""

    result = _make_result(
        text=text,
        language=normalized_language or "unknown",
        language_probability=1.0 if normalized_language else 0.0,
        duration=duration,
    )
    if word_timestamps:
        result["words"] = _cohere_words(
            output, inputs.get("attention_mask"), audio_chunk_index, normalized_language
        )
    return result


def _transcribe_qwen3_asr(
    *,
    audio_array: Any,
    effective_language: str | None,
    task: str,
    initial_prompt: str | None,
    duration: float,
    max_new_tokens: int,
) -> dict[str, Any]:
    """Transcribe with Qwen3-ASR's native transformers interface."""
    if task != "transcribe":
        msg = "Translation is not supported by Qwen3-ASR."
        raise UnsupportedRequestError(msg)

    import torch  # noqa: PLC0415

    inputs = _state.processor.apply_transcription_request(
        audio=audio_array,
        language=effective_language,
        prompt=initial_prompt,
    )
    inputs = _move_inputs_to_device(inputs)

    with torch.inference_mode():
        output_ids = _state.model.generate(
            **inputs,
            max_new_tokens=max_new_tokens,
            do_sample=False,
        )

    generated_ids = output_ids[:, inputs["input_ids"].shape[1] :]
    if _qwen_generation_was_truncated(generated_ids, max_new_tokens):
        msg = (
            "Qwen3-ASR transcription reached "
            f"max_new_tokens={max_new_tokens} before completion. "
            "Restart the server with a higher --max-new-tokens value "
            "or split the audio into shorter chunks."
        )
        raise TranscriptionTruncatedError(msg)
    parsed = _state.processor.decode(generated_ids, return_format="parsed")[0]
    language = parsed["language"] or effective_language or "unknown"

    return _make_result(
        text=parsed["transcription"],
        language=language,
        language_probability=1.0 if effective_language else 0.0,
        duration=duration,
    )


def _transcribe_with_model_helper(
    *,
    audio_array: Any,
    sample_rate: int,
    effective_language: str | None,
    task: str,
    duration: float,
) -> dict[str, Any]:
    """Transcribe with a custom model-level transcribe helper."""
    if task != "transcribe":
        msg = "Translation is not supported by this model."
        raise UnsupportedRequestError(msg)

    texts = _state.model.transcribe(
        processor=_state.processor,
        audio_arrays=[audio_array],
        sample_rates=[sample_rate],
        language=effective_language,
    )
    text = texts[0] if texts else ""
    return _make_result(
        text=text,
        language=effective_language or "unknown",
        language_probability=1.0 if effective_language else 0.0,
        duration=duration,
    )


def _transcribe_with_generate(
    *,
    audio_array: Any,
    sample_rate: int,
    effective_language: str | None,
    task: str,
    initial_prompt: str | None,
    beam_size: int,
    duration: float,
) -> dict[str, Any]:
    """Transcribe with the standard Whisper generate path."""
    import torch  # noqa: PLC0415

    audio_tensor = torch.from_numpy(audio_array)
    inputs = _state.processor(
        audio_tensor,
        sampling_rate=sample_rate,
        return_tensors="pt",
    )
    inputs = {k: v.to(_state.device) for k, v in inputs.items()}

    generate_args: dict[str, Any] = {
        **inputs,
        "num_beams": beam_size,
        "task": task,
        "return_timestamps": False,
    }

    if "attention_mask" not in generate_args:
        generate_args["attention_mask"] = inputs.get(
            "attention_mask",
            torch.ones_like(inputs["input_features"][:, 0, :]),
        )

    if effective_language:
        generate_args["language"] = effective_language

    if initial_prompt:
        prompt_ids = (
            _state.processor.tokenizer(
                initial_prompt,
                return_tensors="pt",
                add_special_tokens=False,
            )
            .input_ids[0]
            .to(_state.device)
        )
        generate_args["prompt_ids"] = prompt_ids

    with torch.no_grad():
        generated_ids = _state.model.generate(**generate_args)
        text = _state.processor.batch_decode(generated_ids, skip_special_tokens=True)[0]

    return _make_result(
        text=text,
        language=effective_language or "en",
        language_probability=1.0 if effective_language else 0.95,
        duration=duration,
    )


def _transcribe_with_loaded_model(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Dispatch transcription using the model retained in this worker."""
    if _state.model is None or _state.processor is None:
        msg = "Model not loaded in subprocess. Call _load_model_in_subprocess first."
        raise RuntimeError(msg)

    wav_path = kwargs.pop("wav_path")
    effective_language = kwargs.get("language") or kwargs.get("default_language")
    task = kwargs.get("task", "transcribe")

    if _state.is_qwen3_asr:
        return _transcribe_qwen3_asr(
            audio_array=_load_qwen_audio(wav_path),
            effective_language=effective_language,
            task=task,
            initial_prompt=kwargs.get("initial_prompt"),
            duration=_read_wav_duration(wav_path),
            max_new_tokens=kwargs.get("max_new_tokens", 4096),
        )

    if _state.is_cohere_asr_v2:
        return _transcribe_cohere_asr_v2(
            audio_array=_load_qwen_audio(wav_path),
            effective_language=effective_language,
            task=task,
            duration=_read_wav_duration(wav_path),
            max_new_tokens=kwargs.get("max_new_tokens", 4096),
            word_timestamps=kwargs.get("word_timestamps", False),
        )

    audio_array, sample_rate, duration = _read_wav_audio(wav_path)

    if _is_cohere_asr_model():
        return _transcribe_cohere_asr(
            audio_array=audio_array,
            sample_rate=sample_rate,
            effective_language=effective_language,
            task=task,
            duration=duration,
        )

    if _state.has_transcribe_helper:
        return _transcribe_with_model_helper(
            audio_array=audio_array,
            sample_rate=sample_rate,
            effective_language=effective_language,
            task=task,
            duration=duration,
        )

    return _transcribe_with_generate(
        audio_array=audio_array,
        sample_rate=sample_rate,
        effective_language=effective_language,
        task=task,
        initial_prompt=kwargs.get("initial_prompt"),
        beam_size=kwargs.get("beam_size", 5),
        duration=duration,
    )


def _clear_exception_frames(exc: BaseException) -> None:
    """Release helper locals retained by an exception and its chained failures."""
    pending = [exc]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        traceback.clear_frames(current.__traceback__)
        pending.extend(
            error for error in (current.__cause__, current.__context__) if error is not None
        )
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)


def _transcribe_in_subprocess(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Transcribe and return unused CUDA memory while keeping model weights loaded."""
    if not _state.device or not _state.device.startswith("cuda"):
        return _transcribe_with_loaded_model(kwargs)

    import torch  # noqa: PLC0415

    try:
        return _transcribe_with_loaded_model(kwargs)
    except BaseException as exc:
        # Failed helper frames otherwise keep temporary tensors live until the
        # executor serializes the exception, which happens after our finally.
        # Clear locals without losing the traceback's function names and lines.
        _clear_exception_frames(exc)
        raise
    finally:
        # Helper frames have returned, so their temporary tensors are now free.
        # Only unused allocator blocks are released; model weights stay resident.
        torch.cuda.empty_cache()


class TransformersWhisperBackend:
    """ASR backend using HuggingFace transformers.

    Supports loading Whisper checkpoints and remote-code ASR models.
    Uses subprocess isolation for memory management.
    """

    def __init__(self, config: BackendConfig) -> None:
        """Initialize the backend."""
        self._config = config
        self._resolved_model = _resolve_model_name(config.model_name)
        self._executor: ProcessPoolExecutor | None = None
        self._device: str | None = None

    @property
    def is_loaded(self) -> bool:
        """Check if the model is loaded."""
        return self._executor is not None

    @property
    def device(self) -> str | None:
        """Get the device the model is on."""
        return self._device

    async def load(self) -> float:
        """Start subprocess and load model."""
        logger.debug(
            "Starting transformers subprocess for model %s (resolved: %s, device=%s)",
            self._config.model_name,
            self._resolved_model,
            self._config.device,
        )

        start_time = time.time()

        download_root = str(self._config.cache_dir) if self._config.cache_dir else None
        loop = asyncio.get_running_loop()
        ctx = get_context("spawn")
        executor = ProcessPoolExecutor(max_workers=1, mp_context=ctx)
        try:
            device = await loop.run_in_executor(
                executor,
                _load_model_in_subprocess,
                self._resolved_model,
                self._config.device,
                download_root,
                self._config.trust_remote_code,
            )
        except BaseException:
            executor.shutdown(wait=False, cancel_futures=True)
            raise

        self._executor = executor
        self._device = device

        load_duration = time.time() - start_time
        logger.info(
            "Model %s loaded on %s in %.2fs",
            self._config.model_name,
            self._device,
            load_duration,
        )
        return load_duration

    async def unload(self) -> None:
        """Shutdown subprocess, releasing ALL memory."""
        if self._executor is None:
            return
        logger.debug(
            "Shutting down transformers subprocess for model %s",
            self._config.model_name,
        )
        self._executor.shutdown(wait=False, cancel_futures=True)
        self._executor = None
        self._device = None
        logger.info("Model %s unloaded (subprocess terminated)", self._config.model_name)

    async def transcribe(
        self,
        audio: bytes,
        *,
        source_filename: str | None = None,
        language: str | None = None,
        task: Literal["transcribe", "translate"] = "transcribe",
        initial_prompt: str | None = None,
        temperature: float = 0.0,  # noqa: ARG002 - not used by transformers
        vad_filter: bool = True,  # noqa: ARG002 - not supported
        word_timestamps: bool = False,
    ) -> TranscriptionResult:
        """Transcribe audio using transformers in subprocess."""
        if self._executor is None:
            msg = "Model not loaded. Call load() first."
            raise RuntimeError(msg)

        audio = await prepare_wav_audio(
            audio,
            source_filename,
            backend_label="transformers ASR",
        )

        # Write audio to temp file for wave parsing in subprocess
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
            tmp.write(audio)
            tmp_path = tmp.name

        kwargs: dict[str, Any] = {
            "wav_path": tmp_path,
            "language": language,
            "default_language": self._config.default_language,
            "task": task,
            "initial_prompt": initial_prompt,
            "max_new_tokens": self._config.max_new_tokens,
            "word_timestamps": word_timestamps,
        }

        try:
            loop = asyncio.get_running_loop()
            result = await loop.run_in_executor(
                self._executor,
                _transcribe_in_subprocess,
                kwargs,
            )
        finally:
            await asyncio.to_thread(Path(tmp_path).unlink, missing_ok=True)

        return TranscriptionResult(
            text=result["text"],
            language=result["language"],
            language_probability=result["language_probability"],
            duration=result["duration"],
            segments=result["segments"],
            supports_segments=result["supports_segments"],
            words=result.get("words", []),
        )
