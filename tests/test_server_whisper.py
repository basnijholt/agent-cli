"""Tests for the Whisper server module."""

from __future__ import annotations

import io
import wave
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
import typer
from fastapi.testclient import TestClient

from agent_cli.server.cli import (
    _check_transformers_audio_model_deps,
    _check_whisper_deps,
    _client_host_for_usage,
    _has,
    _resolve_whisper_required_extras,
)
from agent_cli.server.model_manager import ModelStats
from agent_cli.server.whisper.backends import TranscriptionResult
from agent_cli.server.whisper.backends.base import InvalidAudioError, UnsupportedRequestError
from agent_cli.server.whisper.model_manager import (
    WhisperModelConfig as ModelConfig,
)
from agent_cli.server.whisper.model_manager import (
    WhisperModelManager,
)
from agent_cli.server.whisper.model_registry import (
    WhisperModelRegistry,
    create_whisper_registry,
)


class TestModelConfig:
    """Tests for ModelConfig dataclass."""

    def test_default_values(self) -> None:
        """Test default configuration values.

        Note: This only tests the ModelConfig dataclass, not model loading,
        so backend auto-detection is not triggered.
        """
        config = ModelConfig(model_name="large-v3")
        assert config.model_name == "large-v3"
        assert config.device == "auto"
        assert config.compute_type == "auto"
        assert config.ttl_seconds == 300
        assert config.cache_dir is None
        assert config.cpu_threads == 4
        assert config.backend_type == "auto"
        assert config.default_language is None
        assert config.trust_remote_code is False
        assert config.max_new_tokens == 4096

    def test_custom_values(self) -> None:
        """Test custom configuration values."""
        config = ModelConfig(
            model_name="small",
            device="cuda:0",
            compute_type="float16",
            ttl_seconds=600,
            cache_dir=Path("/tmp/whisper"),  # noqa: S108
            cpu_threads=8,
            default_language="en",
            trust_remote_code=True,
            max_new_tokens=2048,
        )
        assert config.model_name == "small"
        assert config.device == "cuda:0"
        assert config.compute_type == "float16"
        assert config.ttl_seconds == 600
        assert config.cache_dir == Path("/tmp/whisper")  # noqa: S108
        assert config.cpu_threads == 8
        assert config.default_language == "en"
        assert config.trust_remote_code is True
        assert config.max_new_tokens == 2048

    def test_zero_ttl_disables_auto_unload(self) -> None:
        """TTL 0 should be accepted as keep-loaded mode."""
        config = ModelConfig(model_name="small", ttl_seconds=0)
        assert config.ttl_seconds == 0

    def test_negative_ttl_is_rejected(self) -> None:
        """Negative TTL values should remain invalid."""
        with pytest.raises(ValueError, match="ttl_seconds must be >= 0"):
            ModelConfig(model_name="small", ttl_seconds=-1)


class TestServerCliHelpers:
    """Tests for shared server CLI helpers."""

    def test_client_host_for_usage_uses_localhost_for_bind_all(self) -> None:
        """Client examples should not use wildcard bind hosts."""
        assert _client_host_for_usage("0.0.0.0") == "localhost"  # noqa: S104
        assert _client_host_for_usage("::") == "localhost"
        assert _client_host_for_usage("192.168.1.20") == "192.168.1.20"

    def test_has_returns_false_for_missing_nested_module(self) -> None:
        """Nested optional dependency probes should not raise for missing roots."""
        assert not _has("definitely_missing_agent_cli_module.submodule")


