"""Tests for the retroactive transcribe-live diarization helper."""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from agent_cli.agents.diarize_live_session import (
    DiarizeLiveSessionOptions,
    LiveSegment,
    align_logged_segments_with_speakers,
    build_logged_transcript,
    build_retranscribe_request,
    infer_recording_sessions,
    parse_clock_time,
    run_retranscribe,
    run_session,
    select_recent_session,
    select_segments_in_range,
    session_basename,
    transcript_suffix,
)
from agent_cli.core.alignment import AlignedWord
from agent_cli.core.diarization import DiarizedSegment


def _segment(ts: str, filename: str, *, duration_seconds: float = 1.0) -> LiveSegment:
    return LiveSegment(
        timestamp=datetime.fromisoformat(ts),
        audio_file=Path(filename),
        duration_seconds=duration_seconds,
    )


def test_parse_clock_time_accepts_minute_and_second_precision() -> None:
    assert parse_clock_time("11:32").isoformat() == "11:32:00"
    assert parse_clock_time("11:32:45").isoformat() == "11:32:45"


def test_options_reject_conflicting_speaker_hints() -> None:
    with pytest.raises(ValueError, match="Use either"):
        DiarizeLiveSessionOptions(
            date=date.fromisoformat("2026-04-23"),
            start=parse_clock_time("11:32"),
            end=parse_clock_time("12:29"),
            speakers=3,
            min_speakers=2,
        )


def test_options_accept_last_session_without_times() -> None:
    options = DiarizeLiveSessionOptions(last_session=2, prepare_only=True)

    assert options.last_session == 2
    assert options.start is None
    assert options.end is None


def test_options_reject_enrollment_with_prepare_only() -> None:
    with pytest.raises(ValueError, match="Speaker identity enrollment"):
        DiarizeLiveSessionOptions(
            last_session=1,
            prepare_only=True,
            enroll_speakers="SPEAKER_00=Alice",
        )


def test_select_segments_in_range_filters_by_date_and_time() -> None:
    segments = [
        _segment("2026-04-23T11:31:59-07:00", "before.mp3", duration_seconds=0.5),
        _segment("2026-04-23T11:32:02-07:00", "overlap-start.mp3", duration_seconds=5.0),
        _segment("2026-04-23T12:00:00-07:00", "middle.mp3"),
        _segment("2026-04-23T12:29:05-07:00", "overlap-end.mp3", duration_seconds=10.0),
        _segment("2026-04-23T12:29:10-07:00", "after.mp3", duration_seconds=0.5),
        _segment("2026-04-24T12:00:00-07:00", "other-date.mp3"),
    ]

    selected = select_segments_in_range(
        segments,
        target_date=date.fromisoformat("2026-04-23"),
        start_time=parse_clock_time("11:32"),
        end_time=parse_clock_time("12:29"),
    )

    assert [segment.audio_file.name for segment in selected] == [
        "overlap-start.mp3",
        "middle.mp3",
        "overlap-end.mp3",
    ]


def test_select_segments_in_range_uses_saved_audio_duration_when_available(
    tmp_path: Path,
) -> None:
    saved = tmp_path / "saved.mp3"
    saved.write_bytes(b"mp3")
    segments = [
        LiveSegment(
            timestamp=datetime.fromisoformat("2026-04-23T11:32:01-07:00"),
            audio_file=saved,
            duration_seconds=0.2,
        ),
    ]

    with patch(
        "agent_cli.agents.diarize_live_session._saved_audio_duration_seconds",
        return_value=2.0,
    ):
        selected = select_segments_in_range(
            segments,
            target_date=date.fromisoformat("2026-04-23"),
            start_time=parse_clock_time("11:31:59"),
            end_time=parse_clock_time("11:32:00"),
        )

    assert [segment.audio_file.name for segment in selected] == ["saved.mp3"]


def test_infer_recording_sessions_groups_adjacent_chunks_by_gap() -> None:
    segments = [
        _segment("2026-04-23T10:00:10-07:00", "one.mp3", duration_seconds=10.0),
        _segment("2026-04-23T10:00:30-07:00", "two.mp3", duration_seconds=5.0),
        _segment("2026-04-23T10:20:00-07:00", "three.mp3", duration_seconds=5.0),
    ]

    sessions = infer_recording_sessions(segments, max_gap_seconds=60.0)

    assert [[segment.audio_file.name for segment in session] for session in sessions] == [
        ["one.mp3", "two.mp3"],
        ["three.mp3"],
    ]


