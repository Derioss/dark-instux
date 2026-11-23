"""Write a staged key (esp/, config/, payload/ directories) to a device or an image file.

The same code path serves both: an image file is attached to a loop device
first. After copying, the payload is unmounted, mounted again read-only and
checked against the manifest, so what was read back is what was verified.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import tempfile
import time
from collections.abc import Iterable, Iterator
from pathlib import Path

from dark_instux import manifest as mf
from dark_instux.disks.pmbr import set_pmbr_boot_flag
from dark_instux.errors import DarkInstuxError
from dark_instux.media.layout import CONFIG_LABEL, ESP_LABEL, PAYLOAD_LABEL, KeyLayout
from dark_instux.runner import Runner

LOG = logging.getLogger("dark_instux.media")


@contextlib.contextmanager
def block_device(target: str | Path, runner: Runner, *, image_bytes: int | None = None) -> Iterator[str]:
    """Yield a block device for a device path, or for an image file (created at image_bytes)."""
    target = Path(target)
    if image_bytes is None:
        yield str(target)
        return
    if target.exists():
        detach_image(target, runner)
    with open(target, "wb") as f:
        f.truncate(image_bytes)
    loop = runner.output(["losetup", "--find", "--show", "--partscan", target])
    try:
        yield loop
    finally:
        release_foreign_mounts(runner, device_nodes(runner, loop))
        runner.run(["losetup", "--detach", loop], check=False)
        if attached_loops(target, runner):
            LOG.warning("%s is still attached to %s: something still uses it", target, loop)


def attached_loops(image: Path, runner: Runner) -> list[str]:
    out = runner.output(["losetup", "--noheadings", "--output", "NAME", "--associated", str(image)], check=False)
    return out.split()


def detach_image(image: Path, runner: Runner) -> None:
    """Free an image left attached by an earlier run (or attached and auto-mounted by the desktop)."""
    for loop in attached_loops(image, runner):
        LOG.info("%s is still attached to %s: unmounting and detaching it", image, loop)
        release_foreign_mounts(runner, device_nodes(runner, loop))
        runner.run(["losetup", "--detach", loop], check=False)
    runner.run(["udevadm", "settle"], check=False)
    left = attached_loops(image, runner)
    if left:
        raise DarkInstuxError(f"{image} is still attached to {', '.join(left)} and cannot be released")


def device_nodes(runner: Runner, device: str) -> list[str]:
    """A disk and all its partitions."""
    out = runner.output(["lsblk", "--noheadings", "--raw", "--paths", "--output", "PATH", device], check=False)
    return out.split() or [device]


def _unescape(text: str) -> str:
    return re.sub(r"\\x([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1), 16)), text)


def mounts_of(runner: Runner, devices: Iterable[str]) -> list[tuple[str, str]]:
    """(source, mount point) of every mount of the given devices."""
    wanted = set(devices) | {os.path.realpath(d) for d in devices}
    out = runner.output(["findmnt", "--raw", "--noheadings", "--output", "SOURCE,TARGET"], check=False)
    found = []
    for line in out.splitlines():
        source, _, target = line.partition(" ")
        if source in wanted and target:
            found.append((source, _unescape(target)))
    return found


def release_foreign_mounts(runner: Runner, devices: Iterable[str], keep: Iterable[str | Path] = ()) -> None:
    """Unmount whatever another program (desktop automount) mounted from these devices."""
    keep = {str(k) for k in keep}
    for source, target in mounts_of(runner, devices):
        if target in keep:
            continue
        if target in ("/", "/boot", "/boot/efi", "/home", "/usr", "/var"):
            raise DarkInstuxError(f"{source} is mounted on {target}: refusing to touch it")
        if Path(target).name.startswith(MOUNT_PREFIX):
            LOG.info("%s is still mounted on %s, left by an earlier dark-instux run: unmounting it", source, target)
        else:
            LOG.info("%s was mounted on %s by another program: unmounting it", source, target)
        unmount(runner, target)
        if Path(target).name.startswith(MOUNT_PREFIX):
            with contextlib.suppress(OSError):
                Path(target).rmdir()


def find_partitions(device: str, layout: KeyLayout, runner: Runner, timeout: float = 15) -> dict[str, str]:
    """Map esp/config/payload to their device nodes, waiting for udev."""
    wanted = {
        layout.esp_partuuid: "esp",
        layout.config_partuuid: "config",
        layout.payload_partuuid: "payload",
    }
    deadline = time.monotonic() + timeout
    while True:
        runner.run(["udevadm", "settle"], check=False)
        found: dict[str, str] = {}
        out = runner.output(["lsblk", "--noheadings", "--raw", "--paths", "--output", "PATH,PARTUUID", device])
        for line in out.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1].lower() in wanted:
                found[wanted[parts[1].lower()]] = parts[0]
        if len(found) == 3:
            return found
        if time.monotonic() > deadline:
            raise DarkInstuxError(f"partitions of {device} did not appear: found {sorted(found)}")
        runner.run(["partx", "--update", device], check=False)
        time.sleep(0.5)


UDEV_RULES_DIR = Path("/run/udev/rules.d")
MOUNT_PREFIX = "dark-instux-mnt-"


@contextlib.contextmanager
def hidden_from_desktop(layout: KeyLayout, runner: Runner, rules_dir: Path | None = None) -> Iterator[None]:
    """Tell udisks to ignore this key's partitions while it is written.

    Desktop sessions auto-mount, probe and index a new FAT partition as soon as
    it appears, which keeps our temporary mount points busy. The rule matches
    only this build's partition UUIDs and is removed afterwards.

    Args:
        layout: Layout of the key, which gives the partition UUIDs to hide.
        runner: Command runner, used to reload the udev rules.
        rules_dir: Directory for the temporary rule; defaults to ``UDEV_RULES_DIR``.

    Yields:
        Nothing; the rule exists while the context is active.
    """
    rules_dir = rules_dir if rules_dir is not None else UDEV_RULES_DIR
    if not rules_dir.parent.is_dir():  # no udev (container, chroot): nothing to hide from
        yield
        return
    rules = rules_dir / f"90-dark-instux-{layout.build_id}.rules"
    rules.parent.mkdir(parents=True, exist_ok=True)
    rules.write_text(
        "# Temporary, written by dark-instux build: keep the desktop away from the key being written\n"
        + "".join(
            f'ENV{{ID_PART_ENTRY_UUID}}=="{u}", ENV{{UDISKS_IGNORE}}="1", ENV{{UDISKS_AUTO}}="0"\n'
            for u in (layout.esp_partuuid, layout.config_partuuid, layout.payload_partuuid)
        )
    )
    runner.run(["udevadm", "control", "--reload-rules"], check=False)
    try:
        yield
    finally:
        rules.unlink(missing_ok=True)
        runner.run(["udevadm", "control", "--reload-rules"], check=False)


def unmount(runner: Runner, path: str | Path, attempts: int = 10, delay: float = 1.0) -> None:
    """Unmount, retrying while something briefly holds the mount point."""
    for attempt in range(1, attempts + 1):
        runner.run(["sync"], check=False)
        if runner.run(["umount", str(path)], check=False, capture=True).returncode == 0:
            return
        if attempt == 1 or attempt == attempts:
            holders = runner.run(["fuser", "-vm", str(path)], check=False, capture=True).stdout.strip()
            LOG.warning("%s is busy (attempt %d/%d)%s", path, attempt, attempts, f": {holders}" if holders else "")
        if attempt < attempts:
            time.sleep(delay)
    raise DarkInstuxError(
        f"cannot unmount {path}: another program keeps it busy (file manager, indexer, antivirus?). "
        f"Close it, then: sudo umount {path}; sudo losetup -D (for an image)"
    )


@contextlib.contextmanager
def mounted(device: str, runner: Runner, *options: str) -> Iterator[Path]:
    """Mount a device on a temporary directory for the duration of the context.

    Args:
        device: Device to mount.
        runner: Command runner.
        *options: Mount options.

    Yields:
        The mount point; it is unmounted and removed afterwards.
    """
    d = Path(tempfile.mkdtemp(prefix=MOUNT_PREFIX))
    cmd = ["mount"]
    if options:
        cmd += ["-o", ",".join(options)]
    try:
        runner.run([*cmd, device, str(d)])
    except BaseException:
        d.rmdir()
        raise
    try:
        yield d
    finally:
        unmount(runner, d)
        d.rmdir()


def copy_tree(src: Path, dst: Path) -> None:
    """Copy file contents only (FAT keeps no owners or modes)."""
    for p in sorted(src.rglob("*")):
        rel = p.relative_to(src)
        if p.is_dir():
            (dst / rel).mkdir(parents=True, exist_ok=True)
        elif p.is_file():
            (dst / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, dst / rel)


GRUB_I386_DIR = Path("/usr/lib/grub/i386-pc")


def find_bios_grub_install(modules_dir: Path = GRUB_I386_DIR) -> str | None:
    """This machine's grub-install (Debian) or grub2-install (Fedora) with the BIOS modules."""
    if not (modules_dir / "boot.img").is_file():
        return None
    for name in ("grub-install", "grub2-install"):
        exe = shutil.which(name)
        if exe:
            return exe
    return None


