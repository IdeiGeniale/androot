"""Anti-brick pre-flight checks. Pure logic: no subprocess calls, easy to unit-test."""

from __future__ import annotations

import hashlib
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from .adb_manager import DeviceInfo
from .errors import UserAbortError
from .fastboot_manager import FastbootVars

BOOT_MAGIC = b"ANDROID!"
ALLOWED_PARTITIONS = ("boot", "init_boot")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class Level(StrEnum):
    PASS = "pass"
    WARN = "warn"
    FAIL = "fail"


_TAGS = {Level.PASS: "[ OK ]", Level.WARN: "[WARN]", Level.FAIL: "[FAIL]"}


@dataclass(frozen=True, slots=True)
class Check:
    level: Level
    name: str
    message: str

    @property
    def line(self) -> str:
        return f"{_TAGS[self.level]} {self.name}: {self.message}"


@dataclass(slots=True)
class SafetyReport:
    checks: list[Check] = field(default_factory=list)

    def add(self, level: Level, name: str, message: str) -> None:
        self.checks.append(Check(level, name, message))

    @property
    def ok(self) -> bool:
        return all(c.level is not Level.FAIL for c in self.checks)

    def render(self, summary: bool = True) -> str:
        lines = [c.line for c in self.checks]
        if summary:
            lines.append("Pre-flight: " + ("PASSED" if self.ok else "FAILED - nothing will be flashed"))
        return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class ImageInfo:
    path: Path
    size: int
    sha256: str


@dataclass(frozen=True, slots=True)
class PreflightResult:
    report: SafetyReport
    target_partition: str | None


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while block := fh.read(chunk):
            h.update(block)
    return h.hexdigest()


def verify_image_file(path: Path, expected_sha256: str | None, report: SafetyReport) -> ImageInfo | None:
    """Existence, non-zero size, Android boot magic and (optionally) a reference SHA-256."""
    if not path.is_file():
        report.add(Level.FAIL, "image", f"{path} is not a regular file")
        return None
    try:
        size = path.stat().st_size
        if size == 0:
            report.add(Level.FAIL, "image size", "file is empty (0 bytes)")
            return None
        with path.open("rb") as fh:
            magic = fh.read(len(BOOT_MAGIC))
        digest = sha256_file(path)
    except OSError as exc:
        report.add(Level.FAIL, "image", f"cannot read {path}: {exc}")
        return None

    level = Level.WARN if size < (1 << 20) else Level.PASS
    report.add(level, "image size", f"{size:,} bytes" + (" (suspiciously small for a boot image)" if level is Level.WARN else ""))
    if magic == BOOT_MAGIC:
        report.add(Level.PASS, "image header", "valid Android boot image magic (ANDROID!)")
    else:
        report.add(Level.FAIL, "image header", f"missing ANDROID! magic (got {magic!r}); not a boot/init_boot image")

    if expected_sha256 is None:
        report.add(Level.WARN, "sha256", f"{digest} (no reference supplied; compare with your source via --sha256)")
    else:
        want = expected_sha256.strip().lower()
        if not _SHA256_RE.match(want):
            report.add(Level.FAIL, "sha256", "reference checksum is not 64 hex characters")
        elif want == digest:
            report.add(Level.PASS, "sha256", f"{digest} matches reference")
        else:
            report.add(Level.FAIL, "sha256", f"MISMATCH: file {digest} != reference {want}")
    return ImageInfo(path, size, digest)


def check_bootloader_unlocked(report: SafetyReport, fb: FastbootVars, allow_unknown: bool = False) -> None:
    state = fb.unlocked
    if state is True:
        report.add(Level.PASS, "bootloader", "unlocked")
    elif state is False:
        report.add(Level.FAIL, "bootloader", "LOCKED. This tool never unlocks (it wipes data); do it deliberately per your vendor's procedure")
    elif allow_unknown:
        report.add(Level.WARN, "bootloader", "lock state not reported; continuing because --allow-unknown-lock-state was given")
    else:
        report.add(Level.FAIL, "bootloader", "lock state not reported by device; refusing (use --allow-unknown-lock-state to override)")


def check_serial(report: SafetyReport, adb_serial: str, fb_serial: str) -> None:
    if adb_serial == fb_serial:
        report.add(Level.PASS, "serial", f"{fb_serial} matches the ADB session")
    else:
        report.add(Level.WARN, "serial", f"fastboot serial {fb_serial} differs from ADB serial {adb_serial} (explicitly pinned)")


def check_product_match(report: SafetyReport, info: DeviceInfo, fb: FastbootVars, accept_product: str | None) -> None:
    product = fb.product
    if product is None:
        report.add(Level.FAIL, "codename", "fastboot did not report `product`; cannot verify the device model")
    elif product in info.product_aliases:
        report.add(Level.PASS, "codename", f"fastboot product '{product}' matches ADB ({info.codename})")
    elif accept_product and accept_product.strip().lower() == product:
        report.add(Level.WARN, "codename", f"fastboot '{product}' not in ADB names {list(info.product_aliases)}; accepted via --accept-product")
    else:
        report.add(Level.FAIL, "codename",
                   f"fastboot product '{product}' does NOT match ADB names {list(info.product_aliases)}. "
                   f"Wrong device or unusual naming; if you verified it, pass --accept-product {product}")


