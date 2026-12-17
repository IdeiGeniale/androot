"""Persist the ADB-side device snapshot so fastboot-mode checks can cross-reference it.

Once the phone is in the bootloader ADB is gone, so identity facts must be captured earlier.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

from .adb_manager import DeviceInfo, PartitionAdvice
from .errors import SafetyError

MAX_AGE_S = 24 * 3600


def state_path() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return base / "androot" / "session.json"


@dataclass(frozen=True, slots=True)
class Snapshot:
    info: DeviceInfo
    partition: str
    saved_at: float


def save(info: DeviceInfo, advice: PartitionAdvice, path: Path | None = None) -> Path:
    path = path or state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"info": info.to_dict(), "partition": advice.partition, "saved_at": time.time()}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2))
    tmp.chmod(0o600)
    tmp.replace(path)
    return path


def load(path: Path | None = None, max_age_s: float = MAX_AGE_S) -> Snapshot:
    path = path or state_path()
    try:
        data = json.loads(path.read_text())
        snap = Snapshot(DeviceInfo.from_dict(data["info"]), data["partition"], float(data["saved_at"]))
    except FileNotFoundError:
        raise SafetyError("No device snapshot. Boot the phone into Android and run `androot info` first; "
                          "the snapshot is what lets us verify the bootloader device is the same model.") from None
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise SafetyError(f"Corrupt device snapshot ({exc}). Re-run `androot info`.") from exc
    if time.time() - snap.saved_at > max_age_s:
        raise SafetyError("Device snapshot is older than 24h. Re-run `androot info` to refresh it.")
    return snap