def install_bios_grub(device: str, esp: str, runner: Runner, grub_install: str) -> None:
    """GRUB for legacy BIOS on the key: boot code in the protective MBR, core in partition 4.

    It reads the same grub.cfg as UEFI GRUB, from the ESP (boot/grub or boot/grub2).
    """
    with mounted(esp, runner) as mnt:
        runner.run([grub_install, "--target=i386-pc", f"--boot-directory={mnt}/boot", "--modules=part_gpt fat", device])


def write_key(
    device: str,
    layout: KeyLayout,
    staging: Path,
    runner: Runner,
    *,
    grub_install: str | None = None,
    pmbr_boot_flag: bool = False,
) -> None:
    """Partition, format, populate and verify a key from ``staging``."""
    if layout.bios and not grub_install:
        raise DarkInstuxError("a BIOS-bootable key needs grub-install with the i386-pc modules")
    with hidden_from_desktop(layout, runner):
        _write_key(device, layout, staging, runner, grub_install)
        if pmbr_boot_flag:
            LOG.info("marking the protective MBR active (--pmbr-boot-flag)")
            set_pmbr_boot_flag(device)


def _write_key(device: str, layout: KeyLayout, staging: Path, runner: Runner, grub_install: str | None) -> None:
    """Partition, format and fill a block device, then read the payload back to verify it.

    Args:
        device: Block device to overwrite.
        layout: Partition layout of the key.
        staging: Directory holding the ``esp``, ``config`` and ``payload`` trees to copy.
        runner: Command runner.
        grub_install: Path of ``grub-install`` for the legacy BIOS boot code, or ``None`` to skip it.

    Raises:
        ManifestError: If the payload read back does not match its manifest or signature.
    """
    release_foreign_mounts(runner, device_nodes(runner, device))  # e.g. the old key's auto-mounted partitions
    LOG.info("partitioning %s", device)
    runner.run(["wipefs", "--all", "--force", device])
    runner.run(
        ["sfdisk", "--wipe", "always", "--wipe-partitions", "always", device],
        input=layout.sfdisk_script(),
    )
    parts = find_partitions(device, layout, runner)

    def release() -> None:
        runner.run(["udevadm", "settle"], check=False)
        release_foreign_mounts(runner, [device, *parts.values()])

    release()

    LOG.info("formatting %s", ", ".join(f"{k}={v}" for k, v in sorted(parts.items())))
    runner.run(["mkfs.vfat", "-F", "32", "-n", ESP_LABEL, "-i", layout.esp_volid, parts["esp"]])
    runner.run(["mkfs.vfat", "-F", "32", "-n", CONFIG_LABEL, "-i", layout.config_volid, parts["config"]])
    runner.run(
        [
            "mkfs.ext4",
            "-q",
            "-F",
            "-L",
            PAYLOAD_LABEL,
            "-U",
            layout.payload_fsuuid,
            "-m",
            "0",
            "-O",
            "^has_journal",
            parts["payload"],
        ]
    )

    for name in ("esp", "config", "payload"):
        LOG.info("copying the %s partition", name)
        release()
        with mounted(parts[name], runner) as mnt:
            if name == "payload":
                runner.run(["cp", "-a", "--no-preserve=ownership", f"{staging / name}/.", str(mnt)])
            else:
                copy_tree(staging / name, mnt)
        runner.run(["sync"])

    if layout.bios and grub_install:
        LOG.info("installing GRUB for legacy BIOS on %s", device)
        release()
        install_bios_grub(device, parts["esp"], runner, grub_install)

    LOG.info("reading the payload back to verify it")
    release()
    with mounted(parts["payload"], runner, "ro") as mnt:
        manifest = mf.Manifest.load(mnt)
        problems = mf.verify_payload(manifest, mnt)
        problems += mf.verify_signature(mnt, runner)
    if problems:
        raise mf.ManifestError(problems)