class TestWhisperDependencyChecks:
    """Tests for server Whisper optional dependency handling."""

    def test_resolve_whisper_required_extras_uses_explicit_backend(self) -> None:
        """Explicit Whisper backends should install their matching extra."""
        assert _resolve_whisper_required_extras({"backend": "faster-whisper"}) == (
            "server",
            "faster-whisper",
            "wyoming",
        )
        assert _resolve_whisper_required_extras({"backend": "mlx"}) == (
            "server",
            "mlx-whisper",
            "wyoming",
        )
        assert _resolve_whisper_required_extras({"backend": "transformers"}) == (
            "server",
            "whisper-transformers",
            "wyoming",
        )
        assert _resolve_whisper_required_extras({"backend": "nemo"}) == (
            "server",
            "nemo-whisper",
            "wyoming",
        )

    def test_resolve_whisper_required_extras_keeps_auto_backend_alternatives(self) -> None:
        """Auto backend should keep the existing Whisper backend fallback."""
        assert _resolve_whisper_required_extras({"backend": "auto"}) == (
            "server",
            "faster-whisper|mlx-whisper|whisper-transformers",
            "wyoming",
        )

    def test_resolve_whisper_required_extras_omits_wyoming_when_disabled(self) -> None:
        """HTTP-only mode should not install Wyoming protocol dependencies."""
        assert _resolve_whisper_required_extras(
            {"backend": "nemo", "no_wyoming": True},
        ) == (
            "server",
            "nemo-whisper",
        )

    @pytest.mark.parametrize(
        "model_name",
        [
            "parakeet-tdt-0.6b-v2",
            "parakeet-tdt-0.6b-v3",
            "nvidia/parakeet-tdt-0.6b-v3",
        ],
    )
    def test_resolve_whisper_required_extras_uses_nemo_for_parakeet_auto(
        self,
        model_name: str,
    ) -> None:
        """Auto backend should install the NeMo extra for Parakeet models."""
        assert _resolve_whisper_required_extras(
            {"backend": "auto", "model": [model_name]},
        ) == (
            "server",
            "nemo-whisper",
            "wyoming",
        )

    @pytest.mark.parametrize(
        ("backend", "expected_extra"),
        [
            ("faster-whisper", "faster-whisper"),
            ("mlx", "mlx-whisper"),
            ("transformers", "whisper-transformers"),
            ("nemo", "nemo-whisper"),
        ],
    )
    def test_backend_dependency_hint_uses_existing_extra(
        self,
        backend: str,
        expected_extra: str,
    ) -> None:
        """Missing backend deps should point at existing extras."""
        with (
            patch(
                "agent_cli.server.cli._has",
                side_effect=lambda package: package in {"uvicorn", "fastapi"},
            ),
            patch("agent_cli.server.cli.err_console.print") as mock_print,
            pytest.raises(typer.Exit),
        ):
            _check_whisper_deps(backend)

        message = mock_print.call_args[0][0]
        assert f"agent-cli\\[{expected_extra}]" in message
        assert f"uv sync --extra {expected_extra}" in message

    def test_nemo_dependency_check_requires_asr_leaf_module(self) -> None:
        """A partial nemo namespace install should not satisfy the NeMo backend."""
        with (
            patch(
                "agent_cli.server.cli._has",
                side_effect=lambda package: package in {"uvicorn", "fastapi", "nemo"},
            ),
            patch("agent_cli.server.cli.err_console.print") as mock_print,
            pytest.raises(typer.Exit),
        ):
            _check_whisper_deps("nemo")

        message = mock_print.call_args[0][0]
        assert "nemo_toolkit[asr]" in message


class TestModelStats:
    """Tests for ModelStats dataclass."""

    def test_default_values(self) -> None:
        """Test default statistics values."""
        stats = ModelStats()
        assert stats.load_count == 0
        assert stats.unload_count == 0
        assert stats.total_requests == 0
        assert stats.total_audio_seconds == 0.0
        assert stats.extra.get("total_transcription_seconds", 0.0) == 0.0
        assert stats.last_load_time is None
        assert stats.last_request_time is None
        assert stats.load_duration_seconds is None


