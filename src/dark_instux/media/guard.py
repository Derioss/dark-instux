"""Refuse to write a key on anything that does not look like a spare USB key."""

from __future__ import annotations

import json
from dataclasses import dataclass

from dark_instux.errors import Problem, ProblemsError
from dark_instux.runner import Runner
from dark_instux.util import human


class DeviceRefused(ProblemsError):
    """The target device failed a safety check."""


@dataclass(frozen=True)
class DeviceInfo:
    path: str
    size_bytes: int
    model: str
    transport: str
    removable: bool

    def describe(self) -> str:
        """Describe the device on one line: path, model, size and transport."""
        bits = [self.path, self.model or "unknown model", human(self.size_bytes)]
        if self.transport:
            bits.append(self.transport)
        return ", ".join(bits)


AUTOMOUNT_ROOTS = ("/media/", "/run/media/")


def is_automount(mountpoint: str) -> bool:
    """Mounts made by the desktop (udisks): dark-instux may release them."""
    return mountpoint.startswith(AUTOMOUNT_ROOTS)


def _walk(dev: dict):
    """Yield a ``lsblk`` device and, recursively, all its children."""
    yield dev
    for child in dev.get("children") or []:
        yield from _walk(child)


def inspect_device(path: str, runner: Runner) -> tuple[DeviceInfo, list[str]]:
    """Return the device and the mount points of anything on it."""
    out = runner.output(["lsblk", "--json", "--bytes", "--output", "PATH,TYPE,SIZE,MODEL,TRAN,RM,MOUNTPOINTS", path])
    devices = json.loads(out)["blockdevices"]
    if not devices:
        raise DeviceRefused([Problem(path, "not a block device")])
    top = devices[0]
    mounts: list[str] = []
    for d in _walk(top):
        mounts += [m for m in (d.get("mountpoints") or []) if m]
    rm = top.get("rm")
    info = DeviceInfo(
        path=top.get("path") or path,
        size_bytes=int(top.get("size") or 0),
        model=(top.get("model") or "").strip(),
        transport=(top.get("tran") or "").strip(),
        removable=rm in (True, 1, "1", "true"),
    )
    if top.get("type") != "disk":
        raise DeviceRefused([Problem(path, f"is a {top.get('type')}, not a whole disk")])
    return info, mounts


def check_device(path: str, runner: Runner, *, needed_bytes: int = 0, allow_fixed: bool = False) -> DeviceInfo:
    """Make sure a device can safely be overwritten by a key.

    Refuses a device in use, one holding the running system, a fixed (non removable, non USB) disk
    unless explicitly allowed, and one too small.

    Args:
        path: Device path, for example ``/dev/sdb``.
        runner: Command runner.
        needed_bytes: Minimum size required; 0 skips the check.
        allow_fixed: Accept a non-removable disk.

    Returns:
        Information about the device.

    Raises:
        DeviceRefused: With every reason found.
    """
    info, mounts = inspect_device(path, runner)
    problems = []
    other = [m for m in mounts if not is_automount(m)]
    if other:
        problems.append(Problem(path, f"is in use, mounted on: {', '.join(sorted(other))}"))
    if "/" in mounts or "/boot" in mounts or "/boot/efi" in mounts:
        problems.append(Problem(path, "holds the running system"))
    if not (info.removable or info.transport == "usb") and not allow_fixed:
        problems.append(Problem(path, "is not a removable/USB disk (use --allow-fixed-disk if you really mean it)"))
    if needed_bytes and info.size_bytes < needed_bytes:
        problems.append(Problem(path, f"is too small: {human(info.size_bytes)}, need {human(needed_bytes)}"))
    if problems:
        raise DeviceRefused(problems)
    return info
