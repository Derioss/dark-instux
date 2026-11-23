"""Description of a block device as seen by the installer."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Disk:
    """A whole block device with the attributes disk matchers can use.

    Attributes come from lsblk and udev. Any of them can be missing (``None``),
    for example a virtual disk without a WWN; a matcher on a missing attribute
    never matches.
    """

    path: str
    kind: str = "disk"
    size_bytes: int = 0
    serial: str | None = None
    wwn: str | None = None
    model: str | None = None
    vendor: str | None = None
    transport: str | None = None
    removable: bool = False
    by_id: tuple[str, ...] = ()
    has_data: bool = False

    @property
    def is_candidate_kind(self) -> bool:
        """Only real disks can ever be written; never loop, md, dm, optical or RAM."""
        name = self.path.rsplit("/", 1)[-1]
        return self.kind == "disk" and not name.startswith(("ram", "zram"))

    def describe(self) -> str:
        """Describe the disk on one line: path, model, serial, WWN and size."""
        parts = [self.path]
        if self.model:
            parts.append(self.model.strip())
        if self.serial:
            parts.append(f"serial {self.serial.strip()}")
        if self.wwn:
            parts.append(f"wwn {self.wwn.strip()}")
        parts.append(f"{self.size_bytes / 1e9:.1f} GB")
        return ", ".join(parts)
