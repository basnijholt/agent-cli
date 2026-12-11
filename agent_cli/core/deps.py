"""Helpers for optional dependency checks."""

from __future__ import annotations

import functools
import importlib
import json
import os
import shutil
import subprocess
import sys
import tomllib
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as installed_version
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

import typer

from agent_cli.config import load_config
from agent_cli.core.utils import console, err_console, print_error_message

if TYPE_CHECKING:
    from collections.abc import Callable

F = TypeVar("F", bound="Callable[..., object]")

# Marker to prevent infinite re-exec loops
_REEXEC_MARKER = "_AGENT_CLI_REEXEC"


_EXTRA_PYTHON_MAX_EXCLUSIVE: dict[str, tuple[int, int]] = {
    "nemo-whisper": (3, 14),
}

_NEMO_GIT_REF = "be23ce1ee6594da3d7fa2f37e603d3b3ba230a9e"
_NEMO_GIT_REQUIREMENT = (
    f"nemo-toolkit[asr] @ git+https://github.com/NVIDIA-NeMo/NeMo.git@{_NEMO_GIT_REF}"
)

_EXTRA_UV_RUNTIME_REQUIREMENTS: dict[str, tuple[str, ...]] = {
    # NeMo 2.7.3 cannot load parakeet-unified-en-0.6b and still caps
    # kaldialign below the first Python 3.14 macOS wheel. Keep agent-cli's
    # public extra publishable, and apply this pinned Git build plus override
    # only for runtime uv installs.
    "nemo-whisper": (_NEMO_GIT_REQUIREMENT,),
}

_OVERRIDES_DIR = Path(__file__).parent.parent / "_overrides"


# -- Settings --


def _get_auto_install_setting() -> bool:
    """Check if auto-install is enabled (default: True)."""
    if os.environ.get("AGENT_CLI_NO_AUTO_INSTALL", "").lower() in ("1", "true", "yes"):
        return False
    return load_config().get("settings", {}).get("auto_install_extras", True)


# -- Environment Detection --


def _is_uvx_cache() -> bool:
    """Check if running from uvx cache (ephemeral) vs uv tool (persistent)."""
    # uvx uses ~/.cache/uv/archive-v0/... (or AppData\Local\uv\cache on Windows)
    # uv tool uses ~/.local/share/uv/tools/... (or AppData\Local\uv\tools on Windows)
    # Use as_posix() for cross-platform forward-slash paths
    prefix_str = Path(sys.prefix).resolve().as_posix()
    return "/cache/uv/" in prefix_str or "/archive-v" in prefix_str


def _find_runtime_uv() -> str | None:
    """Find uv for runtime dependency installs, including bundled app uv."""
    for env_name in ("AGENTCLI_UV_PATH", "AGENTCLI_BUNDLED_UV"):
        value = os.environ.get(env_name)
        if not value:
            continue
        uv_path = Path(value).expanduser()
        if uv_path.is_file() and os.access(uv_path, os.X_OK):
            return str(uv_path)
    return shutil.which("uv")


# -- Package Checking --

# Load extras from JSON file
_EXTRAS_FILE = Path(__file__).parent.parent / "_extras.json"
EXTRAS: dict[str, tuple[str, list[str]]] = {
    k: (v[0], v[1]) for k, v in json.loads(_EXTRAS_FILE.read_text()).items()
}


# Keep in sync with the published whisper-transformers extra.
_WHISPER_TRANSFORMERS_MIN_VERSIONS = {
    "jinja2": "3.1.6",
    "librosa": "0.10.0",
    "torch": "2.6",
    "transformers": "5.27.0",
}


def _check_whisper_transformers_versions() -> bool:
    """Detect stale backend dependencies without importing the inference stack."""
    try:
        from packaging.version import InvalidVersion, Version  # noqa: PLC0415
    except ImportError:
        return False

    try:
        return all(
            Version(installed_version(package)) >= Version(minimum)
            for package, minimum in _WHISPER_TRANSFORMERS_MIN_VERSIONS.items()
        )
    except (PackageNotFoundError, InvalidVersion):
        return False


def _check_package_installed(pkg: str) -> bool:
    """Check if a single package is installed."""
    top_module = pkg.split(".", maxsplit=1)[0]
    try:
        return find_spec(top_module) is not None
    except (ValueError, ModuleNotFoundError):
        return False


