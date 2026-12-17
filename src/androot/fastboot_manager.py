"""Fastboot side: device discovery, `getvar all` parsing, guarded flashing."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from .errors import DeviceError, DevicePermissionError, FlashError
from .runner import CommandResult, require_tool, run

# Keys whose *name* contains a colon, e.g. `partition-size:boot_a: 0x4000000`.
_COMPOSITE_PREFIXES = frozenset({
    "partition-size", "partition-type", "has-slot", "is-logical",
    "slot-successful", "slot-unbootable", "slot-retry-count",
})
_CORE_VARS = ("product", "unlocked", "securestate", "current-slot", "slot-count",
              "is-userspace", "serialno", "has-slot:boot")


@dataclass(frozen=True, slots=True)
class FastbootDevice:
    serial: str
    mode: str


def parse_fastboot_devices(output: str) -> list[FastbootDevice]:
    devices: list[FastbootDevice] = []
    for raw in output.splitlines():
        parts = raw.split()
        if len(parts) >= 2 and not raw.startswith(("<", "*")):
            devices.append(FastbootDevice(parts[0], parts[1]))
    return devices


def _split_var(line: str) -> tuple[str, str] | None:
    line = line.strip()
    if line.startswith("(bootloader)"):
        line = line[len("(bootloader)"):].strip()
    if not line or line.lower().startswith(("finished", "<", "getvar", "all:")):
        return None
    if ": " in line:
        key, _, val = line.partition(": ")
        return key.strip().lower(), val.strip()
    key, sep, val = line.partition(":")  # older bootloaders omit the space
    if not sep:
        return None
    key = key.strip().lower()
    if key in _COMPOSITE_PREFIXES and ":" in val:
        sub, _, val = val.partition(":")
        key = f"{key}:{sub.strip().lower()}"
    return key, val.strip()


def parse_getvar(output: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in output.splitlines():
        kv = _split_var(line)
        if kv:
            out[kv[0]] = kv[1]
    return out


@dataclass(frozen=True, slots=True)
class FastbootVars:
    raw: Mapping[str, str] = field(default_factory=dict)

    def get(self, key: str) -> str | None:
        return self.raw.get(key.lower())

    @property
    def product(self) -> str | None:
        v = self.get("product")
        return v.lower() if v else None

    @property
    def unlocked(self) -> bool | None:
        """True/False if known, None if the bootloader doesn't say (never assume)."""
        v = (self.get("unlocked") or "").lower()
        if v in {"yes", "true", "1"}:
            return True
        if v in {"no", "false", "0"}:
            return False
        state = (self.get("securestate") or "").lower()  # e.g. Motorola: flashing_unlocked
        if state.endswith("unlocked"):
            return True
        if state.endswith("locked"):
            return False
        return None

    @property
    def current_slot(self) -> str | None:
        v = (self.get("current-slot") or "").strip().lstrip("_").lower()
        return v or None

    @property
    def is_ab(self) -> bool:
        try:
            if int(self.get("slot-count") or 0) > 1:
                return True
        except ValueError:
            pass
        return self.current_slot is not None or (self.get("has-slot:boot") or "").lower() == "yes"

    @property
    def is_userspace(self) -> bool:
        return (self.get("is-userspace") or "").lower() == "yes"

    def partition_size(self, name: str) -> int | None:
        v = self.get(f"partition-size:{name}")
        try:
            return int(v, 0) if v else None
        except ValueError:
            return None


class FastbootManager:
    def __init__(self, serial: str, *, fastboot: str | None = None) -> None:
        self.serial = serial
        self._fb = fastboot or require_tool("fastboot")

    @staticmethod
    def list_devices(fastboot: str | None = None) -> list[FastbootDevice]:
        exe = fastboot or require_tool("fastboot")
        res = run([exe, "devices"], timeout=20)
        if "no permissions" in res.output.lower():
            raise DevicePermissionError("fastboot reports 'no permissions' (udev). Run `androot doctor`.")
        return parse_fastboot_devices(res.stdout)

    def _run(self, *args: str, timeout: float = 30.0) -> CommandResult:
        return run([self._fb, "-s", self.serial, *args], timeout=timeout)

    def getvar(self, name: str) -> str | None:
        return parse_getvar(self._run("getvar", name, timeout=20).output).get(name.lower())

    def load_vars(self) -> FastbootVars:
        raw = parse_getvar(self._run("getvar", "all", timeout=60).output)
        if "product" not in raw:  # some bootloaders refuse `all`; ask for the essentials
            for name in _CORE_VARS:
                if (val := self.getvar(name)) is not None:
                    raw[name.lower()] = val
        if not raw:
            raise DeviceError("Device answered no fastboot variables. Is it in bootloader (not Download) mode?")
        return FastbootVars(raw)

    def partition_size(self, name: str) -> int | None:
        v = self.getvar(f"partition-size:{name}")
        try:
            return int(v, 0) if v else None
        except ValueError:
            return None

    def flash_command(self, partition: str, image: Path) -> list[str]:
        return [self._fb, "-s", self.serial, "flash", partition, str(image)]

    def flash(self, partition: str, image: Path) -> CommandResult:
        res = run(self.flash_command(partition, image), timeout=600)
        if not res.ok or "FAILED" in res.output:
            raise FlashError(f"fastboot flash failed:\n{res.output}")
        return res

    def reboot(self) -> None:
        self._run("reboot", timeout=30)
