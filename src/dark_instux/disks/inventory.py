"""Disk inventory from lsblk and /dev/disk/by-id.

Parsing is separate from running lsblk so it can be tested with recorded output.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from dark_instux.disks.model import Disk
from dark_instux.errors import DarkInstuxError

LSBLK_COLUMNS = "NAME,PATH,TYPE,SIZE,MODEL,VENDOR,SERIAL,WWN,TRAN,RM,FSTYPE,PTTYPE"
BY_ID_DIR = Path("/dev/disk/by-id")


def _truthy(value: Any) -> bool:
    """lsblk prints booleans as true/false in new versions and as '0'/'1' in old ones."""
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true"}
    return bool(value)


def _clean(value: Any) -> str | None:
    """Convert a value to a stripped string, or ``None`` if it is missing or blank."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def parse_lsblk(text: str, by_id: dict[str, list[str]] | None = None) -> list[Disk]:
    """Turn ``lsblk --json --bytes`` output into top-level `Disk` entries."""
    try:
        devices = json.loads(text)["blockdevices"]
    except (ValueError, KeyError) as exc:
        raise DarkInstuxError(f"cannot parse lsblk output: {exc}") from exc

    by_id = by_id or {}
    disks: list[Disk] = []
    for dev in devices:
        path = dev.get("path") or f"/dev/{dev['name']}"
        disks.append(
            Disk(
                path=path,
                kind=str(dev.get("type") or ""),
                size_bytes=int(dev.get("size") or 0),
                serial=_clean(dev.get("serial")),
                wwn=_clean(dev.get("wwn")),
                model=_clean(dev.get("model")),
                vendor=_clean(dev.get("vendor")),
                transport=_clean(dev.get("tran")),
                removable=_truthy(dev.get("rm")),
                by_id=tuple(sorted(by_id.get(path, []))),
                has_data=bool(dev.get("children")) or bool(dev.get("fstype")) or bool(dev.get("pttype")),
            )
        )
    return disks


def read_by_id(directory: Path = BY_ID_DIR) -> dict[str, list[str]]:
    """Map each device path to the names that point at it under /dev/disk/by-id."""
    result: dict[str, list[str]] = {}
    if not directory.is_dir():
        return result
    for entry in directory.iterdir():
        if entry.is_symlink():
            result.setdefault(os.path.realpath(entry), []).append(entry.name)
    return result


def list_disks() -> list[Disk]:
    """Inventory the disks of the running system. Needs lsblk from util-linux."""
    try:
        out = subprocess.run(
            ["lsblk", "--json", "--bytes", "--output", LSBLK_COLUMNS],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        raise DarkInstuxError(f"lsblk failed: {exc}") from exc
    return parse_lsblk(out, read_by_id())