def _check_extra_installed(extra: str) -> bool:
    """Check if an extra is ready to use without importing its modules.

    Supports `|` syntax for alternatives: "piper|kokoro" means ANY of these extras.
    For regular extras, ALL packages must be installed.
    """
    # Handle "extra1|extra2" syntax - any of these extras is sufficient
    if "|" in extra:
        return any(_check_extra_installed(e) for e in extra.split("|"))

    if extra not in EXTRAS:
        return False  # Unknown extra, trigger install attempt to surface error
    _, packages = EXTRAS[extra]

    if not all(_check_package_installed(pkg) for pkg in packages):
        return False
    return extra != "whisper-transformers" or _check_whisper_transformers_versions()


# -- Formatting (for error messages) --


def _format_extra_item(extra: str) -> str:
    """Format a single extra as a list item with description."""
    desc, _ = EXTRAS.get(extra, ("", []))
    if desc:
        return f"  - '{extra}' ({desc})"
    return f"  - '{extra}'"


def _format_install_commands(extras: list[str]) -> list[str]:
    """Format install commands for one or more extras."""
    combined = ",".join(extras)
    extras_args = " ".join(extras)
    if _needs_runtime_install_hint(extras):
        return [
            "Install with:",
            f"  [bold cyan]agent-cli install-extras {extras_args}[/bold cyan]",
            "  # or use Python 3.13 with the published extra",
            f'  [bold cyan]uv tool install --python 3.13 "agent-cli\\[{combined}]"[/bold cyan]',
        ]
    return [
        "Install with:",
        f'  [bold cyan]uv tool install "agent-cli\\[{combined}]"[/bold cyan]',
        "  # or",
        f"  [bold cyan]agent-cli install-extras {extras_args}[/bold cyan]",
    ]


def _get_install_hint(extra: str) -> str:
    """Get install command hint for a single extra.

    Supports `|` syntax for alternatives: "piper|kokoro" shows both options.
    """
    # Handle "extra1|extra2" syntax - show all options
    if "|" in extra:
        alternatives = extra.split("|")
        lines = ["This command requires one of:"]
        lines.extend(_format_extra_item(alt) for alt in alternatives)
        lines.append("")
        lines.append("Install one with:")
        lines.extend(
            f'  [bold cyan]uv tool install "agent-cli\\[{alt}]"[/bold cyan]' for alt in alternatives
        )
        lines.append("  # or")
        lines.extend(
            f"  [bold cyan]agent-cli install-extras {alt}[/bold cyan]" for alt in alternatives
        )
        return "\n".join(lines)

    desc, _ = EXTRAS.get(extra, ("", []))
    header = f"This command requires the '{extra}' extra"
    if desc:
        header += f" ({desc})"
    header += "."

    lines = [header, ""]
    lines.extend(_format_install_commands([extra]))
    return "\n".join(lines)


def get_combined_install_hint(extras: list[str]) -> str:
    """Get a combined install hint for multiple missing extras."""
    if len(extras) == 1:
        return _get_install_hint(extras[0])

    lines = ["This command requires the following extras:"]
    lines.extend(_format_extra_item(extra) for extra in extras)
    lines.append("")
    lines.extend(_format_install_commands(extras))
    return "\n".join(lines)


def _needs_runtime_install_hint(extras: list[str]) -> bool:
    """Return True when the regular published extra cannot express the install."""
    return (
        "nemo-whisper" in extras
        and sys.version_info[:2] >= (3, 14)
        and _supports_uv_runtime_override("nemo-whisper")
    )


# -- Installation --

_REQUIREMENTS_DIR = Path(__file__).parent.parent / "_requirements"


def available_extras() -> list[str]:
    """List available extras based on requirements files."""
    if not _REQUIREMENTS_DIR.exists():
        return []
    return sorted(p.stem for p in _REQUIREMENTS_DIR.glob("*.txt"))


def _requirements_path(extra: str) -> Path:
    """Get the requirements file path for an extra."""
    return _REQUIREMENTS_DIR / f"{extra}.txt"


def _in_virtualenv() -> bool:
    """Check if running inside a virtual environment."""
    return sys.prefix != sys.base_prefix


def is_uv_tool_install() -> bool:
    """Check if running from a uv tool environment."""
    receipt = Path(sys.prefix) / "uv-receipt.toml"
    return receipt.exists()


def _get_current_uv_tool_extras() -> list[str]:
    """Get extras currently configured in uv-receipt.toml."""
    receipt = Path(sys.prefix) / "uv-receipt.toml"
    if not receipt.exists():
        return []
    data = tomllib.loads(receipt.read_text())
    requirements = data.get("tool", {}).get("requirements", [])
    for req in requirements:
        if req.get("name") == "agent-cli":
            return req.get("extras", [])
    return []


