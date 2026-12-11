"""Tests for @requires_extras decorator functionality."""

from __future__ import annotations

import ast
import os
import sys
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

import pytest
import typer

from agent_cli.core import process
from agent_cli.core.deps import (
    EXTRAS,
    _check_and_install_extras,
    _find_python_incompatible_extras,
    _find_runtime_uv,
    _get_auto_install_setting,
    _get_install_hint,
    _install_via_uv_tool,
    _maybe_reexec_after_install,
    _maybe_reexec_with_uvx,
    _resolve_extras_for_install,
    _should_skip_extra_check_for_process_control,
    get_combined_install_hint,
    install_extras_impl,
    requires_extras,
)


class TestRequiresExtrasDecorator:
    """Test the requires_extras decorator functionality."""

    def test_decorator_stores_extras_on_function(self) -> None:
        """The decorator should store required extras on the function."""

        @requires_extras("audio", "llm")
        def sample_command() -> str:
            return "success"

        assert hasattr(sample_command, "_required_extras")
        assert sample_command._required_extras == ("audio", "llm")

    def test_decorator_uses_runtime_extras_resolver(self) -> None:
        """Commands can choose concrete extras after Typer parses options."""

        def resolve_extras(kwargs: dict[str, object]) -> tuple[str, ...]:
            backend = kwargs["backend"]
            return ("server", str(backend), "wyoming")

        @requires_extras(
            "server",
            "piper|kokoro",
            "wyoming",
            resolve_extras=resolve_extras,
        )
        def sample_command(*, backend: str) -> str:
            return f"success:{backend}"

        with patch("agent_cli.core.deps._check_and_install_extras", return_value=[]) as mock_check:
            assert sample_command(backend="kokoro") == "success:kokoro"

        mock_check.assert_called_once_with(("server", "kokoro", "wyoming"))
        assert getattr(sample_command, "_required_extras") == (  # noqa: B009
            "server",
            "piper|kokoro",
            "wyoming",
        )

    def test__get_install_hint_with_pipe_syntax(self) -> None:
        """Pipe syntax shows all alternatives in the hint."""
        hint = _get_install_hint("piper|kokoro")
        assert "requires one of:" in hint
        assert "'piper'" in hint
        assert "'kokoro'" in hint
        # Brackets are escaped for rich markup (\\[)
        assert "agent-cli\\[piper]" in hint
        assert "agent-cli\\[kokoro]" in hint

    def test_commands_with_alternative_extras_have_runtime_resolver(self) -> None:
        """Alternative extras on commands need a resolver for explicit backend options."""
        repo_root = Path(__file__).resolve().parents[1]
        violations: list[str] = []

        for path in (repo_root / "agent_cli").rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                    continue

                for decorator in node.decorator_list:
                    if not isinstance(decorator, ast.Call):
                        continue

                    func = decorator.func
                    if not isinstance(func, ast.Name) or func.id != "requires_extras":
                        continue

                    extras = [
                        arg.value
                        for arg in decorator.args
                        if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
                    ]
                    if not any("|" in extra for extra in extras):
                        continue

                    has_resolver = any(
                        keyword.arg == "resolve_extras" for keyword in decorator.keywords
                    )
                    if not has_resolver:
                        violations.append(f"{path.relative_to(repo_root)}:{node.lineno}")

        assert not violations, (
            "requires_extras alternatives choose a default extra during auto-install. "
            "Pass resolve_extras for commands with alternative extras: " + ", ".join(violations)
        )


class TestExtrasMetadata:
    """Test the _extras.json metadata is properly structured."""

    def test_extras_dict_structure(self) -> None:
        """EXTRAS dict should have proper structure."""
        assert isinstance(EXTRAS, dict)
        for name, value in EXTRAS.items():
            assert isinstance(name, str)
            assert isinstance(value, tuple)
            assert len(value) == 2
            desc, packages = value
            assert isinstance(desc, str)
            assert isinstance(packages, list)
            assert all(isinstance(pkg, str) for pkg in packages)

    def test_essential_extras_present(self) -> None:
        """Essential extras should be defined."""
        essential = ["audio", "llm", "rag", "memory", "vad"]
        for extra in essential:
            assert extra in EXTRAS, f"Missing essential extra: {extra}"


