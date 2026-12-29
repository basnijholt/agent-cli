"""Tests for the transcribe agent."""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from typer.testing import CliRunner
from wyoming.error import Error

from agent_cli.cli import app
from agent_cli.core import process

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

runner = CliRunner(env={"NO_COLOR": "1", "TERM": "dumb"})


@patch("agent_cli.agents.transcribe.asr.create_transcriber")
@patch("agent_cli.agents.transcribe.process.pid_file_context")
@patch("agent_cli.agents.transcribe.setup_devices")
def test_transcribe_agent(
    mock_setup_devices: MagicMock,
    mock_pid_context: MagicMock,
    mock_create_transcriber: MagicMock,
) -> None:
    """Test the transcribe agent."""
    mock_transcriber = AsyncMock(return_value="hello")
    mock_create_transcriber.return_value = mock_transcriber
    mock_setup_devices.return_value = (0, "mock_device", None)
    with patch("pyperclip.copy") as mock_copy, patch("pyperclip.paste", return_value=""):
        result = runner.invoke(
            app,
            [
                "transcribe",
                "--asr-provider",
                "wyoming",
                "--openai-api-key",
                "test",
            ],
        )
    assert result.exit_code == 0, result.output
    mock_pid_context.assert_called_once()
    mock_create_transcriber.assert_called_once()
    mock_transcriber.assert_called_once()
    mock_copy.assert_called_once_with("hello")


@patch("agent_cli.agents.transcribe.asr.create_transcriber")
@patch("agent_cli.agents.transcribe.setup_devices")
def test_transcribe_start_writes_pid_before_audio_setup(
    mock_setup_devices: MagicMock,
    mock_create_transcriber: MagicMock,
    tmp_path: Path,
) -> None:
    """Explicit start should enter the PID context before audio setup can block."""
    events: list[str] = []
    mock_transcriber = AsyncMock(return_value="hello")
    mock_create_transcriber.return_value = mock_transcriber

    def setup_devices(*_args: object, **_kwargs: object) -> tuple[int, str, None]:
        events.append("setup_devices")
        return (0, "mock_device", None)

    @contextmanager
    def pid_file_context(process_name: str) -> Generator[Path, None, None]:
        events.append(f"pid_enter:{process_name}")
        yield tmp_path / "transcribe.pid"
        events.append(f"pid_exit:{process_name}")

    mock_setup_devices.side_effect = setup_devices
    with (
        patch("agent_cli.agents.transcribe.process.pid_file_context", pid_file_context),
        patch("pyperclip.copy"),
        patch("pyperclip.paste", return_value=""),
    ):
        result = runner.invoke(
            app,
            [
                "transcribe",
                "--start",
                "--asr-provider",
                "wyoming",
                "--openai-api-key",
                "test",
            ],
        )

    assert result.exit_code == 0, result.output
    assert events[0] == "pid_enter:transcribe"
    assert events[1] == "setup_devices"


@patch("agent_cli.agents.transcribe.process.stop_process")
def test_transcribe_stop(mock_stop_process: MagicMock) -> None:
    """Test the --stop flag."""
    mock_stop_process.return_value = process.StopProcessResult(
        process_name="transcribe",
        was_running=True,
        status=process.ProcessStatus("transcribe", running=False, pid=None),
        stale_cleaned=False,
    )
    result = runner.invoke(app, ["transcribe", "--stop"])
    assert result.exit_code == 0
    assert "Transcribe stopped" in result.stdout
    mock_stop_process.assert_called_once_with("transcribe", wait_for_start_seconds=0.0)


@patch("agent_cli.agents.transcribe.process.stop_process")
def test_transcribe_stop_waits_for_start(mock_stop_process: MagicMock) -> None:
    """Test --stop --wait-for-start delegates startup waiting to process control."""
    mock_stop_process.return_value = process.StopProcessResult(
        process_name="transcribe",
        was_running=True,
        status=process.ProcessStatus("transcribe", running=False, pid=None),
        stale_cleaned=False,
    )
    result = runner.invoke(app, ["transcribe", "--stop", "--wait-for-start"])
    assert result.exit_code == 0
    assert "Transcribe stopped" in result.stdout
    mock_stop_process.assert_called_once_with("transcribe", wait_for_start_seconds=300.0)