class TestWhisperModelManager:
    """Tests for WhisperModelManager."""

    @pytest.fixture
    def config(self) -> ModelConfig:
        """Create a test configuration.

        Uses backend_type="faster-whisper" explicitly to avoid auto-detection
        choosing mlx on macOS ARM during CI tests.
        """
        return ModelConfig(
            model_name="tiny",
            device="cpu",
            compute_type="int8",
            ttl_seconds=60,
            backend_type="faster-whisper",
        )

    @pytest.fixture
    def manager(self, config: ModelConfig) -> WhisperModelManager:
        """Create a manager instance."""
        return WhisperModelManager(config)

    def test_init(self, manager: WhisperModelManager, config: ModelConfig) -> None:
        """Test manager initialization."""
        assert manager.config == config
        assert not manager.is_loaded
        assert manager.ttl_remaining is None
        assert manager.device is None
        assert manager.stats.load_count == 0

    @pytest.mark.asyncio
    async def test_start_stop(self, manager: WhisperModelManager) -> None:
        """Test starting and stopping the manager."""
        await manager.start()
        assert manager._manager._unload_task is not None

        await manager.stop()
        assert manager._manager._shutdown is True

    @pytest.mark.asyncio
    async def test_zero_ttl_does_not_start_unload_watcher(self, config: ModelConfig) -> None:
        """TTL 0 should keep the model loaded until explicit shutdown."""
        config.ttl_seconds = 0
        manager = WhisperModelManager(config)

        await manager.start()
        assert manager._manager._unload_task is None

        await manager.stop()
        assert manager._manager._shutdown is True

    @pytest.mark.asyncio
    async def test_unload_when_not_loaded(self, manager: WhisperModelManager) -> None:
        """Test unloading when model is not loaded."""
        result = await manager.unload()
        assert result is False

    @pytest.mark.asyncio
    async def test_load_model(self, manager: WhisperModelManager) -> None:
        """Test loading a model (mocked)."""
        from agent_cli.server.whisper.backends.faster_whisper import (  # noqa: PLC0415
            FasterWhisperBackend,
        )

        async def mock_run_in_executor(
            _executor: object,
            _fn: object,
            *_args: object,
        ) -> str:
            return "cpu"

        with (
            patch.object(ProcessPoolExecutor, "__init__", lambda *_a, **_kw: None),
            patch.object(ProcessPoolExecutor, "shutdown"),
            patch("asyncio.get_running_loop") as mock_loop,
        ):
            mock_loop.return_value.run_in_executor = mock_run_in_executor
            backend = await manager.get_model()

        assert isinstance(backend, FasterWhisperBackend)
        assert manager.is_loaded
        assert manager.stats.load_count == 1
        assert manager.stats.last_load_time is not None

    @pytest.mark.asyncio
    async def test_ttl_remaining_after_load(self, manager: WhisperModelManager) -> None:
        """Test TTL remaining calculation."""

        async def mock_run_in_executor(
            _executor: object,
            _fn: object,
            *_args: object,
        ) -> str:
            return "cpu"

        with (
            patch.object(ProcessPoolExecutor, "__init__", lambda *_a, **_kw: None),
            patch.object(ProcessPoolExecutor, "shutdown"),
            patch("asyncio.get_running_loop") as mock_loop,
        ):
            mock_loop.return_value.run_in_executor = mock_run_in_executor
            await manager.get_model()

        ttl = manager.ttl_remaining
        assert ttl is not None
        assert 59 <= ttl <= 60  # Should be close to 60 seconds

    @pytest.mark.asyncio
    async def test_unload_after_load(self, manager: WhisperModelManager) -> None:
        """Test unloading after loading."""

        async def mock_run_in_executor(
            _executor: object,
            _fn: object,
            *_args: object,
        ) -> str:
            return "cpu"

        with (
            patch.object(ProcessPoolExecutor, "__init__", lambda *_a, **_kw: None),
            patch.object(ProcessPoolExecutor, "shutdown"),
            patch("asyncio.get_running_loop") as mock_loop,
        ):
            mock_loop.return_value.run_in_executor = mock_run_in_executor
            await manager.get_model()

            assert manager.is_loaded

            result = await manager.unload()
            assert result is True
            assert not manager.is_loaded
            assert manager.stats.unload_count == 1