class TestAutoInstallSetting:
    """Test the auto-install extras configuration."""

    def test_default_is_enabled(self) -> None:
        """Auto-install should be enabled by default."""
        env = dict(os.environ)
        env.pop("AGENT_CLI_NO_AUTO_INSTALL", None)
        with (
            patch.dict(os.environ, env, clear=True),
            patch("agent_cli.core.deps.load_config", return_value={}),
        ):
            assert _get_auto_install_setting() is True

    def test_env_var_disables(self) -> None:
        """AGENT_CLI_NO_AUTO_INSTALL=1 should disable auto-install."""
        with patch.dict(os.environ, {"AGENT_CLI_NO_AUTO_INSTALL": "1"}):
            assert _get_auto_install_setting() is False

    def test_env_var_true_disables(self) -> None:
        """AGENT_CLI_NO_AUTO_INSTALL=true should disable auto-install."""
        with patch.dict(os.environ, {"AGENT_CLI_NO_AUTO_INSTALL": "true"}):
            assert _get_auto_install_setting() is False

    def test_env_var_yes_disables(self) -> None:
        """AGENT_CLI_NO_AUTO_INSTALL=yes should disable auto-install."""
        with patch.dict(os.environ, {"AGENT_CLI_NO_AUTO_INSTALL": "yes"}):
            assert _get_auto_install_setting() is False

    def test_config_file_disables(self) -> None:
        """Config [settings] section with auto_install_extras = false should disable."""
        env = dict(os.environ)
        env.pop("AGENT_CLI_NO_AUTO_INSTALL", None)
        with (
            patch.dict(os.environ, env, clear=True),
            patch(
                "agent_cli.core.deps.load_config",
                return_value={"settings": {"auto_install_extras": False}},
            ),
        ):
            assert _get_auto_install_setting() is False

    def test_config_file_enables(self) -> None:
        """Config [settings] section with auto_install_extras = true should enable."""
        env = dict(os.environ)
        env.pop("AGENT_CLI_NO_AUTO_INSTALL", None)
        with (
            patch.dict(os.environ, env, clear=True),
            patch(
                "agent_cli.core.deps.load_config",
                return_value={"settings": {"auto_install_extras": True}},
            ),
        ):
            assert _get_auto_install_setting() is True

    def test_env_var_takes_precedence(self) -> None:
        """Environment variable should take precedence over config file."""
        with (
            patch.dict(os.environ, {"AGENT_CLI_NO_AUTO_INSTALL": "1"}),
            patch(
                "agent_cli.core.deps.load_config",
                return_value={"settings": {"auto_install_extras": True}},
            ),
        ):
            assert _get_auto_install_setting() is False


class TestResolveExtrasForInstall:
    """Test the _resolve_extras_for_install function."""

    def test_passes_through_simple_extras(self) -> None:
        """Simple extras without | should pass through unchanged."""
        result = _resolve_extras_for_install(("audio", "llm"))
        assert result == ["audio", "llm"]

    def test_resolves_alternatives_to_first_when_none_installed(self) -> None:
        """Alternatives like 'piper|kokoro' should pick the first option when none installed."""
        with patch("agent_cli.core.deps._check_extra_installed", return_value=False):
            result = _resolve_extras_for_install(("audio", "piper|kokoro"))
            assert result == ["audio", "piper"]

    def test_resolves_alternatives_to_installed(self) -> None:
        """Alternatives should pick the installed one if present."""

        def check_installed(extra: str) -> bool:
            return extra == "kokoro"

        with patch("agent_cli.core.deps._check_extra_installed", side_effect=check_installed):
            result = _resolve_extras_for_install(("piper|kokoro",))
            assert result == ["kokoro"]


