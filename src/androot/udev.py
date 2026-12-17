"""Linux USB / udev permission helper (read-only: it never writes to /etc)."""

from __future__ import annotations

import getpass
import grp
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

RULE_DIRS: tuple[Path, ...] = (
    Path("/etc/udev/rules.d"),
    Path("/run/udev/rules.d"),
    Path("/usr/lib/udev/rules.d"),
    Path("/lib/udev/rules.d"),
)
SYSFS_USB = Path("/sys/bus/usb/devices")
SUGGESTED_FILE = "/etc/udev/rules.d/51-android.rules"

KNOWN_VENDORS: dict[str, str] = {
    "18d1": "Google",
    "04e8": "Samsung",
    "2717": "Xiaomi",
    "2a70": "OnePlus",
    "22b8": "Motorola",
    "12d1": "Huawei",
    "0fce": "Sony",
    "1004": "LG",
    "0bb4": "HTC",
    "0b05": "ASUS",
    "22d9": "OPPO/realme",
    "19d2": "ZTE",
    "0e8d": "MediaTek",
    "05c6": "Qualcomm",
}
SAMSUNG_VENDOR = "04e8"
SAMSUNG_DOWNLOAD_PIDS = {"685d"}  # heuristic: Odin/Download mode

_VENDOR_RE = re.compile(r'ATTRS?\{idVendor\}\s*==\s*"([0-9a-fA-F]{4})"')


def connected_usb_ids(sysfs: Path = SYSFS_USB) -> set[tuple[str, str]]:
    """Return {(vendor_id, product_id)} for every USB device the kernel sees."""
    found: set[tuple[str, str]] = set()
    if not sysfs.is_dir():
        return found
    for dev in sysfs.iterdir():
        try:
            vid = (dev / "idVendor").read_text().strip().lower()
            pid = (dev / "idProduct").read_text().strip().lower()
        except OSError:
            continue
        found.add((vid, pid))
    return found


def samsung_download_mode_present(sysfs: Path = SYSFS_USB) -> bool:
    return any(v == SAMSUNG_VENDOR and p in SAMSUNG_DOWNLOAD_PIDS for v, p in connected_usb_ids(sysfs))


def _vendors_in_rules(dirs: Iterable[Path]) -> set[str]:
    covered: set[str] = set()
    for d in dirs:
        if not d.is_dir():
            continue
        for rules in d.glob("*.rules"):
            try:
                text = rules.read_text(errors="replace")
            except OSError:
                continue
            covered.update(m.lower() for m in _VENDOR_RE.findall(text))
    return covered


@dataclass(frozen=True, slots=True)
class UdevStatus:
    connected_vendors: frozenset[str]
    covered_vendors: frozenset[str]
    missing_vendors: tuple[str, ...] = field(default_factory=tuple)
    plugdev_exists: bool = False
    user_in_plugdev: bool = False

    @property
    def ok(self) -> bool:
        return not self.missing_vendors


def check_udev(dirs: Iterable[Path] = RULE_DIRS, sysfs: Path = SYSFS_USB) -> UdevStatus:
    connected = {v for v, _ in connected_usb_ids(sysfs) if v in KNOWN_VENDORS}
    covered = _vendors_in_rules(dirs)
    missing = tuple(sorted(connected - covered))
    try:
        group = grp.getgrnam("plugdev")
        exists = True
        member = group.gr_gid in os.getgroups() or getpass.getuser() in group.gr_mem
    except KeyError:
        exists, member = False, False
    return UdevStatus(frozenset(connected), frozenset(covered), missing, exists, member)


def suggested_rules(vendors: Iterable[str]) -> str:
    lines = [f"# {KNOWN_VENDORS.get(v, 'Android device')}\n"
             f'SUBSYSTEM=="usb", ATTR{{idVendor}}=="{v}", MODE="0660", GROUP="plugdev", TAG+="uaccess"'
             for v in vendors]
    return "\n".join(lines) + "\n"


def guidance(status: UdevStatus) -> str:
    if not status.connected_vendors:
        return ("No known Android USB vendor detected. Plug in the device (and unlock it); "
                "if it is connected and still missing, try another cable/port.")
    if status.ok:
        names = ", ".join(KNOWN_VENDORS[v] for v in sorted(status.connected_vendors))
        return (f"udev rules found for: {names}. If adb/fastboot still reports 'no permissions', run "
                "`sudo udevadm control --reload-rules && sudo udevadm trigger`, then replug the device.")
    steps = [
        "udev rules are missing for: " + ", ".join(f"{KNOWN_VENDORS[v]} ({v})" for v in status.missing_vendors),
        "",
        f"1. Create {SUGGESTED_FILE} with:",
        "",
        *("   " + ln for ln in suggested_rules(status.missing_vendors).splitlines()),
        "",
        "2. Reload and re-trigger:",
        "   sudo udevadm control --reload-rules && sudo udevadm trigger",
    ]
    if status.plugdev_exists and not status.user_in_plugdev:
        steps += ["3. Add yourself to plugdev, then log out and back in:",
                  "   sudo usermod -aG plugdev $USER"]
    else:
        steps.append("3. Replug the device (distro packages `android-udev-rules` / "
                     "`android-sdk-platform-tools-common` also provide a full rule set).")
    return "\n".join(steps)
