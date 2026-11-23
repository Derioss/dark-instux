"""Facts about the live machine and the mounted target, and the chroot mounts."""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dark_instux.disks.pmbr import set_pmbr_boot_flag  # noqa: F401 (re-exported for the pipeline)
from dark_instux.distro.base import BiosDisk, EspPartition
from dark_instux.errors import DarkInstuxError
from dark_instux.runner import Runner

LOG = logging.getLogger("dark_instux.install")


def mount_source(runner: Runner, mountpoint: str | Path) -> tuple[str, str]:
    """(uuid, source device) of the file system mounted exactly at mountpoint."""
    out = runner.output(["findmnt", "--noheadings", "--output", "UUID,SOURCE", "--mountpoint", str(mountpoint)])
    parts = out.split()
    if len(parts) != 2:
        raise DarkInstuxError(f"nothing (or no UUID) is mounted on {mountpoint}: {out!r}")
    return parts[0], parts[1]


def is_mountpoint(runner: Runner, path: str | Path) -> bool:
    return runner.run(["mountpoint", "--quiet", str(path)], check=False).returncode == 0


def esp_partitions(source: str, sys_root: Path = Path("/sys")) -> list[EspPartition]:
    """The partitions behind the ESP: one, or the members of an md RAID 1."""
    name = Path(os.path.realpath(source)).name
    block = sys_root / "class/block"
    members = [name]
    if (block / name / "md").is_dir():
        members = sorted(p.name for p in (block / name / "slaves").iterdir())
    result = []
    for m in members:
        part_file = block / m / "partition"
        if not part_file.is_file():
            raise DarkInstuxError(f"/dev/{m} holds the ESP but is not a partition")
        disk = Path(os.path.realpath(block / m)).parent.name
        result.append(EspPartition(f"/dev/{disk}", int(part_file.read_text().strip())))
    return result


def parent_disk(runner: Runner, device: str) -> str | None:
    out = runner.output(["lsblk", "--noheadings", "--nodeps", "--paths", "--output", "PKNAME", device], check=False)
    return out.strip() or None


def mdadm_scan(runner: Runner) -> str:
    return runner.output(["mdadm", "--detail", "--scan"], check=False)


@dataclass
class ChrootMounts:
    """Kernel file systems, udev data and the key's repository inside /target."""

    runner: Runner
    root: Path
    repo_source: Path | None = None
    repo_dest: str = "/var/lib/dark-instux/repo"
    mounted: list[Path] = field(default_factory=list)

    def _mount(self, args: list[str], dest: Path) -> None:
        """Mount something on ``dest`` (created if needed) and remember it for the teardown."""
        dest.mkdir(parents=True, exist_ok=True)
        self.runner.run(["mount", *args, str(dest)])
        self.mounted.append(dest)

    def setup(self) -> None:
        """Mount ``/dev``, ``/proc``, ``/sys``, a private ``/run`` and the offline repository in the chroot.

        The ``/run`` is private so that ``systemctl`` in the chroot does not talk to the live system's
        systemd; only the udev database is shared.
        """
        r = self.root
        self._mount(["--rbind", "/dev"], r / "dev")
        self.runner.run(["mount", "--make-rslave", str(r / "dev")])
        self._mount(["-t", "proc", "proc"], r / "proc")
        self._mount(["--rbind", "/sys"], r / "sys")  # includes efivars
        self.runner.run(["mount", "--make-rslave", str(r / "sys")])
        # A private /run: binding the live one would make systemctl in the chroot
        # talk to the live system's systemd. Only udev's database is shared.
        self._mount(["-t", "tmpfs", "-o", "mode=0755", "tmpfs"], r / "run")
        if Path("/run/udev").is_dir():
            self._mount(["--bind", "/run/udev"], r / "run/udev")
        (r / "run/lock").mkdir(exist_ok=True)
        (r / "run/lvm").mkdir(exist_ok=True)
        if self.repo_source is not None:
            self.bind_repo()

    def bind_repo(self) -> None:
        assert self.repo_source is not None
        self._mount(["--bind", "-o", "ro", str(self.repo_source)], self.root / self.repo_dest.lstrip("/"))

    def unbind_repo(self) -> None:
        """Unmount the offline repository from the chroot and remove its empty mount point."""
        dest = self.root / self.repo_dest.lstrip("/")
        if dest in self.mounted:
            self.runner.run(["umount", str(dest)])
            self.mounted.remove(dest)
        if dest.is_dir() and not any(dest.iterdir()):
            dest.rmdir()

    def teardown(self) -> list[str]:
        """Unmount in reverse order; return the mount points that stayed busy."""
        busy = []
        for dest in reversed(self.mounted):
            if self.runner.run(["umount", "--recursive", str(dest)], check=False).returncode != 0:
                LOG.warning("%s is busy, detaching it lazily", dest)
                if self.runner.run(["umount", "--recursive", "--lazy", str(dest)], check=False).returncode:
                    busy.append(str(dest))
        self.mounted.clear()
        return busy