class TestCheckAndInstallExtras:
    """Test the _check_and_install_extras function."""

    @pytest.mark.usefixtures("check_real_extras")
    @pytest.mark.parametrize("auto_install", [True, False])
    @pytest.mark.parametrize("uv_path", [None, "uv"])
    @pytest.mark.parametrize(
        ("package", "old_version"),
        [("transformers", "5.16.1"), ("torch", "2.5.1"), ("jinja2", "3.1.5")],
    )
    def test_whisper_transformers_detects_stale_install(
        self, auto_install: bool, uv_path: str | None, package: str, old_version: str
    ) -> None:
        """Old but importable dependencies must trigger repair or an install hint."""
        installed = {
            "transformers": "5.27.0",
            "torch": "2.6.0+cu124",
            "jinja2": "3.1.6",
            "librosa": "0.10.0",
        }
        compatible = installed[package]
        installed[package] = old_version

        def upgrade(cmd: list[str], **_kwargs: object) -> CompletedProcess[bytes]:
            installed[package] = compatible
            return CompletedProcess(cmd, 0)

        with (
            patch("agent_cli.core.deps.find_spec", return_value=object()),
            patch("agent_cli.core.deps.installed_version", side_effect=installed.__getitem__),
            patch("agent_cli.core.deps._get_auto_install_setting", return_value=auto_install),
            patch("agent_cli.core.deps._is_uvx_cache", return_value=False),
            patch("agent_cli.core.deps.is_uv_tool_install", return_value=False),
            patch("agent_cli.core.deps._in_virtualenv", return_value=True),
            patch("agent_cli.core.deps._find_runtime_uv", return_value=uv_path),
            patch("agent_cli.core.deps.subprocess.run", side_effect=upgrade) as mock_install,
            patch("agent_cli.core.deps._maybe_reexec_after_install"),
            patch("agent_cli.core.deps.print_error_message") as mock_error,
        ):
            result = _check_and_install_extras(("whisper-transformers",))

        if auto_install:
            assert not result
            cmd = (
                [uv_path, "pip", "install", "--python", sys.executable]
                if uv_path
                else [sys.executable, "-m", "pip", "install"]
            )
            mock_install.assert_called_once_with(
                [
                    *cmd,
                    "fastapi[standard]",
                    "packaging",
                    "jinja2>=3.1.6",
                    "librosa>=0.10.0",
                    "torch>=2.6",
                    "transformers>=5.27.0",
                ],
                check=False,
                capture_output=True,
            )
            mock_error.assert_not_called()
        else:
            assert result == ["whisper-transformers"]
            mock_install.assert_not_called()
            assert "agent-cli install-extras whisper-transformers" in mock_error.call_args.args[0]

    def test_returns_empty_when_all_installed(self) -> None:
        """Should return empty list when all extras are already installed."""
        with patch("agent_cli.core.deps._check_extra_installed", return_value=True):
            result = _check_and_install_extras(("audio", "llm"))
            assert result == []

    def test_returns_missing_when_auto_install_disabled(self) -> None:
        """Should return missing list without installing when disabled."""
        with (
            patch("agent_cli.core.deps._check_extra_installed", return_value=False),
            patch("agent_cli.core.deps._get_auto_install_setting", return_value=False),
            patch("agent_cli.core.deps.print_error_message") as mock_error,
        ):
            result = _check_and_install_extras(("fake-extra",))
            assert result == ["fake-extra"]
            mock_error.assert_called_once()

    def test_returns_missing_when_install_fails(self) -> None:
        """Should return missing list when auto-install fails."""
        with (
            patch("agent_cli.core.deps._check_extra_installed", return_value=False),
            patch("agent_cli.core.deps._get_auto_install_setting", return_value=True),
            patch("agent_cli.core.deps._try_auto_install", return_value=False),
            patch("agent_cli.core.deps.print_error_message") as mock_error,
        ):
            result = _check_and_install_extras(("fake-extra",))
            assert result == ["fake-extra"]
            mock_error.assert_called_once()
            assert "Auto-install failed" in mock_error.call_args[0][0]

    def test_returns_missing_for_python_incompatible_extra_without_installing(self) -> None:
        """Python-incompatible extras should fail before auto-install."""
        with (
            patch("agent_cli.core.deps._check_extra_installed", return_value=False),
            patch("agent_cli.core.deps._get_auto_install_setting", return_value=True),
            patch(
                "agent_cli.core.deps._find_python_incompatible_extras",
                return_value=["nemo-whisper"],
            ),
            patch("agent_cli.core.deps._try_auto_install") as mock_install,
            patch("agent_cli.core.deps.print_error_message") as mock_error,
        ):
            result = _check_and_install_extras(("nemo-whisper", "wyoming"))
            assert result == ["nemo-whisper", "wyoming"]
            mock_install.assert_not_called()
            message = mock_error.call_args[0][0]
            assert "nemo-whisper is not supported on Python" in message
            assert "Python 3.13" in message

    def test_python_incompatible_extra_detection(self) -> None:
        """NeMo should use the uv override path on Python 3.14 when available."""
        assert _find_python_incompatible_extras(["nemo-whisper"], python_version=(3, 13)) == []
        assert (
            _find_python_incompatible_extras(
                ["nemo-whisper"],
                python_version=(3, 14),
                uv_available=True,
            )
            == []
        )
        assert _find_python_incompatible_extras(
            ["nemo-whisper"],
            python_version=(3, 14),
            uv_available=False,
        ) == ["nemo-whisper"]

    def test_python_incompatible_extra_detection_uses_bundled_uv(self, tmp_path: Path) -> None:
        """Bundled uv should enable NeMo runtime overrides even when uv is not on PATH."""
        uv_path = tmp_path / "uv"
        uv_path.touch()
        uv_path.chmod(0o755)

        with (
            patch.dict(os.environ, {"AGENTCLI_BUNDLED_UV": str(uv_path)}, clear=True),
            patch("agent_cli.core.deps.shutil.which", return_value=None),
        ):
            assert _find_runtime_uv() == str(uv_path)
            assert (
                _find_python_incompatible_extras(
                    ["nemo-whisper"],
                    python_version=(3, 14),
                )
                == []
            )

    def test_uvx_cache_reexec_uses_bundled_uv_with_nemo_overrides(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """uvx-cache NeMo commands should re-exec via bundled uv with runtime overrides."""
        uv_path = tmp_path / "uv"
        uv_path.touch()
        uv_path.chmod(0o755)
        package_source = tmp_path / "agent_cli.whl"
        captured: dict[str, object] = {}

        def fake_execvpe(file: str, cmd: list[str], env: dict[str, str]) -> None:
            captured["file"] = file
            captured["cmd"] = cmd
            captured["env"] = env

        monkeypatch.setenv("AGENTCLI_BUNDLED_UV", str(uv_path))
        monkeypatch.setenv("AGENTCLI_PACKAGE_SOURCE", str(package_source))
        monkeypatch.setattr("agent_cli.core.deps.shutil.which", lambda _: None)
        monkeypatch.setattr("agent_cli.core.deps._is_uvx_cache", lambda: True)
        monkeypatch.setattr("agent_cli.core.deps.os.execvpe", fake_execvpe)
        monkeypatch.setattr(
            "sys.argv",
            ["agent-cli", "server", "asr", "--backend", "nemo"],
        )

        _maybe_reexec_with_uvx(["server", "nemo-whisper", "wyoming"])

        cmd = captured["cmd"]
        assert isinstance(cmd, list)
        assert cmd[:5] == [str(uv_path), "tool", "run", "--python", "3.13"]
        assert "--overrides" in cmd
        assert "nemo-whisper.txt" in cmd[cmd.index("--overrides") + 1]
        assert "--with" in cmd
        assert (
            "NVIDIA-NeMo/NeMo.git@be23ce1ee6594da3d7fa2f37e603d3b3ba230a9e"
            in cmd[cmd.index("--with") + 1]
        )
        assert cmd[cmd.index("--from") + 1] == f"{package_source}[server,nemo-whisper,wyoming]"
        assert cmd[-4:] == ["server", "asr", "--backend", "nemo"]

    def test_uv_pip_install_uses_nemo_git_override(self) -> None:
        """Uv pip installs NeMo from a pinned Git revision with the kaldialign override."""
        with (
            patch("agent_cli.core.deps.is_uv_tool_install", return_value=False),
            patch(
                "agent_cli.core.deps._install_cmd",
                return_value=["uv", "pip", "install", "--python", "/bin/python"],
            ),
            patch("agent_cli.core.deps.subprocess.run") as mock_run,
        ):
            mock_run.return_value.returncode = 0

            assert install_extras_impl(["nemo-whisper"], quiet=True) is True

        cmd = mock_run.call_args.args[0]
        assert "--overrides" in cmd
        assert "nemo-whisper.txt" in cmd[cmd.index("--overrides") + 1]
        assert (
            "nemo-toolkit[asr] @ "
            "git+https://github.com/NVIDIA-NeMo/NeMo.git@"
            "be23ce1ee6594da3d7fa2f37e603d3b3ba230a9e"
        ) in cmd
        assert "nemo_toolkit[asr]>=2.2.0" not in cmd

    def test_uv_tool_install_uses_nemo_git_override(self) -> None:
        """Uv tool installs NeMo from a pinned Git revision with override."""
        with (
            patch("agent_cli.core.deps._get_current_uv_tool_extras", return_value=["server"]),
            patch("agent_cli.core.deps.subprocess.run") as mock_run,
            patch("sys.version_info", (3, 14, 1)),
        ):
            mock_run.return_value.returncode = 0

            assert _install_via_uv_tool(["server", "nemo-whisper"], quiet=True) is True

        cmd = mock_run.call_args.args[0]
        assert cmd[:3] == ["uv", "tool", "install"]
        assert "agent-cli[nemo-whisper,server]" in cmd
        assert "--with" in cmd
        assert (
            cmd[cmd.index("--with") + 1] == "nemo-toolkit[asr] @ "
            "git+https://github.com/NVIDIA-NeMo/NeMo.git@"
            "be23ce1ee6594da3d7fa2f37e603d3b3ba230a9e"
        )
        assert "--overrides" in cmd
        assert "nemo-whisper.txt" in cmd[cmd.index("--overrides") + 1]

    def test_nemo_override_file_pins_nemo_git_requirement(self) -> None:
        """Override file should replace released NeMo pins with the Git revision."""
        override = Path("agent_cli/_overrides/nemo-whisper.txt").read_text()
        assert "kaldialign==0.9.3" in override
        assert (
            "nemo-toolkit[asr] @ "
            "git+https://github.com/NVIDIA-NeMo/NeMo.git@"
            "be23ce1ee6594da3d7fa2f37e603d3b3ba230a9e"
        ) in override

    def test_nemo_python314_hint_prefers_runtime_installer(self) -> None:
        """Python 3.14 NeMo hints should prefer the uv-aware runtime installer."""
        with (
            patch("sys.version_info", (3, 14, 1)),
            patch("agent_cli.core.deps._supports_uv_runtime_override", return_value=True),
        ):
            hint = get_combined_install_hint(["nemo-whisper", "wyoming"])

        assert "agent-cli install-extras nemo-whisper wyoming" in hint
        assert 'uv tool install "agent-cli\\[nemo-whisper,wyoming]"' not in hint

    def test_returns_empty_when_install_succeeds(self) -> None:
        """Should return empty list when auto-install succeeds."""
        check_results = iter([False, True])  # First call: missing, second: installed
        with (
            patch(
                "agent_cli.core.deps._check_extra_installed",
                side_effect=lambda _: next(check_results),
            ),
            patch("agent_cli.core.deps._get_auto_install_setting", return_value=True),
            patch("agent_cli.core.deps._try_auto_install", return_value=True),
            patch("agent_cli.core.deps._maybe_reexec_after_install"),  # Prevent actual re-exec
        ):
            result = _check_and_install_extras(("fake-extra",))
            assert result == []

    def test_returns_still_missing_after_partial_install(self) -> None:
        """Should return still-missing extras after install completes."""
        # First check: missing, install succeeds, second check: still missing
        with (
            patch("agent_cli.core.deps._check_extra_installed", return_value=False),
            patch("agent_cli.core.deps._get_auto_install_setting", return_value=True),
            patch("agent_cli.core.deps._try_auto_install", return_value=True),
            patch("agent_cli.core.deps._maybe_reexec_after_install"),  # Prevent actual re-exec
            patch("agent_cli.core.deps.print_error_message") as mock_error,
        ):
            result = _check_and_install_extras(("fake-extra",))
            assert result == ["fake-extra"]
            mock_error.assert_called_once()
            assert "not visible" in mock_error.call_args[0][0]


class TestReexecBehavior:
    """Test re-exec behavior after auto-install."""

    def test_reexec_uses_original_argv0(self) -> None:
        """Re-exec should preserve the command path that launched agent-cli."""
        with (
            patch("agent_cli.core.deps._maybe_exec_with_marker") as mock_reexec,
            patch("sys.argv", ["/custom/bin/agent-cli", "transcribe", "--toggle"]),
        ):
            _maybe_reexec_after_install()

        mock_reexec.assert_called_once_with(
            ["/custom/bin/agent-cli", "transcribe", "--toggle"],
            "Re-running with installed extras...",
        )

    def test_reexec_falls_back_to_python_module_when_argv0_missing(self) -> None:
        """Re-exec should still work if argv[0] is unavailable."""
        with (
            patch("agent_cli.core.deps._maybe_exec_with_marker") as mock_reexec,
            patch("sys.argv", ["", "transcribe", "--toggle"]),
            patch("sys.executable", "/usr/bin/python3"),
        ):
            _maybe_reexec_after_install()

        mock_reexec.assert_called_once_with(
            ["/usr/bin/python3", "-m", "agent_cli.cli", "transcribe", "--toggle"],
            "Re-running with installed extras...",
        )


class TestProcessControlBypass:
    """Test process-control bypasses for dependency checks."""

    def test_skip_for_stop_and_status(self) -> None:
        """Stop/status commands should not trigger extra checks."""
        assert _should_skip_extra_check_for_process_control({"stop": True}, "transcribe") is True
        assert _should_skip_extra_check_for_process_control({"status": True}, "transcribe") is True

    def test_skip_for_toggle_when_process_running(self) -> None:
        """Toggle should bypass extra checks when it is acting as stop."""
        with patch(
            "agent_cli.core.process.get_process_status",
            return_value=process.ProcessStatus("transcribe", running=True, pid=123),
        ):
            assert (
                _should_skip_extra_check_for_process_control({"toggle": True}, "transcribe") is True
            )

    def test_no_skip_for_toggle_when_process_not_running(self) -> None:
        """Toggle start still needs dependency checks."""
        with patch(
            "agent_cli.core.process.get_process_status",
            return_value=process.ProcessStatus("transcribe", running=False, pid=None),
        ):
            assert (
                _should_skip_extra_check_for_process_control({"toggle": True}, "transcribe")
                is False
            )

    def test_decorator_skips_extra_checks_for_toggle_stop(self) -> None:
        """Decorated commands should stop an existing process without installing extras."""
        with (
            patch(
                "agent_cli.core.process.get_process_status",
                return_value=process.ProcessStatus("transcribe", running=True, pid=123),
            ),
            patch("agent_cli.core.deps._check_and_install_extras") as mock_check,
        ):

            @requires_extras("audio", process_name="transcribe")
            def my_command(**kwargs: object) -> str:
                assert kwargs["toggle"] is True
                return "stopped"

            assert my_command(toggle=True) == "stopped"

        mock_check.assert_not_called()


class TestDecoratorIntegration:
    """Test the requires_extras decorator end-to-end behavior."""

    def test_calls_function_when_extras_installed(self) -> None:
        """Decorated function should run when extras are installed."""
        with patch("agent_cli.core.deps._check_extra_installed", return_value=True):

            @requires_extras("audio")
            def my_command() -> str:
                return "success"

            assert my_command() == "success"

    def test_exits_when_extras_missing_and_auto_install_disabled(self) -> None:
        """Should exit when extras missing and auto-install is disabled."""
        with (
            patch("agent_cli.core.deps._check_extra_installed", return_value=False),
            patch("agent_cli.core.deps._get_auto_install_setting", return_value=False),
            patch("agent_cli.core.deps.print_error_message"),
        ):

            @requires_extras("fake-extra")
            def my_command() -> str:
                return "success"

            with pytest.raises(typer.Exit) as exc_info:
                my_command()
            assert exc_info.value.exit_code == 1

    def test_auto_installs_and_runs_on_success(self) -> None:
        """Should auto-install, then run the function on success."""
        check_results = iter([False, True])  # Missing first, then installed
        with (
            patch(
                "agent_cli.core.deps._check_extra_installed",
                side_effect=lambda _: next(check_results),
            ),
            patch("agent_cli.core.deps._get_auto_install_setting", return_value=True),
            patch("agent_cli.core.deps._try_auto_install", return_value=True),
            patch("agent_cli.core.deps._maybe_reexec_after_install"),  # Prevent actual re-exec
        ):

            @requires_extras("fake-extra")
            def my_command() -> str:
                return "success"

            assert my_command() == "success"

    def test_exits_when_auto_install_fails(self) -> None:
        """Should exit when auto-install fails."""
        with (
            patch("agent_cli.core.deps._check_extra_installed", return_value=False),
            patch("agent_cli.core.deps._get_auto_install_setting", return_value=True),
            patch("agent_cli.core.deps._try_auto_install", return_value=False),
            patch("agent_cli.core.deps.print_error_message"),
        ):

            @requires_extras("fake-extra")
            def my_command() -> str:
                return "success"

            with pytest.raises(typer.Exit) as exc_info:
                my_command()
            assert exc_info.value.exit_code == 1
