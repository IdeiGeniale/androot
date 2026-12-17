"""Exception hierarchy. The CLI maps every AndrootError to a clean message + exit code."""

from __future__ import annotations


class AndrootError(Exception):
    exit_code = 1


class ToolMissingError(AndrootError):
    exit_code = 2


class CommandTimeoutError(AndrootError):
    exit_code = 3


class DeviceError(AndrootError):
    exit_code = 4


class DeviceUnauthorizedError(DeviceError):
    pass


class DevicePermissionError(DeviceError):
    """Linux udev / USB permission problem."""


class SafetyError(AndrootError):
    exit_code = 5


class FlashError(AndrootError):
    exit_code = 6


class UserAbortError(AndrootError):
    exit_code = 130