class TestWhisperModelRegistry:
    """Tests for WhisperModelRegistry."""

    @pytest.fixture
    def registry(self) -> WhisperModelRegistry:
        """Create a registry instance."""
        return create_whisper_registry()

    @pytest.fixture
    def config(self) -> ModelConfig:
        """Create a test configuration.

        Uses backend_type="faster-whisper" explicitly to avoid auto-detection
        choosing mlx on macOS ARM during CI tests.
        """
        return ModelConfig(model_name="large-v3", backend_type="faster-whisper")

    def test_init(self, registry: WhisperModelRegistry) -> None:
        """Test registry initialization."""
        assert registry.default_model is None
        assert registry.models == []

    def test_register_first_model_becomes_default(
        self,
        registry: WhisperModelRegistry,
        config: ModelConfig,
    ) -> None:
        """Test that first registered model becomes default."""
        registry.register(config)
        assert registry.default_model == "large-v3"
        assert "large-v3" in registry.models

    def test_register_multiple_models(self, registry: WhisperModelRegistry) -> None:
        """Test registering multiple models."""
        registry.register(ModelConfig(model_name="large-v3", backend_type="faster-whisper"))
        registry.register(ModelConfig(model_name="small", backend_type="faster-whisper"))
        registry.register(ModelConfig(model_name="tiny", backend_type="faster-whisper"))

        assert len(registry.models) == 3
        assert "large-v3" in registry.models
        assert "small" in registry.models
        assert "tiny" in registry.models
        # First model is still default
        assert registry.default_model == "large-v3"

    def test_register_duplicate_fails(
        self,
        registry: WhisperModelRegistry,
        config: ModelConfig,
    ) -> None:
        """Test that registering duplicate model fails."""
        registry.register(config)
        with pytest.raises(ValueError, match="already registered"):
            registry.register(config)

    def test_get_manager_default(
        self,
        registry: WhisperModelRegistry,
        config: ModelConfig,
    ) -> None:
        """Test getting manager with default model."""
        registry.register(config)
        manager = registry.get_manager()
        assert manager.config.model_name == "large-v3"

    def test_get_manager_specific(self, registry: WhisperModelRegistry) -> None:
        """Test getting manager for specific model."""
        registry.register(ModelConfig(model_name="large-v3", backend_type="faster-whisper"))
        registry.register(ModelConfig(model_name="small", backend_type="faster-whisper"))

        manager = registry.get_manager("small")
        assert manager.config.model_name == "small"

    def test_get_manager_not_found(
        self,
        registry: WhisperModelRegistry,
        config: ModelConfig,
    ) -> None:
        """Test getting manager for non-existent model."""
        registry.register(config)
        with pytest.raises(ValueError, match="not registered"):
            registry.get_manager("nonexistent")

    def test_get_manager_no_default(self, registry: WhisperModelRegistry) -> None:
        """Test getting manager with no default set."""
        with pytest.raises(ValueError, match="no default model"):
            registry.get_manager()

    def test_set_default_model(self, registry: WhisperModelRegistry) -> None:
        """Test setting default model."""
        registry.register(ModelConfig(model_name="large-v3", backend_type="faster-whisper"))
        registry.register(ModelConfig(model_name="small", backend_type="faster-whisper"))

        registry.default_model = "small"
        assert registry.default_model == "small"

    def test_set_default_model_not_registered(
        self,
        registry: WhisperModelRegistry,
        config: ModelConfig,
    ) -> None:
        """Test setting default to non-registered model."""
        registry.register(config)
        with pytest.raises(ValueError, match="not registered"):
            registry.default_model = "nonexistent"

    def test_list_status(self, registry: WhisperModelRegistry) -> None:
        """Test listing model status."""
        registry.register(
            ModelConfig(model_name="large-v3", ttl_seconds=300, backend_type="faster-whisper"),
        )
        registry.register(
            ModelConfig(model_name="small", ttl_seconds=60, backend_type="faster-whisper"),
        )

        statuses = registry.list_status()
        assert len(statuses) == 2

        large_status = next(s for s in statuses if s.name == "large-v3")
        assert large_status.loaded is False
        assert large_status.ttl_seconds == 300
        assert large_status.total_requests == 0

    @pytest.mark.asyncio
    async def test_start_stop(self, registry: WhisperModelRegistry) -> None:
        """Test starting and stopping registry."""
        registry.register(ModelConfig(model_name="large-v3", backend_type="faster-whisper"))

        await registry.start()
        manager = registry.get_manager()
        assert manager._manager._unload_task is not None

        await registry.stop()