@patch("agent_cli.agents.transcribe.process.stop_process")
def test_transcribe_stop_not_running(mock_stop_process: MagicMock) -> None:
    """Test the --stop flag when the process is not running."""
    mock_stop_process.return_value = process.StopProcessResult(
        process_name="transcribe",
        was_running=False,
        status=process.ProcessStatus("transcribe", running=False, pid=None),
        stale_cleaned=False,
    )
    result = runner.invoke(app, ["transcribe", "--stop"])
    assert result.exit_code == 0
    assert "No transcribe is running" in result.stdout


@patch("agent_cli.agents.transcribe.process.get_process_status")
def test_transcribe_status_running(mock_get_process_status: MagicMock) -> None:
    """Test the --status flag when the process is running."""
    mock_get_process_status.return_value = process.ProcessStatus(
        process_name="transcribe",
        running=True,
        pid=123,
    )
    result = runner.invoke(app, ["transcribe", "--status"])
    assert result.exit_code == 0
    assert "Transcribe is running" in result.stdout


@patch("agent_cli.agents.transcribe.process.get_process_status")
def test_transcribe_status_not_running(mock_get_process_status: MagicMock) -> None:
    """Test the --status flag when the process is not running."""
    mock_get_process_status.return_value = process.ProcessStatus(
        process_name="transcribe",
        running=False,
        pid=None,
    )
    result = runner.invoke(app, ["transcribe", "--status"])
    assert result.exit_code == 0
    assert "Transcribe is not running" in result.stdout