def _install_via_uv_tool(extras: list[str], *, quiet: bool = False) -> bool:
    """Reinstall agent-cli via uv tool with the specified extras."""
    extras = sorted(set(extras))
    extras_str = ",".join(extras)
    package_spec = f"agent-cli[{extras_str}]"
    # Cap at Python 3.13 for compatibility - onnxruntime doesn't support 3.14 yet
    major, minor = sys.version_info[:2]
    python_version = f"{major}.{min(minor, 13)}"
    cmd = ["uv", "tool", "install", package_spec, "--force", "--python", python_version]
    cmd.extend(_uv_tool_extra_args(extras))
    if quiet:
        cmd.append("-q")
    # Use stderr for status messages so they don't pollute stdout
    cmd_str = " ".join(cmd).replace("[", r"\[")
    err_console.print(f"Running: [cyan]{cmd_str}[/]")
    result = subprocess.run(cmd, check=False)
    return result.returncode == 0


def _install_cmd() -> list[str]:
    """Build the install command with appropriate flags."""
    in_venv = _in_virtualenv()
    uv_path = _find_runtime_uv()
    if uv_path:
        cmd = [uv_path, "pip", "install", "--python", sys.executable]
        if not in_venv:
            cmd.append("--system")
        return cmd
    cmd = [sys.executable, "-m", "pip", "install"]
    if not in_venv:
        cmd.append("--user")
    return cmd


def _is_uv_cmd(cmd: list[str]) -> bool:
    """Return True if the install command is uv."""
    return bool(cmd) and Path(cmd[0]).name == "uv"


def _uv_override_path(extra: str) -> Path:
    """Return the override file path for an extra."""
    source = _OVERRIDES_DIR / f"{extra}.txt"
    if not _path_contains_whitespace(source):
        return source
    # uv mishandles --overrides paths with spaces (for example, app bundles
    # installed under "Application Support"), so hand it a copied no-space path.
    return _materialize_uv_override(source)


def _path_contains_whitespace(path: Path) -> bool:
    return any(character.isspace() for character in str(path))


def _materialized_uv_overrides_dir() -> Path:
    configured_dir = os.environ.get("AGENTCLI_UV_OVERRIDES_DIR")
    if configured_dir:
        configured_path = Path(configured_dir).expanduser()
        if not _path_contains_whitespace(configured_path):
            return configured_path

    # Keep this outside AGENTCLI_APP_SUPPORT_DIR; that path usually contains a
    # space on macOS and would reintroduce the launchd/uv parse failure.
    return Path.home() / ".cache" / "agent-cli" / "uv-overrides"


def _materialize_uv_override(source: Path) -> Path:
    """Copy a bundled override to a no-space path that uv can parse."""
    target = _materialized_uv_overrides_dir() / source.name
    try:
        source_bytes = source.read_bytes()
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists() or target.read_bytes() != source_bytes:
            target.write_bytes(source_bytes)
    except OSError:
        return source
    return target


def _supports_uv_runtime_override(
    extra: str,
    *,
    uv_available: bool | None = None,
) -> bool:
    """Return True when uv can install an extra with runtime overrides."""
    if extra not in _EXTRA_UV_RUNTIME_REQUIREMENTS:
        return False
    has_uv = _find_runtime_uv() is not None if uv_available is None else uv_available
    return has_uv and _uv_override_path(extra).exists()


def _uv_pip_extra_args(extra: str, cmd: list[str]) -> list[str]:
    """Return uv pip arguments needed for an extra."""
    if not _is_uv_cmd(cmd) or not _supports_uv_runtime_override(extra):
        return []
    return ["--overrides", str(_uv_override_path(extra))]


def _uv_pip_extra_requirements(extra: str, cmd: list[str]) -> list[str]:
    """Return direct uv pip requirements needed for an extra."""
    if not _is_uv_cmd(cmd) or not _supports_uv_runtime_override(extra):
        return []
    return list(_EXTRA_UV_RUNTIME_REQUIREMENTS[extra])


def _uv_tool_extra_args(
    extras: list[str],
    *,
    uv_available: bool | None = None,
) -> list[str]:
    """Return uv tool arguments needed for extras with runtime overrides."""
    args: list[str] = []
    for extra in extras:
        if not _supports_uv_runtime_override(extra, uv_available=uv_available):
            continue
        args.extend(["--overrides", str(_uv_override_path(extra))])
        for requirement in _EXTRA_UV_RUNTIME_REQUIREMENTS[extra]:
            args.extend(["--with", requirement])
    return args


