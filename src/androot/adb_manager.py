"""ADB side of the workflow: device discovery, property snapshot, push/pull, reboot."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .errors import (
    DeviceError,
    DevicePermissionError,
    DeviceUnauthorizedError,
)
from .runner import CommandResult, require_tool, run

DOWNLOAD_DIR = "/sdcard/Download"
_PROP_RE = re.compile(r"^\[(?P<k>[^\]]+)\]: \[(?P<v>.*)\]$")
_SAFE_GLOB_RE = re.compile(r"^[A-Za-z0-9_.*\-]+$")


@dataclass(frozen=True, slots=True)
class AdbDevice:
    serial: str
    state: str
    detail: str = ""


def parse_adb_devices(output: str) -> list[AdbDevice]:
    """Parse `adb devices -l`, including `unauthorized` and `no permissions` rows."""
    devices: list[AdbDevice] = []
    for raw in output.splitlines():
        line = raw.strip()
        if not line or line.startswith(("List of devices", "* daemon", "adb server")):
            continue
        if "no permissions" in line:
            devices.append(AdbDevice(line.split()[0], "no permissions", line))
            continue
        parts = line.split(None, 2)
        if len(parts) >= 2:
            devices.append(AdbDevice(parts[0], parts[1], parts[2] if len(parts) > 2 else ""))
    return devices


@dataclass(frozen=True, slots=True)
class DeviceInfo:
    serial: str
    manufacturer: str
    model: str
    codename: str
    product_aliases: tuple[str, ...]  # lowercase names fastboot's `product` may match
    sdk: int | None
    first_api_level: int | None
    slot_suffix: str  # "_a", "_b" or ""
    is_ab: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DeviceInfo:
        data = dict(data)
        data["product_aliases"] = tuple(data.get("product_aliases", ()))
        return cls(**data)

    @property
    def active_slot(self) -> str | None:
        return self.slot_suffix.lstrip("_") or None


@dataclass(frozen=True, slots=True)
class PartitionAdvice:
    partition: str  # "boot" | "init_boot"
    confidence: str  # "high" | "low"
    reason: str


def _to_int(value: str | None) -> int | None:
    try:
        return int(value) if value else None
    except ValueError:
        return None


def recommend_partition(info: DeviceInfo) -> PartitionAdvice:
    """init_boot exists only on devices that *launched* with Android 13+ (API 33).

    A device upgraded from Android 12 to 13 still patches `boot`, so the running SDK
    level alone is not reliable. We prefer first_api_level and fall back to SDK with
    low confidence; fastboot later verifies the partition really exists.
    """
    if info.first_api_level is not None:
        if info.first_api_level >= 33:
            return PartitionAdvice("init_boot", "high", f"launched with API {info.first_api_level} (>= 33)")
        return PartitionAdvice("boot", "high", f"launched with API {info.first_api_level} (< 33)")
    if info.sdk is not None and info.sdk >= 33:
        return PartitionAdvice("init_boot", "low", f"SDK {info.sdk} >= 33, launch API unknown; verify in fastboot")
    return PartitionAdvice("boot", "low", f"SDK {info.sdk}; launch API unknown")


class AdbManager:
    def __init__(self, serial: str, *, adb: str | None = None) -> None:
        self.serial = serial
        self._adb = adb or require_tool("adb")

    # -- discovery ---------------------------------------------------------
    @staticmethod
    def list_devices(adb: str | None = None) -> list[AdbDevice]:
        exe = adb or require_tool("adb")
        return parse_adb_devices(run([exe, "devices", "-l"], timeout=25).output)

    @classmethod
    def connect(cls, serial: str | None = None) -> AdbManager:
        devices = cls.list_devices()
        if not devices:
            raise DeviceError(
                "No ADB devices found. Enable USB debugging, use a data cable, "
                "and run `androot doctor` to check udev permissions."
            )
        if serial:
            matches = [d for d in devices if d.serial == serial]
            if not matches:
                seen = ", ".join(d.serial for d in devices)
                raise DeviceError(f"Serial {serial!r} not found. Connected: {seen}")
            chosen = matches[0]
        elif len(devices) == 1:
            chosen = devices[0]
        else:
            listing = "\n".join(f"  {d.serial}\t{d.state}" for d in devices)
            raise DeviceError(f"Multiple devices attached; pin one with -s SERIAL:\n{listing}")
        _ensure_usable(chosen)
        return cls(chosen.serial)

    # -- plumbing ----------------------------------------------------------
    def _run(self, *args: str, timeout: float = 30.0) -> CommandResult:
        return run([self._adb, "-s", self.serial, *args], timeout=timeout)

    # -- device info -------------------------------------------------------
    def read_props(self) -> dict[str, str]:
        res = self._run("shell", "getprop")
        if not res.ok:
            raise DeviceError(f"`getprop` failed: {res.output}")
        props: dict[str, str] = {}
        for line in res.stdout.splitlines():
            m = _PROP_RE.match(line.strip())
            if m:
                props[m["k"]] = m["v"]
        return props

    def device_info(self) -> DeviceInfo:
        p = self.read_props()
        codename = p.get("ro.product.device") or p.get("ro.build.product", "")
        aliases: list[str] = []
        for key in ("ro.product.device", "ro.product.name", "ro.build.product", "ro.product.board"):
            val = p.get(key, "").strip().lower()
            if val and val not in aliases:
                aliases.append(val)
        suffix = p.get("ro.boot.slot_suffix", "")
        return DeviceInfo(
            serial=self.serial,
            manufacturer=p.get("ro.product.manufacturer", "").strip(),
            model=p.get("ro.product.model", "").strip(),
            codename=codename.strip(),
            product_aliases=tuple(aliases),
            sdk=_to_int(p.get("ro.build.version.sdk")),
            first_api_level=_to_int(p.get("ro.product.first_api_level") or p.get("ro.board.first_api_level")),
            slot_suffix=suffix,
            is_ab=bool(suffix) or p.get("ro.build.ab_update") == "true",
        )

    # -- file transfer -----------------------------------------------------
    def push(self, local: Path, remote_dir: str = DOWNLOAD_DIR) -> str:
        remote = f"{remote_dir}/{local.name}"
        res = self._run("push", str(local), remote, timeout=900)
        if not res.ok:
            raise DeviceError(f"adb push failed: {res.output}")
        return remote

    def pull_latest_patched(self, dest_dir: Path, pattern: str = "magisk_patched*.img") -> Path:
        if not _SAFE_GLOB_RE.match(pattern):
            raise ValueError(f"Unsafe filename pattern: {pattern!r}")
        res = self._run("shell", f"ls -t {DOWNLOAD_DIR}/{pattern} 2>/dev/null")
        files = [ln.strip() for ln in res.stdout.splitlines() if ln.strip().startswith("/")]
        if not files:
            raise DeviceError(f"No {pattern} found in {DOWNLOAD_DIR}. Patch the image in the Magisk app first.")
        dest_dir.mkdir(parents=True, exist_ok=True)
        res = self._run("pull", files[0], str(dest_dir), timeout=600)
        out = dest_dir / Path(files[0]).name
        if not res.ok or not out.is_file() or out.stat().st_size == 0:
            raise DeviceError(f"adb pull failed or produced an empty file: {res.output}")
        return out

    def reboot_bootloader(self) -> None:
        res = self._run("reboot", "bootloader", timeout=30)
        if not res.ok:
            raise DeviceError(f"`adb reboot bootloader` failed: {res.output}")


def _ensure_usable(dev: AdbDevice) -> None:
    match dev.state:
        case "device":
            return
        case "unauthorized":
            raise DeviceUnauthorizedError(
                f"{dev.serial} is unauthorized. Unlock the phone and accept the 'Allow USB debugging?' "
                "prompt. If none appears: Developer options > 'Revoke USB debugging authorizations', "
                "then `adb kill-server && adb start-server` and replug."
            )
        case "no permissions":
            raise DevicePermissionError(
                f"{dev.serial}: no USB permissions (udev rules missing). Run `androot doctor` for the fix."
            )
        case "offline":
            raise DeviceError(f"{dev.serial} is offline. Replug the cable, toggle USB debugging, `adb kill-server`.")
        case "recovery" | "sideload" | "rescue":
            raise DeviceError(f"{dev.serial} is in {dev.state} mode. Boot into Android first.")
        case _:
            raise DeviceError(f"{dev.serial} is in unsupported ADB state {dev.state!r}.")
