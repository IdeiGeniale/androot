"""Command-line front end. Thin: all decisions live in the manager / safety modules."""

from __future__ import annotations

import argparse
import shlex
import sys
from collections.abc import Sequence
from pathlib import Path

from . import __version__, workflow
from .adb_manager import DOWNLOAD_DIR, AdbManager
from .errors import AndrootError, SafetyError
from .safety_checks import (
    ALLOWED_PARTITIONS,
    SafetyReport,
    confirm_flash,
    verify_image_file,
)


def cmd_doctor(_: argparse.Namespace) -> int:
    report, notes = workflow.doctor()
    print(report.render(summary=False))
    print("\n".join(notes))
    return 0 if report.ok else 1


def cmd_info(args: argparse.Namespace) -> int:
    info, advice, path = workflow.read_device_info(args.serial)
    print(f"Serial       : {info.serial}\nDevice       : {info.manufacturer} {info.model} ({info.codename})")
    print(f"Android SDK  : {info.sdk}  (launch API: {info.first_api_level})")
    print(f"Slots        : {'A/B, active ' + (info.active_slot or '?') if info.is_ab else 'A-only'}")
    print(f"Patch target : {advice.partition}  [{advice.confidence} confidence: {advice.reason}]")
    print(f"Snapshot     : {path}")
    return 0


def cmd_push(args: argparse.Namespace) -> int:
    report = SafetyReport()
    image = verify_image_file(args.image, args.sha256, report)
    print(report.render())
    if image is None or not report.ok:
        raise SafetyError("Image failed verification; not pushing.")
    remote = AdbManager.connect(args.serial).push(image.path, DOWNLOAD_DIR)
    print(f"Pushed to {remote}. Patch it in the Magisk/KernelSU app, then run `androot pull`.")
    return 0


def cmd_pull(args: argparse.Namespace) -> int:
    out = AdbManager.connect(args.serial).pull_latest_patched(args.out, args.pattern)
    report = SafetyReport()
    verify_image_file(out, None, report)
    print(f"Pulled {out}\n{report.render()}")
    return 0 if report.ok else 1


def cmd_reboot_bootloader(args: argparse.Namespace) -> int:
    AdbManager.connect(args.serial).reboot_bootloader()
    print("Rebooting to bootloader. Samsung devices enter Download mode instead (not fastboot).")
    return 0


def cmd_flash(args: argparse.Namespace) -> int:
    report = SafetyReport()
    try:
        plan = workflow.prepare_flash(
            image_path=args.image, partition=args.partition, sha256=args.sha256, serial=args.serial,
            accept_product=args.accept_product, allow_unknown_lock_state=args.allow_unknown_lock_state,
            report=report,
        )
    except AndrootError:
        if report.checks:
            print(report.render(summary=False))
        raise
    print(plan.report.render())
    if not plan.ready or plan.command is None or plan.target is None:
        raise SafetyError("Pre-flight failed.")
    if args.dry_run:
        print("\n[dry-run] would execute:\n  " + shlex.join(plan.command))
        return 0
    confirm_flash(plan.target, plan.serial or "?", plan.product)
    workflow.execute_flash(plan, reboot=args.reboot)
    print(f"Flashed {plan.target}." + (" Rebooting." if args.reboot else " Run `fastboot reboot` when ready."))
    return 0


def cmd_gui(_: argparse.Namespace) -> int:
    try:
        from . import gui
    except ImportError as exc:
        raise AndrootError(
            "tkinter is not installed. Debian/Ubuntu: `sudo apt install python3-tk`; "
            "Fedora: `sudo dnf install python3-tkinter`; Arch: `sudo pacman -S tk`."
        ) from exc
    return gui.main()


def gui_entry() -> int:
    """Console-script entry point for `androot-gui`."""
    return main(["gui"])


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="androot", description="Safe boot-image patching workflow for Android.")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    def add(name: str, func, help_: str, serial: bool = True) -> argparse.ArgumentParser:
        sp = sub.add_parser(name, help=help_)
        if serial:
            sp.add_argument("-s", "--serial", help="pin a specific device serial")
        sp.set_defaults(func=func)
        return sp

    add("doctor", cmd_doctor, "check adb/fastboot, udev rules and attached devices", serial=False)
    add("gui", cmd_gui, "launch the graphical interface", serial=False)
    add("info", cmd_info, "read device info over ADB and save the safety snapshot")
    sp = add("push", cmd_push, "verify and push a stock image to /sdcard/Download")
    sp.add_argument("image", type=Path)
    sp.add_argument("--sha256")
    sp = add("pull", cmd_pull, "pull the newest patched image from the device")
    sp.add_argument("-o", "--out", type=Path, default=Path("."))
    sp.add_argument("--pattern", default="magisk_patched*.img")
    add("reboot-bootloader", cmd_reboot_bootloader, "adb reboot bootloader")
    sp = add("flash", cmd_flash, "pre-flight checks, typed confirmation, then fastboot flash")
    sp.add_argument("image", type=Path)
    sp.add_argument("--partition", choices=ALLOWED_PARTITIONS, help="default: the snapshot's recommendation")
    sp.add_argument("--sha256", help="reference SHA-256 of the image")
    sp.add_argument("--dry-run", action="store_true", help="run all checks, print the command, flash nothing")
    sp.add_argument("--accept-product", metavar="NAME", help="acknowledge a fastboot product name that differs from ADB's")
    sp.add_argument("--allow-unknown-lock-state", action="store_true")
    sp.add_argument("--reboot", action="store_true", help="reboot after a successful flash")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except AndrootError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        print("\naborted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