def _extra_install_args(extra: str) -> list[str]:
    """Install against minimums when the user already has a PyTorch build."""
    if extra == "whisper-transformers" and _check_package_installed("torch"):
        # A pinned export would replace compatible CUDA or CPU-specific wheels.
        return [
            "fastapi[standard]",
            "packaging",
            *(
                f"{package}>={minimum}"
                for package, minimum in _WHISPER_TRANSFORMERS_MIN_VERSIONS.items()
            ),
        ]
    return ["-r", str(_requirements_path(extra))]


def install_extras_impl(extras: list[str], *, quiet: bool = False) -> bool:
    """Install extras. Returns True on success, False on failure."""
    if is_uv_tool_install():
        current_extras = _get_current_uv_tool_extras()
        new_extras = sorted(set(current_extras) | set(extras))
        return _install_via_uv_tool(new_extras, quiet=quiet)

    cmd = _install_cmd()
    for extra in extras:
        if not quiet:
            console.print(f"Installing [cyan]{extra}[/]...")
        result = subprocess.run(
            [
                *cmd,
                *_uv_pip_extra_args(extra, cmd),
                *_extra_install_args(extra),
                *_uv_pip_extra_requirements(extra, cmd),
            ],
            check=False,
            capture_output=quiet,
        )
        if result.returncode != 0:
            return False
    return True


def _install_extras_programmatic(extras: list[str], *, quiet: bool = False) -> bool:
    """Install extras programmatically (for auto-install feature)."""
    available = available_extras()
    valid = [e for e in extras if e in available]
    invalid = [e for e in extras if e not in available]
    if invalid:
        err_console.print(f"[yellow]Unknown extras (skipped): {', '.join(invalid)}[/]")
    return bool(valid) and install_extras_impl(valid, quiet=quiet)


def _resolve_extras_for_install(extras: tuple[str, ...]) -> list[str]:
    """Normalize extras: resolve 'a|b' alternatives to concrete extras.

    For alternatives, uses the installed one if present, otherwise first option.
    """
    result = []
    for extra in extras:
        if "|" in extra:
            alternatives = extra.split("|")
            installed = next((a for a in alternatives if _check_extra_installed(a)), None)
            result.append(installed or alternatives[0])
        else:
            result.append(extra)
    return result


def _find_python_incompatible_extras(
    extras: list[str],
    *,
    python_version: tuple[int, int] | None = None,
    uv_available: bool | None = None,
) -> list[str]:
    """Return extras that are not compatible with the current Python version."""
    version = python_version or sys.version_info[:2]
    return [
        extra
        for extra in extras
        if extra in _EXTRA_PYTHON_MAX_EXCLUSIVE
        and version >= _EXTRA_PYTHON_MAX_EXCLUSIVE[extra]
        and not _supports_uv_runtime_override(extra, uv_available=uv_available)
    ]


def _python_incompatibility_message(extras: list[str]) -> str:
    """Build a helpful error for extras unavailable on this Python version."""
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    extras_list = ", ".join(extras)
    return (
        f"{extras_list} is not supported on Python {version}.\n"
        "NeMo's released package metadata still caps dependencies below "
        "Python 3.14-compatible wheels. agent-cli can work around this only "
        "when uv is available.\n\n"
        "Install uv, or use Python 3.13 for this backend, for example:\n"
        "  CMAKE_POLICY_VERSION_MINIMUM=3.5 \\\n"
        "  uv run --python 3.13 --extra server --extra nemo-whisper \\\n"
        "    agent-cli server asr --backend nemo --model parakeet-tdt-0.6b-v3"
    )


def _maybe_exec_with_marker(cmd: list[str], message: str) -> None:
    """Re-execute with a new command, preventing infinite loops."""
    if os.environ.get(_REEXEC_MARKER):
        return
    err_console.print(f"[yellow]{message}[/]")
    new_env = os.environ.copy()
    new_env[_REEXEC_MARKER] = "1"
    os.execvpe(cmd[0], cmd, new_env)  # noqa: S606