def test_transcribe_status_json_running() -> None:
    """Transcribe status should support machine-readable process state."""
    with patch(
        "agent_cli.agents.transcribe.process.get_process_status",
        return_value=process.ProcessStatus(
            process_name="transcribe",
            running=True,
            pid=123,
            stale_cleaned=False,
        ),
    ):
        result = runner.invoke(app, ["transcribe", "--status", "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload == {
        "action": "status",
        "process": "transcribe",
        "running": True,
        "status": "running",
        "pid": 123,
        "stale_cleaned": False,
    }


def test_transcribe_stop_json_cleans_stale_pid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stopping with a stale PID should clean it and report stopped as JSON."""
    monkeypatch.setattr(process, "PID_DIR", tmp_path)
    pid_file = process._get_pid_file("transcribe")
    pid_file.write_text("999999")

    with patch("agent_cli.core.process._is_pid_running", return_value=False):
        result = runner.invoke(app, ["transcribe", "--stop", "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["action"] == "stop"
    assert payload["process"] == "transcribe"
    assert payload["running"] is False
    assert payload["status"] == "stopped"
    assert payload["pid"] is None
    assert payload["was_running"] is False
    assert payload["stale_cleaned"] is True
    assert not pid_file.exists()


def test_quiet_empty_transcription_fails_without_touching_clipboard() -> None:
    """An empty ASR result must not look like successful dictation to the app."""
    with (
        patch("agent_cli.agents.transcribe.asr.create_transcriber") as create_transcriber,
        patch("agent_cli.agents.transcribe.process.pid_file_context"),
        patch("agent_cli.agents.transcribe.setup_devices", return_value=(0, "mic", None)),
        patch("pyperclip.copy") as copy,
    ):
        create_transcriber.return_value = AsyncMock(return_value=None)
        result = runner.invoke(app, ["transcribe", "--quiet", "--no-llm", "--no-clipboard"])
    assert result.exit_code != 0
    assert "No transcript" in result.output
    copy.assert_not_called()


def test_quiet_whitespace_transcription_preserves_clipboard() -> None:
    """Whitespace from ASR is not dictation and must not erase clipboard text."""
    with (
        patch("agent_cli.agents.transcribe.asr.create_transcriber") as create_transcriber,
        patch("agent_cli.agents.transcribe.process.pid_file_context"),
        patch("agent_cli.agents.transcribe.setup_devices", return_value=(0, "mic", None)),
        patch("pyperclip.copy") as copy,
    ):
        create_transcriber.return_value = AsyncMock(return_value=" \n\t")
        result = runner.invoke(app, ["transcribe", "--quiet", "--no-llm", "--clipboard"])
    assert result.exit_code != 0
    assert "No transcript" in result.output
    copy.assert_not_called()


def test_empty_file_transcription_fails(tmp_path: Path) -> None:
    """Recovery must fail visibly too when a saved recording yields no text."""
    recording = tmp_path / "recording.wav"
    recording.touch()
    with patch("agent_cli.agents.transcribe._async_main", new_callable=AsyncMock) as transcribe:
        transcribe.return_value = {"raw_transcript": None, "transcript": None, "llm_enabled": False}
        result = runner.invoke(app, ["transcribe", "--from-file", str(recording), "--quiet"])
    assert result.exit_code != 0
    assert "No transcript" in result.output


def test_wyoming_error_shows_actionable_detail_at_default_log_level(tmp_path: Path) -> None:
    """The server's language configuration hint should be visible without debug logging."""
    config_file = tmp_path / "config.toml"
    config_file.touch()
    recording = tmp_path / "recording.wav"
    recording.touch()
    log_file = tmp_path / "transcribe.log"
    error = Error(
        text="This model requires a language code.\nStart with\t`--default-language`. " + "x" * 500,
    )
    root = logging.getLogger()
    original_level = root.level
    with (
        patch("agent_cli.agents.transcribe.load_audio_from_file", return_value=b"\x00\x00"),
        patch("agent_cli.services.asr.wyoming_client_context") as connect,
        patch.object(root, "handlers", []),
    ):
        connect.return_value.__aenter__.return_value = AsyncMock(
            read_event=AsyncMock(return_value=error.event())
        )
        try:
            result = runner.invoke(
                app,
                [
                    "transcribe",
                    "--config",
                    str(config_file),
                    "--from-file",
                    str(recording),
                    "--asr-provider",
                    "wyoming",
                    "--log-file",
                    str(log_file),
                ],
            )
        finally:
            for handler in root.handlers:
                handler.close()
            root.setLevel(original_level)

    assert result.exit_code == 1, result.output
    assert "This model requires a language code. Start with `--default-language`." in result.stderr
    assert len(result.stderr.splitlines()) == 1
    assert len(result.stderr) < 300
    assert result.stderr.strip() in log_file.read_text()


@pytest.mark.parametrize(
    ("processed", "save"), [(" \n", True), (" \n", False), ("Cleaned text.", True)]
)
def test_json_llm_cleanup_recovery(
    tmp_path: Path,
    processed: str,
    *,
    save: bool,
) -> None:
    """A blank cleanup offers recovery from the saved WAV without changing successful JSON."""
    config_file = tmp_path / "config.toml"
    config_file.touch()
    recording = tmp_path / "recording.wav"

    async def transcribe(
        *, recording_path_callback: Callable[[Path], None], save_recording: bool, **_kwargs: object
    ) -> str:
        if save_recording:
            recording.touch()
            recording_path_callback(recording)
        return "raw text"

    with (
        patch("agent_cli.agents.transcribe.asr.create_transcriber", return_value=transcribe),
        patch("agent_cli.agents.transcribe.process.pid_file_context"),
        patch("agent_cli.agents.transcribe.setup_devices", return_value=(0, "mic", None)),
        patch("agent_cli.agents.transcribe.process_and_update_clipboard", return_value=processed),
    ):
        result = runner.invoke(
            app,
            [
                "transcribe",
                "--config",
                str(config_file),
                "--json",
                "--llm",
                "--save-recording" if save else "--no-save-recording",
            ],
        )

    if processed.strip():
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {
            "raw_transcript": "raw text",
            "transcript": processed,
            "llm_enabled": True,
        }
    else:
        assert result.exit_code == 1, result.output
        assert not result.stdout
        assert "LLM cleanup returned no text." in result.stderr
        assert "--no-llm" in result.stderr
        assert str(tmp_path) not in result.stderr
        hint = "Recording saved. Retry with agent-cli transcribe --last-recording 1 --no-llm."
        assert (hint in result.stderr) is save


def test_empty_llm_cleanup_retains_raw_transcript() -> None:
    """Failed cleanup must leave recoverable speech, not blank the clipboard."""
    clipboard = ["previous clipboard"]
    agent = MagicMock()
    agent.run = AsyncMock(return_value=MagicMock(output=" \n"))
    with (
        patch("agent_cli.agents.transcribe.asr.create_transcriber") as create_transcriber,
        patch("agent_cli.agents.transcribe.process.pid_file_context"),
        patch("agent_cli.agents.transcribe.setup_devices", return_value=(0, "mic", None)),
        patch("agent_cli.services.llm.create_llm_agent", return_value=agent),
        patch("pyperclip.paste", side_effect=lambda: clipboard[0]),
        patch("pyperclip.copy", side_effect=lambda text: clipboard.__setitem__(0, text)),
    ):
        create_transcriber.return_value = AsyncMock(return_value="recognized speech")
        result = runner.invoke(app, ["transcribe", "--quiet", "--llm", "--clipboard"])
    assert result.exit_code != 0
    assert "LLM" in result.output
    assert clipboard[0] == "recognized speech"
