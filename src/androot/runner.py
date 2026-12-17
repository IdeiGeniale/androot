"""Thin wrapper around subprocess so every external call has a timeout and typed result."""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass

from .errors import CommandTimeoutError, ToolMissingError

INSTALL_HINT = (
    "Install Android platform-tools: `sudo apt install adb fastboot` (Debian/Ubuntu), "
    "`sudo dnf install android-tools` (Fedora), `sudo pacman -S android-tools` (Arch), "
    "or download https://developer.android.com/tools/releases/platform-tools"
)


@dataclass(frozen=True, slots=True)
class CommandResult:
    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    @property
    def output(self) -> str:
        """stdout + stderr. fastboot writes most of its output to stderr."""
        return f"{self.stdout}\n{self.stderr}".strip()


def require_tool(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise ToolMissingError(f"'{name}' was not found in PATH. {INSTALL_HINT}")
    return path


def run(args: Sequence[str], *, timeout: float = 30.0) -> CommandResult:
    """Run a command without a shell. Never hangs: fastboot blocks forever without a device."""
    cmd = tuple(args)
    try:
        cp = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as exc:
        raise CommandTimeoutError(
            f"Timed out after {timeout:.0f}s: {' '.join(cmd)} "
            "(is the device connected, awake and in the expected mode?)"
        ) from exc
    except FileNotFoundError as exc:
        raise ToolMissingError(f"Cannot execute {cmd[0]!r}. {INSTALL_HINT}") from exc
    return CommandResult(cmd, cp.returncode, cp.stdout, cp.stderr)