# ----- UEFI boot entries

_ENTRY_RE = re.compile(r"^Boot([0-9A-Fa-f]{4})\*?\s+(.*?)(\t|\s{2,}|$)")


def efi_entries(runner: Runner) -> dict[str, str]:
    """Boot number -> label, from efibootmgr's listing."""
    entries = {}
    for line in runner.output(["efibootmgr"]).splitlines():
        m = _ENTRY_RE.match(line)
        if m:
            entries[m.group(1).upper()] = m.group(2).strip()
    return entries


def efi_boot_order(runner: Runner) -> list[str]:
    """Read the UEFI ``BootOrder`` with ``efibootmgr``.

    Args:
        runner: Command runner.

    Returns:
        The boot entry numbers in order, upper case; empty if there is no boot order.
    """
    for line in runner.output(["efibootmgr"]).splitlines():
        if line.startswith("BootOrder:"):
            return [n.strip().upper() for n in line.split(":", 1)[1].split(",") if n.strip()]
    return []


def set_efi_entries(runner: Runner, label: str, loader: str, parts: list[EspPartition]) -> str | None:
    """Replace the entries named ``label`` with one per ESP partition, first in BootOrder.

    Returns the boot number of the preferred new entry (the first ESP partition's).
    """
    for num, name in efi_entries(runner).items():
        if name == label:
            runner.run(["efibootmgr", "--quiet", "--bootnum", num, "--delete-bootnum"])
    # efibootmgr --create puts the new entry first, so create the preferred one last.
    for part in reversed(parts):
        runner.run(
            [
                "efibootmgr",
                "--quiet",
                "--create",
                "--disk",
                part.disk,
                "--part",
                str(part.number),
                "--label",
                label,
                "--loader",
                loader,
            ]
        )
    ours = {num for num, name in efi_entries(runner).items() if name == label}
    for num in efi_boot_order(runner):
        if num in ours:
            return num
    return sorted(ours)[0] if ours else None


BIOS_BOOT_TYPE = "21686148-6449-6e6f-744e-656564454649"
_STABLE_PREFIXES = ("wwn-", "nvme-eui", "nvme-", "ata-", "scsi-")


def bios_boot_disks(runner: Runner, disks) -> list[BiosDisk]:
    """The target disks that received a BIOS boot (bios_grub) partition, in alias order."""
    found = []
    for disk in disks:
        out = runner.output(
            ["lsblk", "--noheadings", "--raw", "--paths", "--output", "PATH,PARTTYPE", disk.path], check=False
        )
        if any(line.split()[-1].lower() == BIOS_BOOT_TYPE for line in out.splitlines() if len(line.split()) == 2):
            stable = next(
                (f"/dev/disk/by-id/{n}" for prefix in _STABLE_PREFIXES for n in disk.by_id if n.startswith(prefix)),
                disk.path,
            )
            found.append(BiosDisk(disk.path, stable))
    return found
