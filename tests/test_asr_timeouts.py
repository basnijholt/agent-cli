"""Regression tests for Wyoming peers that stop making progress."""

from __future__ import annotations

import asyncio
import logging
import socket
import wave
from array import array
from contextlib import asynccontextmanager, nullcontext
from threading import Event as ThreadEvent
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, Mock, PropertyMock

import pytest
from typer.testing import CliRunner
from wyoming.asr import Transcript
from wyoming.audio import AudioChunk, AudioStop
from wyoming.client import AsyncTcpClient
from wyoming.event import async_read_event, async_write_event

from agent_cli import config, constants
from agent_cli.cli import app
from agent_cli.core import process
from agent_cli.core.utils import InteractiveStopEvent
from agent_cli.services import asr

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator
    from pathlib import Path

    from wyoming.event import Event


@asynccontextmanager
async def _peer(
    handler: Callable[[asyncio.StreamReader, asyncio.StreamWriter], Coroutine[Any, Any, None]]
    | None = None,
) -> AsyncIterator[config.WyomingASR]:
    """Run a loopback peer, including cleanup if the client regresses and hangs."""
    writers: list[asyncio.StreamWriter] = []
    tasks: list[asyncio.Task[None]] = []

    def connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writers.append(writer)
        if handler is None:
            _stall_reads(writer)
        else:
            tasks.append(asyncio.create_task(handler(reader, writer)))

    server = await asyncio.start_server(connected, "127.0.0.1", 0)
    async with server:
        try:
            yield config.WyomingASR(
                asr_wyoming_ip="127.0.0.1",
                asr_wyoming_port=server.sockets[0].getsockname()[1],
            )
        finally:
            for writer in writers:
                writer.transport.abort()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def _stall_reads(writer: asyncio.StreamWriter) -> None:
    writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    cast("asyncio.Transport", writer.transport).pause_reading()


def _limit_send_buffers(monkeypatch: pytest.MonkeyPatch) -> list[asyncio.StreamWriter]:
    writers: list[asyncio.StreamWriter] = []
    connect = AsyncTcpClient.connect

    async def connect_with_small_buffer(client: AsyncTcpClient) -> None:
        await connect(client)
        writer = client._writer
        assert writer is not None
        writers.append(writer)
        writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)

    monkeypatch.setattr(AsyncTcpClient, "connect", connect_with_small_buffer)
    return writers