def test_select_recent_session_picks_nth_most_recent_session() -> None:
    segments = [
        _segment("2026-04-23T10:00:10-07:00", "first-one.mp3", duration_seconds=10.0),
        _segment("2026-04-23T10:00:30-07:00", "first-two.mp3", duration_seconds=5.0),
        _segment("2026-04-23T11:00:00-07:00", "second.mp3", duration_seconds=5.0),
    ]

    selected = select_recent_session(segments, index=2, max_gap_seconds=60.0)

    assert [segment.audio_file.name for segment in selected] == ["first-one.mp3", "first-two.mp3"]


def test_run_retranscribe_uses_transcribe_config_defaults(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    options = DiarizeLiveSessionOptions(
        date=date.fromisoformat("2026-04-23"),
        start=parse_clock_time("11:32"),
        end=parse_clock_time("12:29"),
        retranscribe=True,
        diarize_format="json",
        hf_token="token",  # noqa: S106
    )
    combined_audio = tmp_path / "meeting.wav"
    combined_audio.write_bytes(b"wav")
    transcript_path = tmp_path / "meeting.json"
    mock_async_main = AsyncMock(return_value={"transcript": '{"segments": []}'})

    with (
        patch(
            "agent_cli.agents.diarize_live_session.agent_config.load_config",
            return_value={
                "defaults": {"openai_api_key": "cfg-key"},
                "transcribe": {
                    "asr_provider": "openai",
                    "llm_provider": "openai",
                    "asr_openai_model": "gpt-4o-mini-transcribe",
                    "asr_openai_base_url": "https://asr.example/v1",
                    "llm_openai_model": "gpt-5-mini",
                },
            },
        ),
        patch("agent_cli.agents.transcribe._async_main", mock_async_main),
    ):
        run_retranscribe(
            options,
            combined_audio,
            transcript_path,
            config_file="custom.toml",
        )

    assert transcript_path.read_text(encoding="utf-8") == '{"segments": []}\n'
    assert mock_async_main.await_args is not None
    kwargs = mock_async_main.await_args.kwargs
    assert kwargs["provider_cfg"].asr_provider == "openai"
    assert kwargs["provider_cfg"].llm_provider == "openai"
    assert kwargs["openai_asr_cfg"].asr_openai_model == "gpt-4o-mini-transcribe"
    assert kwargs["openai_asr_cfg"].openai_api_key == "cfg-key"
    assert kwargs["openai_asr_cfg"].openai_base_url == "https://asr.example/v1"
    assert kwargs["openai_llm_cfg"].llm_openai_model == "gpt-5-mini"


def test_run_retranscribe_reports_asr_failure(tmp_path: Path) -> None:
    options = DiarizeLiveSessionOptions(last_session=1, retranscribe=True)
    transcript_path = tmp_path / "transcript.txt"
    message = "Wyoming ASR server rejected the transcription: Set --default-language."
    with (
        patch("agent_cli.agents.diarize_live_session.agent_config.load_config", return_value={}),
        patch(
            "agent_cli.agents.transcribe._async_main",
            AsyncMock(return_value={"asr_error": message}),
        ),
        pytest.raises(RuntimeError, match="Set --default-language"),
    ):
        run_retranscribe(options, tmp_path / "audio.wav", transcript_path)
    assert not transcript_path.exists()


def test_run_retranscribe_passes_speaker_identity_options(tmp_path: Path) -> None:
    speaker_profiles_file = tmp_path / "speaker-profiles.json"
    options = DiarizeLiveSessionOptions(
        date=date.fromisoformat("2026-04-23"),
        start=parse_clock_time("11:32"),
        end=parse_clock_time("12:29"),
        retranscribe=True,
        hf_token="token",  # noqa: S106
        enroll_speakers="SPEAKER_00=Alice",
        speaker_profiles_file=speaker_profiles_file,
        speaker_match_threshold=0.8,
        remember_unknown_speakers=True,
    )
    combined_audio = tmp_path / "meeting.wav"
    combined_audio.write_bytes(b"wav")
    transcript_path = tmp_path / "meeting.txt"
    mock_async_main = AsyncMock(return_value={"transcript": "[Alice]: hello"})

    with (
        patch("agent_cli.agents.diarize_live_session.agent_config.load_config", return_value={}),
        patch("agent_cli.agents.transcribe._async_main", mock_async_main),
    ):
        run_retranscribe(options, combined_audio, transcript_path)

    assert mock_async_main.await_args is not None
    diarization_cfg = mock_async_main.await_args.kwargs["diarization_cfg"]
    assert diarization_cfg.enroll_speakers == "SPEAKER_00=Alice"
    assert diarization_cfg.speaker_profiles_file == speaker_profiles_file
    assert diarization_cfg.speaker_match_threshold == 0.8
    assert diarization_cfg.remember_unknown_speakers is True


def test_run_session_passes_config_file_to_retranscribe(tmp_path: Path) -> None:
    segment_audio = tmp_path / "segment.mp3"
    segment_audio.write_bytes(b"mp3")
    log_path = tmp_path / "transcriptions.jsonl"
    log_path.write_text(
        json.dumps(
            {
                "timestamp": "2026-04-23T11:32:02-07:00",
                "audio_file": str(segment_audio),
                "duration_seconds": 5.0,
                "raw_output": "hello",
            },
        )
        + "\n",
        encoding="utf-8",
    )
    output_dir = tmp_path / "out"

    with (
        patch("agent_cli.agents.diarize_live_session.write_ffconcat_manifest"),
        patch("agent_cli.agents.diarize_live_session.combine_segments"),
        patch("agent_cli.agents.diarize_live_session.save_metadata"),
        patch(
            "agent_cli.agents.diarize_live_session._saved_audio_duration_seconds", return_value=5.0
        ),
        patch("agent_cli.agents.diarize_live_session.run_retranscribe") as mock_run,
    ):
        options = DiarizeLiveSessionOptions(
            date=date.fromisoformat("2026-04-23"),
            start=parse_clock_time("11:32"),
            end=parse_clock_time("12:29"),
            transcription_log=log_path,
            output_dir=output_dir,
            retranscribe=True,
            hf_token="token",  # noqa: S106
            speaker_profiles_file=tmp_path / "speaker-profiles.json",
        )
        exit_code = run_session(
            options,
            config_file="custom.toml",
        )

    assert exit_code == 0
    assert mock_run.call_args.kwargs["config_file"] == "custom.toml"


def test_run_session_selects_last_inferred_session(tmp_path: Path) -> None:
    audio_files = [tmp_path / f"{name}.mp3" for name in ("first-one", "first-two", "second")]
    for audio_file in audio_files:
        audio_file.write_bytes(b"mp3")
    log_path = tmp_path / "transcriptions.jsonl"
    entries = [
        {
            "timestamp": "2026-04-23T10:00:10-07:00",
            "audio_file": str(audio_files[0]),
            "duration_seconds": 10.0,
            "raw_output": "first",
        },
        {
            "timestamp": "2026-04-23T10:00:30-07:00",
            "audio_file": str(audio_files[1]),
            "duration_seconds": 5.0,
            "raw_output": "session",
        },
        {
            "timestamp": "2026-04-23T11:00:00-07:00",
            "audio_file": str(audio_files[2]),
            "duration_seconds": 5.0,
            "raw_output": "second",
        },
    ]
    log_path.write_text(
        "\n".join(json.dumps(entry) for entry in entries) + "\n",
        encoding="utf-8",
    )

    with (
        patch("agent_cli.agents.diarize_live_session.write_ffconcat_manifest"),
        patch("agent_cli.agents.diarize_live_session.combine_segments"),
        patch("agent_cli.agents.diarize_live_session.save_metadata") as mock_save_metadata,
        patch(
            "agent_cli.agents.diarize_live_session._saved_audio_duration_seconds",
            return_value=1.0,
        ),
    ):
        options = DiarizeLiveSessionOptions(
            last_session=2,
            session_gap=60,
            transcription_log=log_path,
            output_dir=tmp_path / "out",
            speaker_profiles_file=tmp_path / "speaker-profiles.json",
            prepare_only=True,
        )
        exit_code = run_session(
            options,
        )

    assert exit_code == 0
    selected = mock_save_metadata.call_args.kwargs["segments"]
    assert [segment.audio_file.name for segment in selected] == ["first-one.mp3", "first-two.mp3"]


def test_session_basename_uses_selected_time_range() -> None:
    segments = [
        _segment("2026-04-23T11:32:00-07:00", "one.mp3"),
        _segment("2026-04-23T12:29:00-07:00", "two.mp3"),
    ]

    assert session_basename(segments) == "live_20260423_113200_122900"


def test_build_logged_transcript_concatenates_non_empty_segment_text() -> None:
    segments = [
        LiveSegment(
            timestamp=datetime.fromisoformat("2026-04-23T11:32:00-07:00"),
            audio_file=Path("one.mp3"),
            duration_seconds=1.0,
            raw_output="Hello there.",
        ),
        LiveSegment(
            timestamp=datetime.fromisoformat("2026-04-23T11:33:00-07:00"),
            audio_file=Path("two.mp3"),
            duration_seconds=1.0,
            raw_output="  General Kenobi!  ",
        ),
        LiveSegment(
            timestamp=datetime.fromisoformat("2026-04-23T11:34:00-07:00"),
            audio_file=Path("three.mp3"),
            duration_seconds=1.0,
            raw_output=None,
        ),
    ]

    assert build_logged_transcript(segments) == "Hello there. General Kenobi!"


def test_build_retranscribe_request_uses_speaker_hints() -> None:
    options = DiarizeLiveSessionOptions(
        date=date.fromisoformat("2026-04-23"),
        start=parse_clock_time("11:32"),
        end=parse_clock_time("12:29"),
        speakers=3,
        align_words=True,
        diarize_format="json",
        hf_token="token",  # noqa: S106
    )

    request = build_retranscribe_request(options, Path("meeting.wav"))

    assert request == {
        "audio_file": "meeting.wav",
        "diarize_format": "json",
        "min_speakers": 3,
        "max_speakers": 3,
        "align_words": True,
        "align_language": "en",
        "hf_token": True,
    }


def test_transcript_suffix_matches_diarize_format() -> None:
    assert transcript_suffix("inline") == ".txt"
    assert transcript_suffix("json") == ".json"


def test_align_logged_segments_with_speakers_offsets_words_per_chunk() -> None:
    segments = [
        LiveSegment(
            timestamp=datetime.fromisoformat("2026-04-23T11:32:00-07:00"),
            audio_file=Path("one.mp3"),
            duration_seconds=2.0,
            raw_output="hello there",
        ),
        LiveSegment(
            timestamp=datetime.fromisoformat("2026-04-23T11:32:05-07:00"),
            audio_file=Path("two.mp3"),
            duration_seconds=3.0,
            raw_output="general kenobi",
        ),
    ]
    speaker_segments = [
        DiarizedSegment(speaker="SPEAKER_00", start=0.0, end=2.5),
        DiarizedSegment(speaker="SPEAKER_01", start=2.5, end=5.5),
    ]

    with (
        patch(
            "agent_cli.agents.diarize_live_session.align",
            side_effect=[
                [
                    AlignedWord(word="hello", start=0.0, end=0.4),
                    AlignedWord(word="there", start=0.4, end=0.8),
                ],
                [
                    AlignedWord(word="general", start=0.0, end=0.5),
                    AlignedWord(word="kenobi", start=0.5, end=0.9),
                ],
            ],
        ),
        patch(
            "agent_cli.agents.diarize_live_session._saved_audio_duration_seconds",
            side_effect=[2.0, 3.0],
        ),
        patch("agent_cli.agents.diarize_live_session._logged_alignment_device", return_value="cpu"),
    ):
        result = align_logged_segments_with_speakers(
            segments=segments,
            speaker_segments=speaker_segments,
        )

    assert [segment.speaker for segment in result] == ["SPEAKER_00", "SPEAKER_01"]
    assert result[0].text == "hello there general"
    assert result[1].text == "kenobi"


def test_align_logged_segments_with_speakers_uses_saved_audio_duration_offsets() -> None:
    segments = [
        LiveSegment(
            timestamp=datetime.fromisoformat("2026-04-23T11:32:00-07:00"),
            audio_file=Path("one.mp3"),
            duration_seconds=2.0,
            raw_output="hello",
        ),
        LiveSegment(
            timestamp=datetime.fromisoformat("2026-04-23T11:32:05-07:00"),
            audio_file=Path("two.mp3"),
            duration_seconds=2.0,
            raw_output="general kenobi",
        ),
    ]
    speaker_segments = [
        DiarizedSegment(speaker="SPEAKER_00", start=0.0, end=2.5),
        DiarizedSegment(speaker="SPEAKER_01", start=2.5, end=5.5),
    ]

    with (
        patch(
            "agent_cli.agents.diarize_live_session.align",
            side_effect=[
                [AlignedWord(word="hello", start=0.0, end=0.4)],
                [
                    AlignedWord(word="general", start=0.0, end=0.2),
                    AlignedWord(word="kenobi", start=0.2, end=0.4),
                ],
            ],
        ),
        patch(
            "agent_cli.agents.diarize_live_session._saved_audio_duration_seconds",
            side_effect=[2.6, 2.0],
        ),
        patch("agent_cli.agents.diarize_live_session._logged_alignment_device", return_value="cpu"),
    ):
        result = align_logged_segments_with_speakers(
            segments=segments,
            speaker_segments=speaker_segments,
        )

    assert [segment.speaker for segment in result] == ["SPEAKER_00", "SPEAKER_01"]
    assert result[0].text == "hello"
    assert result[1].text == "general kenobi"
