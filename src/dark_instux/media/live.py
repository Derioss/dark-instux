"""The live system on every key: Debian, booted by Debian's signed shim and GRUB.

It is the same whatever distribution the key installs: it only needs Python,
py_part_recipe and the disk tools. It is built in a container, exported, given
its dark-instux service, and packed as a squashfs that live-boot mounts as root.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

import dark_instux
from dark_instux.errors import DarkInstuxError
from dark_instux.media.container import Engine
from dark_instux.runner import Runner
from dark_instux.util import Target

LOG = logging.getLogger("dark_instux.live")

LIVE_IMAGE = "docker.io/library/debian:trixie"
LIB_DIR = "/opt/dark-instux/lib"
# py_part_recipe 0.2.1 from PyPI: mdadm --metadata, --run and --bitmap. Pinned by exact version.
DEFAULT_PPR = "py-part-recipe==0.2.1"

LIVE_PACKAGES = [
    "linux-image-amd64",
    "live-boot",
    "systemd-sysv",
    "udev",
    "kmod",
    "python3",
    "python3-parted",
    "python3-yaml",
    "mdadm",
    "lvm2",
    "dosfstools",
    "e2fsprogs",
    "xfsprogs",
    "btrfs-progs",
    "exfatprogs",
    "ntfs-3g",
    "parted",
    "fdisk",
    "gdisk",
    "util-linux",
    "efibootmgr",
    "openssh-client",
    "tar",
    "gzip",
    "zstd",
    "xz-utils",
    "kbd",
    "less",
    "procps",
    "iproute2",
    "pciutils",
    "shim-signed",
    "grub-efi-amd64-signed",
    "ca-certificates",
    "firmware-linux-free",
    "policycoreutils",
    "attr",
]

BUILD_SCRIPT = r"""
set -eu
export DEBIAN_FRONTEND=noninteractive
PPR_SPEC="$1"; shift
apt-get update
apt-get install -y --no-install-recommends "$@" python3-pip git
mkdir -p /opt/dark-instux/lib
pip3 install --break-system-packages --no-deps --no-cache-dir --target /opt/dark-instux/lib "$PPR_SPEC"
cp -a /src/dark_instux /opt/dark-instux/lib/
find /opt/dark-instux/lib -name __pycache__ -prune -exec rm -rf {} +
apt-get purge -y python3-pip git
apt-get autoremove -y --purge
update-initramfs -u -k all
apt-get clean
rm -rf /var/lib/apt/lists/*
"""

SERVICE = """\
[Unit]
Description=dark-instux unattended installer
After=local-fs.target systemd-udev-settle.service
Wants=systemd-udev-settle.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/dark-instux install
StandardInput=null
StandardOutput=journal+console
StandardError=journal+console
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
"""

WRAPPER = f"""\
#!/bin/sh
export PYTHONPATH={LIB_DIR}
exec /usr/bin/python3 -m dark_instux.cli "$@"
"""

AUTOLOGIN = """\
[Service]
ExecStart=
ExecStart=-/sbin/agetty --autologin root --noclear %I $TERM
"""

ISSUE = """\
dark-instux live system. The installer reports on tty1; this console (tty2) is
a root shell for diagnostics. Logs: journalctl -u dark-instux-install, and
dark-instux/logs/ on the CONFIG partition of the key.

"""


@dataclass(frozen=True)
class LiveFiles:
    vmlinuz: Path
    initrd: Path
    squashfs: Path
    shim: Path
    grub: Path
    mokmanager: Path | None


def customize(root: Path) -> None:
    """Install the dark-instux service and console setup into an extracted live root."""
    t = Target(root)
    t.write("/usr/local/sbin/dark-instux", WRAPPER, 0o755)
    t.write("/etc/systemd/system/dark-instux-install.service", SERVICE)
    t.symlink(
        "/etc/systemd/system/multi-user.target.wants/dark-instux-install.service",
        "/etc/systemd/system/dark-instux-install.service",
    )
    # tty1 shows the installer; tty2 is an autologin root shell for diagnostics.
    t.symlink("/etc/systemd/system/getty@tty1.service", "/dev/null")
    # logind starts its own login prompt (autovt@tty1) on demand, which would clear the
    # installer's messages: no automatic consoles at all, tty2 is enabled explicitly.
    t.write("/etc/systemd/logind.conf.d/dark-instux.conf", "[Login]\nNAutoVTs=0\nReserveVT=0\n")
    t.write("/etc/systemd/system/getty@tty2.service.d/autologin.conf", AUTOLOGIN)
    t.symlink(
        "/etc/systemd/system/getty.target.wants/getty@tty2.service",
        "/lib/systemd/system/getty@.service",
    )
    t.write("/etc/hostname", "dark-instux-live\n")
    t.write("/etc/hosts", "127.0.0.1\tlocalhost dark-instux-live\n::1\t\tlocalhost\n")
    t.write("/etc/issue", ISSUE)
    t.write("/etc/fstab", "# live system: nothing to mount\n")
    t.write("/etc/machine-id", "", 0o444)
    if t.exists("/etc/resolv.conf"):
        t.remove("/etc/resolv.conf")
    t.write("/etc/resolv.conf", "")


def live_fingerprint(ppr_spec: str) -> str:
    """Inputs of the live system: its recipe and the dark-instux code it carries."""
    h = hashlib.sha256()
    for part in (LIVE_IMAGE, ppr_spec, BUILD_SCRIPT, SERVICE, WRAPPER, " ".join(LIVE_PACKAGES)):
        h.update(part.encode() + b"\0")
    src = Path(dark_instux.__file__).parent
    for f in sorted(src.rglob("*")):
        if f.is_file() and "__pycache__" not in f.parts:
            h.update(str(f.relative_to(src)).encode() + b"\0" + f.read_bytes())
    return h.hexdigest()


def _newest(paths: list[Path], what: str) -> Path:
    """Return the last path in sorted order (the newest version).

    Raises:
        DarkInstuxError: If the list is empty; ``what`` names the missing item.
    """
    if not paths:
        raise DarkInstuxError(f"the live root has no {what}")
    return sorted(paths)[-1]


def build_live(engine: Engine, runner: Runner, workdir: Path, ppr_spec: str = DEFAULT_PPR) -> LiveFiles:
    """Build the live system booted by the key, unless a matching build is cached.

    A container image is pulled, the dark-instux package and its dependencies are installed in it,
    and the result is exported, customized and packed into a squashfs. The kernel, initrd and signed
    EFI binaries are copied out of it.

    Args:
        engine: Container engine.
        runner: Command runner.
        workdir: Cache directory of the live system.
        ppr_spec: pip requirement for py-part-recipe in the live system.

    Returns:
        The paths of the files built.
    """
    workdir.mkdir(parents=True, exist_ok=True)
    out = workdir / "out"
    squashfs = out / "filesystem.squashfs"
    root = workdir / "root"
    stamp = out / "stamp"
    fingerprint = live_fingerprint(ppr_spec)
    if squashfs.is_file() and (out / "vmlinuz").is_file() and stamp.is_file() and stamp.read_text() == fingerprint:
        LOG.info("live system already built in %s", workdir)
    else:
        ref = engine.pull(LIVE_IMAGE)
        name = engine.temp_name("dark-instux-live")
        # A private copy: relabelling on SELinux hosts must not touch the installed package.
        src = workdir / "src/dark_instux"
        if src.exists():
            shutil.rmtree(src)
        shutil.copytree(Path(dark_instux.__file__).parent, src, ignore=shutil.ignore_patterns("__pycache__"))
        engine.run_script(
            ref,
            BUILD_SCRIPT,
            [ppr_spec, *LIVE_PACKAGES],
            volumes=[(src, "/src/dark_instux", "ro,Z")],
            keep_as=name,
        )
        tar = workdir / "live.tar"
        engine.export_container(name, tar)
        if root.exists():
            shutil.rmtree(root)
        root.mkdir()
        runner.run(
            [
                "tar",
                "--numeric-owner",
                "--xattrs",
                "--xattrs-include=*",
                "-xpf",
                tar,
                "-C",
                root,
                "--exclude=dev/*",
                "--exclude=./dev/*",
                "--exclude=proc/*",
                "--exclude=sys/*",
            ]
        )
        tar.unlink()
        customize(root)
        out.mkdir(exist_ok=True)
        boot = root / "boot"
        shutil.copyfile(_newest(list(boot.glob("vmlinuz-*")), "kernel"), out / "vmlinuz")
        shutil.copyfile(_newest(list(boot.glob("initrd.img-*")), "initrd"), out / "initrd.img")
        efi = root / "usr/lib"
        shutil.copyfile(efi / "shim/shimx64.efi.signed", out / "shimx64.efi")
        shutil.copyfile(efi / "grub/x86_64-efi-signed/grubx64.efi.signed", out / "grubx64.efi")
        mm = efi / "shim/mmx64.efi.signed"
        if mm.is_file():
            shutil.copyfile(mm, out / "mmx64.efi")
        squashfs.unlink(missing_ok=True)
        runner.run(["mksquashfs", root, squashfs, "-comp", "zstd", "-noappend", "-quiet"])
        shutil.rmtree(root)
        stamp.write_text(fingerprint)
    mm = out / "mmx64.efi"
    return LiveFiles(
        vmlinuz=out / "vmlinuz",
        initrd=out / "initrd.img",
        squashfs=squashfs,
        shim=out / "shimx64.efi",
        grub=out / "grubx64.efi",
        mokmanager=mm if mm.is_file() else None,
    )


def stage_esp(esp: Path, live: LiveFiles, grub_cfg: str, build_id: str) -> None:
    """Lay out the ESP: removable-media shim path, GRUB config where signed GRUB looks."""
    boot = esp / "EFI/BOOT"
    boot.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(live.shim, boot / "BOOTX64.EFI")
    shutil.copyfile(live.grub, boot / "grubx64.efi")
    if live.mokmanager:
        shutil.copyfile(live.mokmanager, boot / "mmx64.efi")
    # Debian's signed GRUB reads $prefix (/EFI/debian) first, then its own directory.
    # boot/grub and boot/grub2: where BIOS GRUB looks, as installed by grub-install or grub2-install.
    for d in ("EFI/BOOT", "EFI/debian", "boot/grub", "boot/grub2"):
        (esp / d).mkdir(parents=True, exist_ok=True)
        (esp / d / "grub.cfg").write_text(grub_cfg)
    (esp / "live").mkdir(exist_ok=True)
    shutil.copyfile(live.vmlinuz, esp / "live/vmlinuz")
    shutil.copyfile(live.initrd, esp / "live/initrd.img")
    (esp / "dark-instux").mkdir(exist_ok=True)
    (esp / "dark-instux/build-id").write_text(build_id + "\n")
    os.sync()