def test_peer_close_does_not_leave_mic_read_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SoundDevice only promises a non-blocking read up to InputStream.read_available."""
    checked_mic = ThreadEvent()
    stream = MagicMock()

    def available() -> int:
        checked_mic.set()
        return 0

    def read(_frames: int) -> tuple[array, bool]:
        checked_mic.set()
        ThreadEvent().wait(0.5)  # Model missing frames without hanging the test on regression.
        return array("b"), False

    async def read_event() -> None:
        assert await asyncio.to_thread(checked_mic.wait, 0.5)

    type(stream).read_available = PropertyMock(side_effect=available)
    stream.read.side_effect = read
    monkeypatch.setattr("sounddevice.InputStream", Mock(return_value=stream))
    monkeypatch.setattr(process, "PID_DIR", tmp_path)
    connect = MagicMock()
    connect.return_value.__aenter__.return_value = AsyncMock(
        read_event=AsyncMock(side_effect=read_event)
    )
    monkeypatch.setattr(asr, "wyoming_client_context", connect)

    config_file = tmp_path / "config.toml"
    config_file.touch()
    result = CliRunner().invoke(
        app,
        [
            "transcribe",
            "--config",
            str(config_file),
            "--quiet",
            "--no-llm",
            "--no-clipboard",
            "--asr-provider",
            "wyoming",
            "--no-save-recording",
        ],
    )
    assert result.exit_code == 1, result.output
    assert "connection closed before returning a final transcript" in result.stderr
    stream.abort.assert_called_once()
    stream.read.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_stalled_upload_closes_transport_and_preserves_pcm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    cancel: bool,
) -> None:
    """A real Wyoming write buffered to a non-reading TCP peer must not hang disconnect."""
    writers = _limit_send_buffers(monkeypatch)
    monkeypatch.setattr(asr, "_WYOMING_IO_TIMEOUT", 0.15)
    monkeypatch.setattr(asr, "_get_transcriptions_dir", lambda: tmp_path)
    pcm = b"\x01\x02" * (128 * 1024)
    samples = array("b", pcm)
    chunks_read = 0

    def read(_frames: int) -> tuple[array, bool]:
        nonlocal chunks_read
        chunks_read += 1
        # Keep feeding TCP until it blocks, but cap PCM at 16 MiB on regression.
        if chunks_read == 64:
            stream.read_available = 0
        return samples, False

    stream = Mock(read=read, read_available=constants.AUDIO_CHUNK_SIZE)
    monkeypatch.setattr(asr, "open_audio_stream", Mock(return_value=nullcontext(stream)))
    errors: list[str] = []
    async with _peer() as cfg:
        task = asyncio.create_task(
            asr._transcribe_live_audio_wyoming(
                audio_input_cfg=config.AudioInput(),
                wyoming_asr_cfg=cfg,
                logger=logging.getLogger(__name__),
                stop_event=InteractiveStopEvent(),
                live=MagicMock(),
                quiet=True,
                error_callback=errors.append,
            ),
        )
        try:
            if cancel:
                async with asyncio.timeout(1):
                    while not writers or (  # noqa: ASYNC110
                        writers[0].transport.get_write_buffer_size()
                        <= writers[0].transport.get_write_buffer_limits()[1]
                    ):
                        await asyncio.sleep(0.001)
                task.cancel()
            done, _ = await asyncio.wait({task}, timeout=1)
            assert task in done, "Wyoming upload or disconnect hung with queued TCP data"
            assert writers[0].is_closing()
            assert writers[0].transport.get_write_buffer_size() == 0
            if cancel:
                assert task.cancelled()
            else:
                assert task.result() is None
                assert "timed out sending audio-chunk" in errors[0]
        finally:
            task.cancel()
            for writer in writers:
                writer.transport.abort()
            await asyncio.gather(task, return_exceptions=True)

    (recording,) = tmp_path.glob("recording_*.wav")  # noqa: ASYNC240
    with wave.open(str(recording), "rb") as wav:
        assert wav.readframes(wav.getnframes()) == pcm * chunks_read


@pytest.mark.asyncio
async def test_silent_peer_times_out_after_audio_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    """A peer that accepts a recording but never answers cannot pin file transcription."""
    stop_received = asyncio.Event()

    async def silent(reader: asyncio.StreamReader, _writer: asyncio.StreamWriter) -> None:
        while (event := await async_read_event(reader)) is not None:
            if AudioStop.is_type(event.type):
                stop_received.set()

    monkeypatch.setattr(asr, "_WYOMING_RESULT_TIMEOUT", 0.1)
    errors: list[str] = []
    async with _peer(silent) as cfg, asyncio.timeout(1):
        transcript = await asr._transcribe_recorded_audio_wyoming(
            audio_data=b"\x00\x00",
            wyoming_asr_cfg=cfg,
            logger=logging.getLogger(__name__),
            error_callback=errors.append,
        )
    assert stop_received.is_set()
    assert transcript == ""
    assert errors == ["Wyoming ASR timed out waiting for the final transcript."]


@pytest.mark.asyncio
async def test_preview_timeout_stays_off_stderr(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Under --quiet, logging.lastResort prints WARNING records before the main failure."""
    monkeypatch.setattr(asr, "_WYOMING_RESULT_TIMEOUT", 0.05)
    caplog.set_level(logging.DEBUG)
    async with _peer() as cfg, asyncio.timeout(1):
        preview = asr.LivePreviewStreamer(
            asr.LivePreviewConfig(min_audio_seconds=0),
            wyoming_asr_cfg=cfg,
            logger=logging.getLogger(__name__),
        )
        await preview.add_chunk(b"\x00\x00")
        await preview.emit_partial()
    assert "timed out waiting for the final transcript" in caplog.text
    assert all(record.levelno < logging.WARNING for record in caplog.records)