def _maybe_reexec_with_uvx(extras: list[str]) -> None:
    """Try to re-execute with uv running agent-cli[extras] directly.

    If successful, replaces the current process (never returns).
    If not in uvx cache or uv unavailable, returns normally.
    """
    if os.environ.get(_REEXEC_MARKER) or not _is_uvx_cache():
        return

    uv_path = _find_runtime_uv()
    if not uv_path:
        return

    extras_str = ",".join(extras)
    package_source = os.environ.get("AGENTCLI_PACKAGE_SOURCE", "agent-cli")
    package_spec = f"{package_source}[{extras_str}]"
    cmd = [
        uv_path,
        "tool",
        "run",
        "--python",
        "3.13",
        *_uv_tool_extra_args(extras, uv_available=True),
        "--from",
        package_spec,
        "agent-cli",
        *sys.argv[1:],
    ]
    _maybe_exec_with_marker(cmd, f"Re-running with extras: {extras_str}")


def _try_auto_install(missing_display: list[str], extras_to_install: list[str]) -> bool:
    """Attempt to auto-install extras. Returns True if successful."""
    err_console.print(
        f"[yellow]Auto-installing missing extras: {', '.join(missing_display)}[/]",
    )
    return _install_extras_programmatic(extras_to_install, quiet=True)


def _maybe_reexec_after_install() -> None:
    """Re-execute after auto-install so new packages are visible."""
    argv0 = sys.argv[0] if sys.argv else ""
    if argv0:
        cmd = [argv0, *sys.argv[1:]]
    else:
        cmd = [sys.executable, "-m", "agent_cli.cli", *sys.argv[1:]]
    _maybe_exec_with_marker(cmd, "Re-running with installed extras...")


# -- Main Orchestration --


def _check_and_install_extras(extras: tuple[str, ...]) -> list[str]:
    """Check for missing extras and attempt auto-install. Returns list of still-missing."""
    # 1. Check what's missing
    missing = [e for e in extras if not _check_extra_installed(e)]
    if not missing:
        return []

    incompatible = _find_python_incompatible_extras(_resolve_extras_for_install(tuple(missing)))
    if incompatible:
        print_error_message(_python_incompatibility_message(incompatible))
        return missing

    # 2. Auto-install disabled? Show error and return missing
    if not _get_auto_install_setting():
        print_error_message(get_combined_install_hint(missing))
        return missing

    # 3. Resolve alternatives for installation (normalize once)
    extras_to_install = _resolve_extras_for_install(extras)
    missing_display = _resolve_extras_for_install(tuple(missing))

    # 4. Try uvx re-exec (replaces process if successful)
    if _is_uvx_cache():
        _maybe_reexec_with_uvx(extras_to_install)  # may not return

    # 5. Try normal auto-install
    if not _try_auto_install(missing_display, extras_to_install):
        print_error_message("Auto-install failed.\n" + get_combined_install_hint(missing))
        return missing

    err_console.print("[green]Installation complete![/]")

    # 6. Re-exec to pick up new packages (may not return)
    _maybe_reexec_after_install()

    # 7. If we're here, re-exec was skipped - check if packages are now visible
    importlib.invalidate_caches()
    still_missing = [e for e in extras if not _check_extra_installed(e)]
    if still_missing:
        print_error_message(
            "Extras installed but not visible (restart may be needed).\n"
            + get_combined_install_hint(still_missing),
        )
    return still_missing


# -- Decorator --


def _should_skip_extra_check_for_process_control(
    kwargs: dict[str, object],
    process_name: str | None,
) -> bool:
    """Skip dependency checks when the command only needs process control."""
    if not process_name:
        return False

    if bool(kwargs.get("stop")) or bool(kwargs.get("status")):
        return True

    if not bool(kwargs.get("toggle")):
        return False

    from agent_cli.core import process  # noqa: PLC0415

    return process.get_process_status(process_name).running


def requires_extras(
    *extras: str,
    process_name: str | None = None,
    resolve_extras: Callable[[dict[str, object]], tuple[str, ...]] | None = None,
) -> Callable[[F], F]:
    """Decorator to declare required extras for a command.

    Auto-installs missing extras by default. Disable via AGENT_CLI_NO_AUTO_INSTALL=1
    or config [settings] auto_install_extras = false.
    """

    def decorator(func: F) -> F:
        func._required_extras = extras  # type: ignore[attr-defined]

        @functools.wraps(func)
        def wrapper(*args: object, **kwargs: object) -> object:
            if _should_skip_extra_check_for_process_control(kwargs, process_name):
                return func(*args, **kwargs)
            required_extras = resolve_extras(kwargs) if resolve_extras is not None else extras
            if _check_and_install_extras(required_extras):
                raise typer.Exit(1)
            return func(*args, **kwargs)

        wrapper._required_extras = extras  # type: ignore[attr-defined]
        wrapper._required_process_name = process_name  # type: ignore[attr-defined]
        return wrapper  # type: ignore[return-value]

    return decorator