class TestTranscriptionResult:
    """Tests for TranscriptionResult dataclass."""

    def test_basic_result(self) -> None:
        """Test basic transcription result."""
        result = TranscriptionResult(
            text="Hello world",
            language="en",
            language_probability=0.95,
            duration=1.5,
        )
        assert result.text == "Hello world"
        assert result.language == "en"
        assert result.language_probability == 0.95
        assert result.duration == 1.5
        assert result.segments == []
        assert result.supports_segments is True

    def test_result_with_segments(self) -> None:
        """Test transcription result with segments."""
        segments = [
            {"id": 0, "start": 0.0, "end": 1.0, "text": "Hello"},
            {"id": 1, "start": 1.0, "end": 1.5, "text": "world"},
        ]
        result = TranscriptionResult(
            text="Hello world",
            language="en",
            language_probability=0.95,
            duration=1.5,
            segments=segments,
        )
        assert len(result.segments) == 2
        assert result.segments[0]["text"] == "Hello"


class TestTransformersBackendHelpers:
    """Tests for lightweight transformers backend helpers."""

    @pytest.mark.parametrize(
        ("model_name", "expected"),
        [
            ("CohereLabs/cohere-transcribe-03-2026", True),
            ("CohereLabs/cohere-transcribe-arabic-07-2026", True),
            ("CohereLabs/cohere-transcribe-2.0", False),
            ("CohereLabs/cohere-transcribe-2.0-nano", False),
            ("large-v3", False),
        ],
    )
    def test_model_requires_remote_code(self, model_name: str, expected: bool) -> None:
        """Only legacy Cohere Transcribe checkpoints need automatic remote-code trust."""
        from agent_cli.server.whisper.backends.transformers import (  # noqa: PLC0415
            requires_remote_code,
        )

        assert requires_remote_code(model_name) is expected

    def test_only_legacy_cohere_models_require_extra_dependencies(self) -> None:
        """Cohere Transcribe 2.0 runs without the remote-code tokenizer dependencies."""
        with (
            patch("agent_cli.server.cli._has", side_effect={"librosa", "soundfile"}.__contains__),
            patch("agent_cli.server.cli.err_console.print") as mock_print,
        ):
            _check_transformers_audio_model_deps(["CohereLabs/cohere-transcribe-2.0"])
            mock_print.assert_not_called()

            with pytest.raises(typer.Exit) as exc_info:
                _check_transformers_audio_model_deps(["CohereLabs/cohere-transcribe-03-2026"])
            assert exc_info.value.exit_code == 1
            assert "Remote-code Cohere Transcribe" in mock_print.call_args.args[0]
            assert "sentencepiece, protobuf" in mock_print.call_args.args[0]