@pytest.fixture
def isolated_root_logging(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Give the in-process CLI the same root logging state as a fresh process."""
    root = logging.getLogger()
    original_level = root.level
    monkeypatch.setattr(root, "handlers", [])
    try:
        yield
    finally:
        root.setLevel(original_level)


@pytest.mark.parametrize(
    ("source", "warmup", "delay", "expected"),
    [
        ("--from-file", False, 0.45, ""),
        ("--from-file", True, 0.45, "ready"),
        ("--last-recording", True, 0.45, ""),
        ("--from-file", True, 1.5, ""),
    ],
    ids=["ordinary-file", "warmup", "recovery", "stalled-warmup"],
)
@pytest.mark.usefixtures("isolated_root_logging")
def test_delayed_file_transcript_only_waits_longer_for_model_warmup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    delay: float,
    expected: str,
    *,
    warmup: bool,
) -> None:
    """Only model warm-up can wait beyond the regular result deadline, and it is still bounded."""
    monkeypatch.setattr(asr, "_WYOMING_RESULT_TIMEOUT", 0.05)
    monkeypatch.setattr(asr, "_WYOMING_MODEL_WARMUP_TIMEOUT", 0.5, raising=False)
    if warmup:
        monkeypatch.setenv("_AGENTCLI_WHISPER_MODEL_WARMUP", "1")
    else:
        monkeypatch.delenv("_AGENTCLI_WHISPER_MODEL_WARMUP", raising=False)

    async def read_event() -> Event:
        await asyncio.sleep(delay)
        return Transcript(text="ready").event()

    client = MagicMock(write_event=AsyncMock(), read_event=read_event)
    connect = MagicMock()
    connect.return_value.__aenter__.return_value = client
    monkeypatch.setattr(asr, "wyoming_client_context", connect)
    monkeypatch.setattr(asr, "_get_transcriptions_dir", lambda: tmp_path)
    config_file = tmp_path / "config.toml"
    config_file.touch()
    recording = tmp_path / "recording_20261228_000000.wav"
    with wave.open(str(recording), "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\x00\x00" * 4000)
    result = CliRunner().invoke(
        app,
        [
            "transcribe",
            "--config",
            str(config_file),
            "--quiet",
            "--no-llm",
            "--no-clipboard",
            "--asr-provider",
            "wyoming",
            source,
            str(recording) if source == "--from-file" else "1",
        ],
    )
    assert result.exit_code == (0 if expected else 1), result.output
    assert result.stdout.strip() == expected
    if expected:
        assert not result.stderr
    else:
        assert "Wyoming ASR timed out waiting for the final transcript." in result.stderr


@pytest.mark.parametrize("save", [True, False])
@pytest.mark.usefixtures("isolated_root_logging")
def test_quiet_stop_timeout_can_retry_saved_recording(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    save: bool,
) -> None:
    """Stop during a partial chunk sends it and saves it for retry before a stalled AudioStop."""
    # Even a peer returning text early cannot mask a send failure.
    client = MagicMock(read_event=AsyncMock(return_value=Transcript(text="recovered").event()))
    frames = constants.AUDIO_CHUNK_SIZE - 64
    pcm = b"\x01\x02" * frames
    clips: list[bytes] = []
    stop = InteractiveStopEvent()

    def available() -> int:
        if not stop.is_set():
            asyncio.get_running_loop().call_soon(stop.set)
        return frames

    stream = Mock()
    type(stream).read_available = PropertyMock(side_effect=available)
    stream.read.return_value = (array("b", pcm), False)
    monkeypatch.setattr(asr, "open_audio_stream", Mock(return_value=nullcontext(stream)))

    async def write(event: Event) -> None:
        if AudioChunk.is_type(event.type):
            assert event.payload is not None
            clips.append(event.payload)
        if AudioStop.is_type(event.type) and len(clips) == 1:
            recordings = list(tmp_path.glob("recording_*.wav"))  # noqa: ASYNC240
            assert len(recordings) == int(save), "The WAV must exist before AudioStop"
            await asyncio.Event().wait()

    client.write_event = write

    @asynccontextmanager
    async def connect(*_args: object, **_kwargs: object) -> AsyncIterator[MagicMock]:
        yield client

    monkeypatch.setattr(asr, "wyoming_client_context", connect)
    monkeypatch.setattr(asr, "_WYOMING_IO_TIMEOUT", 0.1)
    # A shorter result budget must not fire during the AudioStop write.
    monkeypatch.setattr(asr, "_WYOMING_RESULT_TIMEOUT", 0.05)
    monkeypatch.setattr(asr, "_get_transcriptions_dir", lambda: tmp_path)
    monkeypatch.setattr(process, "PID_DIR", tmp_path)
    monkeypatch.setattr(
        "agent_cli.agents.transcribe.signal_handling_context", Mock(return_value=nullcontext(stop))
    )
    config_file = tmp_path / "config.toml"
    config_file.touch()
    runner = CliRunner(env={"NO_COLOR": "1", "TERM": "dumb"})
    args = [
        "transcribe",
        "--config",
        str(config_file),
        "--quiet",
        "--no-llm",
        "--no-clipboard",
        "--asr-provider",
        "wyoming",
    ]
    result = runner.invoke(app, [*args, "--save-recording" if save else "--no-save-recording"])
    assert clips == [pcm]
    stream.read.assert_called_once_with(frames)
    assert result.exit_code == 1, result.output
    assert not result.stdout
    assert "Wyoming ASR timed out sending audio-stop." in result.stderr
    assert str(tmp_path) not in result.stderr
    hint = "Recording saved. Retry with agent-cli transcribe --last-recording 1."
    assert (hint in result.stderr) is save
    recordings = list(tmp_path.glob("recording_*.wav"))
    assert len(recordings) == int(save)
    if recordings:
        retry = runner.invoke(app, [*args, "--last-recording", "1"])
        assert retry.exit_code == 0, retry.output
        assert retry.stdout.strip() == "recovered"
        # Recovery must upload the same PCM from the saved WAV.
        assert clips == [pcm, pcm]


@pytest.mark.asyncio
async def test_long_capture_finishes_despite_blocked_preview(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The final budget excludes capture time, scales with PCM, and cancels a blocked preview."""
    writers = _limit_send_buffers(monkeypatch)
    pcm = b"\x00\x01" * 160_000  # Ten seconds at the Wyoming sample rate.
    first_peer = True

    async def peer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal first_peer
        if not first_peer:
            _stall_reads(writer)
            return
        first_peer = False
        while (event := await async_read_event(reader)) is not None:
            if AudioStop.is_type(event.type):
                await asyncio.sleep(0.15)
                await async_write_event(Transcript(text="finished").event(), writer)
                return

    async def capture(chunk_handler: Callable[[bytes], Awaitable[None]], **_kwargs: object) -> None:
        await chunk_handler(pcm)
        while len(writers) < 2 or not writers[1].transport.get_write_buffer_size():  # noqa: ASYNC110
            await asyncio.sleep(0.001)
        await asyncio.sleep(0.15)

    monkeypatch.setattr(asr, "_WYOMING_RESULT_TIMEOUT", 0.05)
    monkeypatch.setattr(asr, "read_audio_stream", capture)
    monkeypatch.setattr(asr, "open_audio_stream", lambda _cfg: nullcontext(MagicMock()))
    async with _peer(peer) as cfg, asyncio.timeout(2):
        result = await asr._transcribe_live_audio_wyoming(
            audio_input_cfg=config.AudioInput(),
            wyoming_asr_cfg=cfg,
            logger=logging.getLogger(__name__),
            stop_event=InteractiveStopEvent(),
            live=Mock(),
            quiet=True,
            save_recording=False,
            live_preview_config=asr.LivePreviewConfig(interval_seconds=0.01),
        )
    assert result == "finished"
    assert writers[1].is_closing()
    assert writers[1].transport.get_write_buffer_size() == 0