def check_manufacturer_quirks(report: SafetyReport, info: DeviceInfo, fb: FastbootVars) -> None:
    if info.manufacturer.lower() == "samsung":
        report.add(Level.WARN, "samsung", "Samsung normally flashes via Download mode (Odin/Heimdall), not fastboot; double-check the data above")
    if fb.is_userspace:
        report.add(Level.WARN, "fastbootd", "device is in userspace fastbootd; boot partitions are normally flashed from the bootloader (`adb reboot bootloader`)")


def run_preflight(
    *,
    info: DeviceInfo,
    partition: str,
    image: ImageInfo,
    fb_serial: str,
    fb: FastbootVars,
    size_lookup: Callable[[str], int | None] = lambda _name: None,
    accept_product: str | None = None,
    allow_unknown_lock_state: bool = False,
    report: SafetyReport | None = None,
) -> PreflightResult:
    """Device-side checks. `size_lookup` is a fallback for bootloaders whose `getvar all` omits partitions."""
    report = report or SafetyReport()
    if partition not in ALLOWED_PARTITIONS:
        report.add(Level.FAIL, "partition", f"{partition!r} not allowed; choose from {ALLOWED_PARTITIONS}")
        return PreflightResult(report, None)

    check_bootloader_unlocked(report, fb, allow_unknown_lock_state)
    check_serial(report, info.serial, fb_serial)
    check_product_match(report, info, fb, accept_product)
    check_manufacturer_quirks(report, info, fb)

    # A-only vs A/B: both sides must agree, then flash the *explicit* active slot.
    if info.is_ab != fb.is_ab:
        report.add(Level.FAIL, "slots", f"ADB says {'A/B' if info.is_ab else 'A-only'} but fastboot says {'A/B' if fb.is_ab else 'A-only'}")
        return PreflightResult(report, None)
    if fb.is_ab:
        slot = fb.current_slot
        if slot is None:
            report.add(Level.FAIL, "slots", "A/B device but fastboot did not report current-slot")
            return PreflightResult(report, None)
        if info.active_slot and info.active_slot != slot:
            report.add(Level.WARN, "slots", f"active slot changed {info.active_slot} -> {slot} since snapshot (OTA/slot switch?). "
                                           "Make sure the image was built from the build on the slot you flash")
        else:
            report.add(Level.PASS, "slots", f"A/B, active slot '{slot}'")
        target = f"{partition}_{slot}"
    else:
        report.add(Level.PASS, "slots", "A-only device")
        target = partition

    part_size = fb.partition_size(target) or size_lookup(target)
    if part_size is None:
        report.add(Level.FAIL, "partition", f"'{target}' does not exist on this device"
                   + (" (it likely predates init_boot; use --partition boot)" if partition == "init_boot" else ""))
    elif image.size > part_size:
        report.add(Level.FAIL, "partition", f"image ({image.size:,} B) is larger than '{target}' ({part_size:,} B)")
    else:
        report.add(Level.PASS, "partition", f"'{target}' exists, {part_size:,} B >= image {image.size:,} B")

    if partition == "boot":
        other = f"init_boot_{fb.current_slot}" if fb.is_ab else "init_boot"
        if fb.partition_size(other) or size_lookup(other):
            report.add(Level.WARN, "init_boot", "device has an init_boot partition: Magisk must be patched/flashed there. "
                                               "Flashing `boot` is only right for e.g. KernelSU GKI kernels")
    return PreflightResult(report, target if report.ok else None)


def explain_no_fastboot_device(manufacturer: str | None, samsung_download_seen: bool) -> str:
    if samsung_download_seen or (manufacturer or "").lower() == "samsung":
        return ("No fastboot device, but a Samsung device is present or expected. Samsung 'Download mode' is NOT fastboot: "
                "`adb reboot bootloader` lands there and `fastboot` cannot see it. Flash an AP tar with Odin/Heimdall instead; "
                "this tool deliberately refuses to guess.")
    return ("No fastboot device found. Run `androot reboot-bootloader`, wait for the bootloader screen, check the cable, "
            "and run `androot doctor` for udev problems.")


def confirmation_phrase(target: str, serial: str) -> str:
    return f"FLASH {target}@{serial}"


def confirm_flash(target: str, serial: str, product: str | None, *, input_fn: Callable[[str], str] = input) -> None:
    """Require the exact phrase to be typed. No `--yes` bypass by design."""
    if input_fn is input and not sys.stdin.isatty():
        raise UserAbortError("Refusing to flash without an interactive terminal for confirmation.")
    phrase = confirmation_phrase(target, serial)
    print(f"\nAbout to overwrite '{target}' on {product or '?'} ({serial}).\nType exactly:  {phrase}")
    try:
        typed = input_fn("> ").strip()
    except (EOFError, KeyboardInterrupt):
        raise UserAbortError("Aborted; nothing was flashed.") from None
    if typed != phrase:
        raise UserAbortError("Confirmation did not match; nothing was flashed.")
