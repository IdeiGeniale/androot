"""Orchestration shared by the CLI and the GUI. No printing, no input(): front ends own the I/O."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from . import session, udev
from .adb_manager import AdbManager, DeviceInfo, PartitionAdvice, recommend_partition
from .errors import AndrootError, DeviceError, SafetyError
from .fastboot_manager import FastbootDevice, FastbootManager
from .runner import require_tool, run
from .safety_checks import (
    ImageInfo,
    Level,
    SafetyReport,
    explain_no_fastboot_device,
    run_preflight,
    sha256_file,
    verify_image_file,
)


def tool_version(name: str) -> str:
    exe = require_tool(name)
    out = run([exe, "version" if name == "adb" else "--version"], timeout=15).output
    return f"{exe} ({out.splitlines()[0] if out else 'unknown version'})"


def doctor() -> tuple[SafetyReport, list[str]]:
    """Environment check. Returns (pass/fail checks, free-form notes such as udev guidance)."""
    report, notes = SafetyReport(), []
    tools_ok = True
    for tool in ("adb", "fastboot"):
        try:
            report.add(Level.PASS, tool, tool_version(tool))
        except AndrootError as exc:
            tools_ok = False
            report.add(Level.FAIL, tool, str(exc))
    status = udev.check_udev()
    report.add(Level.PASS if status.ok else Level.FAIL, "udev",
               "rules OK" if status.ok else "rules missing for a connected device")
    notes.append(udev.guidance(status))
    if tools_ok:
        for label, lister in (("adb", AdbManager.list_devices), ("fastboot", FastbootManager.list_devices)):
            try:
                devs = lister()
                desc = ", ".join(f"{d.serial} ({getattr(d, 'state', None) or d.mode})" for d in devs)
                notes.append(f"{label} devices: {desc or 'none'}")
            except AndrootError as exc:
                notes.append(f"{label}: {exc}")
    return report, notes


def read_device_info(serial: str | None) -> tuple[DeviceInfo, PartitionAdvice, Path]:
    info = AdbManager.connect(serial).device_info()
    advice = recommend_partition(info)
    return info, advice, session.save(info, advice)


def select_fastboot_device(devices: list[FastbootDevice], requested: str | None, snapshot_serial: str) -> FastbootDevice:
    by_serial = {d.serial: d for d in devices}
    if requested:
        if requested not in by_serial:
            raise DeviceError(f"Fastboot serial {requested!r} not found. Seen: {', '.join(by_serial)}")
        return by_serial[requested]
    if snapshot_serial in by_serial:
        return by_serial[snapshot_serial]
    raise SafetyError(f"No fastboot device has the ADB serial {snapshot_serial}. Seen: {', '.join(by_serial)}. "
                      "If one of these is your phone, pin it explicitly with a serial.")


@dataclass(slots=True)
class FlashPlan:
    report: SafetyReport
    image: ImageInfo | None
    target: str | None
    command: list[str] | None
    serial: str | None
    product: str | None
    manager: FastbootManager | None

    @property
    def ready(self) -> bool:
        return bool(self.report.ok and self.image and self.target and self.command and self.manager and self.serial)


def prepare_flash(
    *,
    image_path: Path,
    partition: str | None,
    sha256: str | None,
    serial: str | None,
    accept_product: str | None,
    allow_unknown_lock_state: bool,
    report: SafetyReport | None = None,
) -> FlashPlan:
    """Read-only: runs every pre-flight check and builds the command. Flashes nothing."""
    snap = session.load()
    report = report if report is not None else SafetyReport()
    image = verify_image_file(image_path, sha256, report)
    if image is None:
        return FlashPlan(report, None, None, None, None, None, None)

    devices = FastbootManager.list_devices()
    if not devices:
        raise DeviceError(explain_no_fastboot_device(snap.info.manufacturer, udev.samsung_download_mode_present()))
    dev = select_fastboot_device(devices, serial, snap.info.serial)
    fb = FastbootManager(dev.serial)
    fb_vars = fb.load_vars()
    result = run_preflight(
        info=snap.info,
        partition=partition or snap.partition,
        image=image,
        fb_serial=dev.serial,
        fb=fb_vars,
        size_lookup=fb.partition_size,
        accept_product=accept_product,
        allow_unknown_lock_state=allow_unknown_lock_state,
        report=report,
    )
    command = fb.flash_command(result.target_partition, image.path) if result.target_partition else None
    return FlashPlan(report, image, result.target_partition, command, dev.serial, fb_vars.product, fb)


def execute_flash(plan: FlashPlan, *, reboot: bool = False) -> None:
    """The only function that writes to the device. Callers must have obtained typed confirmation."""
    if not plan.ready or plan.image is None or plan.manager is None or plan.target is None:
        raise SafetyError("Plan is not ready; refusing to flash.")
    try:
        unchanged = (plan.image.path.stat().st_size == plan.image.size
                     and sha256_file(plan.image.path) == plan.image.sha256)
    except OSError as exc:
        raise SafetyError(f"Cannot re-read image: {exc}") from exc
    if not unchanged:
        raise SafetyError("Image changed on disk since the checks ran; re-run the safety checks.")
    plan.manager.flash(plan.target, plan.image.path)
    if reboot:
        plan.manager.reboot()
