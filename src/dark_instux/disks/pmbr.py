"""The boot indicator of a GPT protective MBR, for old BIOSes."""

from __future__ import annotations

import os
from pathlib import Path

from dark_instux.errors import DarkInstuxError


def set_pmbr_boot_flag(device: str | Path) -> None:
    """Mark the GPT protective MBR entry active (boot indicator 0x80).

    Some old BIOSes only boot a disk whose MBR has an active entry. The UEFI
    specification wants it inactive, and a few UEFI firmwares mind: optional.
    """
    with open(device, "r+b") as f:
        f.seek(446)
        entry = bytearray(f.read(16))
        f.seek(510)
        if f.read(2) != b"\x55\xaa" or entry[4] != 0xEE:
            raise DarkInstuxError(f"{device} has no GPT protective MBR")
        entry[0] = 0x80
        f.seek(446)
        f.write(entry)
        f.flush()
        os.fsync(f.fileno())