def _create_test_wav() -> bytes:
    """Create a minimal valid WAV file for testing."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(16000)
        # Write 0.1 seconds of silence (1600 samples)
        wav_file.writeframes(b"\x00\x00" * 1600)
    buffer.seek(0)
    return buffer.read()


class TestWhisperAPI:
    """Tests for the Whisper API endpoints."""

    @pytest.fixture
    def mock_registry(self) -> WhisperModelRegistry:
        """Create a mock registry with a configured model."""
        registry = create_whisper_registry()
        registry.register(
            ModelConfig(model_name="large-v3", ttl_seconds=300, backend_type="faster-whisper"),
        )
        return registry

    @pytest.fixture
    def client(self, mock_registry: WhisperModelRegistry) -> TestClient:
        """Create a test client with mocked transcription."""
        from agent_cli.server.whisper.api import create_app  # noqa: PLC0415

        app = create_app(mock_registry, enable_wyoming=False)
        return TestClient(app)

    def test_health_endpoint(self, client: TestClient) -> None:
        """Test health check endpoint returns model status."""
        response = client.get("/health")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "healthy"
        assert len(data["models"]) == 1
        assert data["models"][0]["name"] == "large-v3"
        assert data["models"][0]["loaded"] is False

    def test_health_with_no_models(self) -> None:
        """Test health check with empty registry."""
        from agent_cli.server.whisper.api import create_app  # noqa: PLC0415

        registry = create_whisper_registry()
        app = create_app(registry, enable_wyoming=False)
        client = TestClient(app)

        response = client.get("/health")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "healthy"
        assert data["models"] == []

    def test_transcribe_forwards_upload_filename_to_backend(
        self,
        client: TestClient,
        mock_registry: WhisperModelRegistry,
    ) -> None:
        """The upload filename is the demuxer hint backends need to convert non-WAV audio."""
        manager = mock_registry.get_manager()
        with patch.object(
            manager,
            "transcribe",
            new_callable=AsyncMock,
            return_value=TranscriptionResult(
                text="Hello world",
                language="en",
                language_probability=0.95,
                duration=1.5,
                segments=[],
            ),
        ) as mock_transcribe:
            response = client.post(
                "/v1/audio/transcriptions",
                files={"file": ("voice.m4a", b"\x00\x00\x00 ftypM4A ", "audio/mp4")},
                data={"model": "whisper-1"},
            )

        assert response.status_code == 200
        assert response.json() == {"text": "Hello world"}
        assert mock_transcribe.await_args is not None
        assert mock_transcribe.await_args.kwargs["source_filename"] == "voice.m4a"

    def test_transcribe_undecodable_audio_returns_400(
        self,
        client: TestClient,
        mock_registry: WhisperModelRegistry,
    ) -> None:
        """Undecodable audio is an actionable 400, never a 200 or a raw parser traceback."""
        manager = mock_registry.get_manager()
        with patch.object(
            manager,
            "transcribe",
            new_callable=AsyncMock,
            side_effect=InvalidAudioError(
                "Unsupported audio format for faster-whisper. "
                "Provide a WAV file or install ffmpeg to convert uploads.",
            ),
        ):
            response = client.post(
                "/v1/audio/transcriptions",
                files={"file": ("voice.ogg", b"OggS\x00\x02", "audio/ogg")},
                data={"model": "whisper-1"},
            )

        assert response.status_code == 400
        assert "Unsupported audio format" in response.json()["detail"]
        assert "install ffmpeg" in response.json()["detail"]

    def test_transcribe_empty_audio_returns_400(self, client: TestClient) -> None:
        """Test that empty audio file returns 400 error."""
        response = client.post(
            "/v1/audio/transcriptions",
            files={"file": ("audio.wav", b"", "audio/wav")},
            data={"model": "whisper-1"},
        )
        assert response.status_code == 400
        assert "Empty audio file" in response.json()["detail"]

    def test_transcribe_json_format(
        self,
        client: TestClient,
        mock_registry: WhisperModelRegistry,
    ) -> None:
        """Test transcription with JSON response format."""
        mock_result = TranscriptionResult(
            text="Hello world",
            language="en",
            language_probability=0.95,
            duration=1.5,
            segments=[],
        )

        manager = mock_registry.get_manager()
        with patch.object(
            manager,
            "transcribe",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            response = client.post(
                "/v1/audio/transcriptions",
                files={"file": ("audio.wav", _create_test_wav(), "audio/wav")},
                data={"model": "whisper-1", "response_format": "json"},
            )

        assert response.status_code == 200
        assert response.json() == {"text": "Hello world"}

    def test_transcribe_text_format(
        self,
        client: TestClient,
        mock_registry: WhisperModelRegistry,
    ) -> None:
        """Test transcription with plain text response format."""
        mock_result = TranscriptionResult(
            text="Hello world",
            language="en",
            language_probability=0.95,
            duration=1.5,
            segments=[],
        )

        manager = mock_registry.get_manager()
        with patch.object(
            manager,
            "transcribe",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            response = client.post(
                "/v1/audio/transcriptions",
                files={"file": ("audio.wav", _create_test_wav(), "audio/wav")},
                data={"model": "whisper-1", "response_format": "text"},
            )

        assert response.status_code == 200
        assert response.text == "Hello world"

    def test_transcribe_verbose_json_format(
        self,
        client: TestClient,
        mock_registry: WhisperModelRegistry,
    ) -> None:
        """Test transcription with verbose JSON response format."""
        mock_result = TranscriptionResult(
            text="Hello world",
            language="en",
            language_probability=0.95,
            duration=1.5,
            segments=[{"id": 0, "start": 0.0, "end": 1.5, "text": "Hello world"}],
        )

        manager = mock_registry.get_manager()
        with patch.object(
            manager,
            "transcribe",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            response = client.post(
                "/v1/audio/transcriptions",
                files={"file": ("audio.wav", _create_test_wav(), "audio/wav")},
                data={"model": "whisper-1", "response_format": "verbose_json"},
            )

        assert response.status_code == 200
        data = response.json()
        assert data["text"] == "Hello world"
        assert data["language"] == "en"
        assert data["duration"] == 1.5
        assert data["task"] == "transcribe"
        assert len(data["segments"]) == 1

    @pytest.mark.parametrize(
        ("backend_type", "response_format", "asked"),
        [
            ("transformers", "verbose_json", True),
            ("transformers", "json", False),
            ("faster-whisper", "verbose_json", False),
        ],
    )
    def test_word_times_are_requested_only_where_supported(
        self,
        client: TestClient,
        mock_registry: WhisperModelRegistry,
        backend_type: str,
        response_format: str,
        asked: bool,
    ) -> None:
        """OpenAI's `timestamp_granularities[]=word` adds a top-level `words` list."""
        words = [{"word": "Hello", "start": 0.1, "end": 0.4}]
        mock_result = TranscriptionResult(
            text="Hello",
            language="en",
            language_probability=1.0,
            duration=1.5,
            words=words,
        )
        manager = mock_registry.get_manager()
        with (
            patch.object(manager.config, "backend_type", backend_type),
            patch.object(
                manager, "transcribe", new_callable=AsyncMock, return_value=mock_result
            ) as transcribe,
        ):
            response = client.post(
                "/v1/audio/transcriptions",
                files={"file": ("audio.wav", _create_test_wav(), "audio/wav")},
                data={
                    "response_format": response_format,
                    "timestamp_granularities[]": ["word", "segment"],
                },
            )

        assert response.status_code == 200
        assert transcribe.call_args.kwargs["word_timestamps"] is asked
        if asked:
            assert response.json()["words"] == words

    def test_translate_endpoint(
        self,
        client: TestClient,
        mock_registry: WhisperModelRegistry,
    ) -> None:
        """Test translation endpoint calls with translate task."""
        mock_result = TranscriptionResult(
            text="Hello world",
            language="en",
            language_probability=0.95,
            duration=1.5,
            segments=[],
        )

        manager = mock_registry.get_manager()
        with patch.object(
            manager,
            "transcribe",
            new_callable=AsyncMock,
            return_value=mock_result,
        ) as mock_transcribe:
            response = client.post(
                "/v1/audio/translations",
                files={"file": ("audio.wav", _create_test_wav(), "audio/wav")},
                data={"model": "whisper-1"},
            )

            assert response.status_code == 200
            # Verify translate task was passed
            call_args = mock_transcribe.call_args
            assert call_args.kwargs["task"] == "translate"

    def test_translate_endpoint_returns_400_for_unsupported_backend(
        self,
        client: TestClient,
        mock_registry: WhisperModelRegistry,
    ) -> None:
        """Test translation endpoint returns 400 when backend rejects translation."""
        manager = mock_registry.get_manager()
        with patch.object(
            manager,
            "transcribe",
            new_callable=AsyncMock,
            side_effect=UnsupportedRequestError("Translation is not supported by this model."),
        ):
            response = client.post(
                "/v1/audio/translations",
                files={"file": ("audio.wav", _create_test_wav(), "audio/wav")},
                data={"model": "whisper-1"},
            )

        assert response.status_code == 400
        assert "Translation is not supported" in response.json()["detail"]

    def test_transcribe_srt_requires_segments(
        self,
        client: TestClient,
        mock_registry: WhisperModelRegistry,
    ) -> None:
        """Test SRT output returns 400 when backend does not provide timestamps."""
        mock_result = TranscriptionResult(
            text="Hello world",
            language="en",
            language_probability=1.0,
            duration=1.5,
            segments=[],
            supports_segments=False,
        )

        manager = mock_registry.get_manager()
        with patch.object(
            manager,
            "transcribe",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            response = client.post(
                "/v1/audio/transcriptions",
                files={"file": ("audio.wav", _create_test_wav(), "audio/wav")},
                data={"model": "whisper-1", "response_format": "srt"},
            )

        assert response.status_code == 400
        assert "timestamped segments" in response.json()["detail"]

    def test_transcribe_srt_allows_empty_segments_for_silence(
        self,
        client: TestClient,
        mock_registry: WhisperModelRegistry,
    ) -> None:
        """Test SRT output can be empty when a timestamp-capable backend heard no speech."""
        mock_result = TranscriptionResult(
            text="",
            language="en",
            language_probability=1.0,
            duration=1.5,
            segments=[],
            supports_segments=True,
        )

        manager = mock_registry.get_manager()
        with patch.object(
            manager,
            "transcribe",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            response = client.post(
                "/v1/audio/transcriptions",
                files={"file": ("audio.wav", _create_test_wav(), "audio/wav")},
                data={"model": "whisper-1", "response_format": "srt"},
            )

        assert response.status_code == 200
        assert response.text == ""

    def test_translate_endpoint_rejects_nemo_backend(self) -> None:
        """Test translation endpoint returns 400 for NeMo models."""
        from agent_cli.server.whisper.api import create_app  # noqa: PLC0415

        registry = create_whisper_registry()
        registry.register(
            ModelConfig(model_name="parakeet-tdt-0.6b-v2", ttl_seconds=300, backend_type="nemo"),
        )
        manager = registry.get_manager()
        app = create_app(registry, enable_wyoming=False)
        client = TestClient(app)

        with patch.object(manager, "transcribe", new_callable=AsyncMock) as mock_transcribe:
            response = client.post(
                "/v1/audio/translations",
                files={"file": ("audio.wav", _create_test_wav(), "audio/wav")},
                data={"model": "parakeet-tdt-0.6b-v2"},
            )

        assert response.status_code == 400
        assert "Translation is not supported for NeMo models" in response.json()["detail"]
        mock_transcribe.assert_not_called()

    def test_unload_model_success(
        self,
        client: TestClient,
        mock_registry: WhisperModelRegistry,
    ) -> None:
        """Test manually unloading a model."""
        manager = mock_registry.get_manager()
        with patch.object(
            manager,
            "unload",
            new_callable=AsyncMock,
            return_value=True,
        ):
            response = client.post("/v1/model/unload")

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "success"
        assert data["model"] == "large-v3"
        assert data["was_loaded"] is True

    def test_unload_nonexistent_model(self, client: TestClient) -> None:
        """Test unloading a non-existent model returns 404."""
        response = client.post("/v1/model/unload?model=nonexistent")
        assert response.status_code == 404

    @pytest.mark.parametrize(
        "chunks",
        [
            [b"\x00\x00" * 160, b"EOS"],
            [b"\x00\x00" * 160 + b"EOS"],
        ],
    )
    def test_websocket_streaming_transcription(
        self,
        client: TestClient,
        mock_registry: WhisperModelRegistry,
        chunks: list[bytes],
    ) -> None:
        """Test WebSocket streaming endpoint returns a final transcription."""
        mock_result = TranscriptionResult(
            text="Hello world",
            language="en",
            language_probability=0.95,
            duration=1.5,
            segments=[],
        )

        manager = mock_registry.get_manager()
        with (
            patch.object(
                manager,
                "transcribe",
                new_callable=AsyncMock,
                return_value=mock_result,
            ),
            client.websocket_connect(
                "/v1/audio/transcriptions/stream?model=whisper-1",
            ) as websocket,
        ):
            for chunk in chunks:
                websocket.send_bytes(chunk)
            data = websocket.receive_json()

        assert data["type"] == "final"
        assert data["text"] == "Hello world"
        assert data["is_final"] is True
        assert data["segments"] == []

    def test_websocket_streaming_unknown_model(self, client: TestClient) -> None:
        """Test WebSocket returns an error for unknown models."""
        with client.websocket_connect(
            "/v1/audio/transcriptions/stream?model=missing-model",
        ) as websocket:
            data = websocket.receive_json()

        assert data["type"] == "error"
        assert "missing-model" in data["message"]

    def test_websocket_streaming_transcribe_error(
        self,
        client: TestClient,
        mock_registry: WhisperModelRegistry,
    ) -> None:
        """Test WebSocket returns an error if transcription fails."""
        manager = mock_registry.get_manager()
        with (
            patch.object(
                manager,
                "transcribe",
                new_callable=AsyncMock,
                side_effect=RuntimeError("boom"),
            ),
            client.websocket_connect(
                "/v1/audio/transcriptions/stream?model=whisper-1",
            ) as websocket,
        ):
            websocket.send_bytes(b"\x00\x00" * 160)
            websocket.send_bytes(b"EOS")
            data = websocket.receive_json()

        assert data["type"] == "error"
        assert data["message"] == "boom"
