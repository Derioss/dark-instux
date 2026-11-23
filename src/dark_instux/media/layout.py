"""Layout of the USB key: partitions, identifiers, GRUB menu and kernel command line.

Every partition gets identifiers generated per build, so the live system and
GRUB find *this* key's partitions even when the target machine has disks with
the same labels.
"""

from __future__ import annotations

import secrets
import uuid
from dataclasses import dataclass, field

ESP_TYPE = "C12A7328-F81F-11D2-BA4B-00A0C93EC93B"
MSDATA_TYPE = "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7"
LINUX_TYPE = "0FC63DAF-8483-4772-8E79-3D69D8477DE4"
BIOS_BOOT_TYPE = "21686148-6449-6E6F-744E-656564454649"  # GPT "BIOS boot" (bios_grub)

ESP_LABEL = "DINSTUX_ESP"
CONFIG_LABEL = "CONFIG"
PAYLOAD_LABEL = "DINSTUX_PAY"
BIOS_LABEL = "DINSTUX_BIOS"

MIB = 1024 * 1024
DONE_MARKER = "dark-instux/DONE"  # on the CONFIG partition


def _volid() -> str:
    return secrets.token_hex(4).upper()


@dataclass(frozen=True)
class KeyLayout:
    build_id: str
    title: str = "dark-instux"
    esp_mib: int = 512
    config_mib: int = 128
    payload_mib: int | None = None  # None: the rest of the device
    bios: bool = True  # also bootable by a legacy BIOS (partition 4, GRUB i386-pc)
    bios_partuuid: str = field(default_factory=lambda: str(uuid.uuid4()))
    esp_partuuid: str = field(default_factory=lambda: str(uuid.uuid4()))
    config_partuuid: str = field(default_factory=lambda: str(uuid.uuid4()))
    payload_partuuid: str = field(default_factory=lambda: str(uuid.uuid4()))
    esp_volid: str = field(default_factory=_volid)  # FAT serial, 8 hex digits
    config_volid: str = field(default_factory=_volid)
    payload_fsuuid: str = field(default_factory=lambda: str(uuid.uuid4()))

    @staticmethod
    def fat_uuid(volid: str) -> str:
        """How blkid and GRUB print a FAT serial: XXXX-XXXX."""
        return f"{volid[:4]}-{volid[4:]}"

    def image_bytes(self) -> int:
        """Return the size of a disk image holding the whole key.

        Returns:
            The size in bytes: the three 1 MiB gaps (start, BIOS boot, backup GPT) plus the partitions.

        Raises:
            ValueError: If the payload size is not fixed.
        """
        if self.payload_mib is None:
            raise ValueError("an image needs a fixed payload size")
        # 1 MiB before the first partition, 1 MiB for the BIOS boot partition,
        # 1 MiB for the backup GPT.
        return (3 + self.esp_mib + self.config_mib + self.payload_mib) * MIB

    def min_device_bytes(self, payload_bytes: int) -> int:
        return (3 + self.esp_mib + self.config_mib) * MIB + payload_bytes

    def sfdisk_script(self) -> str:
        """GPT layout. Partitions 1-3 keep their numbers with or without BIOS support:
        the 1 MiB BIOS boot partition is number 4, placed first on the disk."""
        esp = 2
        config = esp + self.esp_mib
        payload = config + self.config_mib
        payload_size = f"size={self.payload_mib}MiB, " if self.payload_mib else ""
        lines = [
            "label: gpt",
            "first-lba: 2048",
            f'start={esp}MiB, size={self.esp_mib}MiB, type={ESP_TYPE}, uuid={self.esp_partuuid}, name="{ESP_LABEL}"',
            f"start={config}MiB, size={self.config_mib}MiB, type={MSDATA_TYPE}, "
            f'uuid={self.config_partuuid}, name="{CONFIG_LABEL}"',
            f"start={payload}MiB, {payload_size}type={LINUX_TYPE}, "
            f'uuid={self.payload_partuuid}, name="{PAYLOAD_LABEL}"',
        ]
        if self.bios:
            lines.append(
                f'start=1MiB, size=1MiB, type={BIOS_BOOT_TYPE}, uuid={self.bios_partuuid}, name="{BIOS_LABEL}"'
            )
        return "\n".join(lines) + "\n"

    def kernel_cmdline(self, *, shell: bool = False) -> str:
        """Build the kernel command line of the live system.

        Args:
            shell: Add ``dark_instux.mode=shell`` so that the installer does nothing.

        Returns:
            The command line, which carries the build id and the partition UUIDs.
        """
        args = [
            "boot=live",
            f"live-media=/dev/disk/by-partuuid/{self.payload_partuuid}",
            "live-media-path=/live",
            "nopersistence",
            f"dark_instux.build={self.build_id}",
            f"dark_instux.config={self.config_partuuid}",
            f"dark_instux.payload={self.payload_partuuid}",
            "systemd.show_status=1",
        ]
        if shell:
            args.append("dark_instux.mode=shell")
        return " ".join(args)

    def grub_cfg(self) -> str:
        """Render the ``grub.cfg`` of the key.

        It refuses to install again a host that already has the DONE marker (UEFI hands control back
        to the firmware, legacy BIOS asks to remove the key) and offers the unattended install and a
        live shell.

        Returns:
            The text of the file.
        """
        cfg = self.fat_uuid(self.config_volid)
        esp = self.fat_uuid(self.esp_volid)
        return f"""\
# dark-instux key {self.build_id}
set timeout=5
set default=0

# Reinstall guard: once a host is installed the installer writes {DONE_MARKER}
# on the CONFIG partition. Booting the key again then
# - UEFI: hands control back to the firmware, which starts the next boot
#   entry (the installed system);
# - legacy BIOS: asks to remove the key and restarts (a BIOS has no reliable
#   "next entry").
# Delete that file to install again.
search --no-floppy --fs-uuid --set=dark_instux_cfg {cfg}
if [ -n "$dark_instux_cfg" ]; then
  if [ -e ($dark_instux_cfg)/{DONE_MARKER} ]; then
    echo "dark-instux: this host is already installed ({DONE_MARKER} exists)."
    if [ "$grub_platform" = "efi" ]; then
      echo "dark-instux: returning to the firmware."
      exit
    fi
    echo ""
    echo "    Remove the USB key, then press Enter to restart the machine."
    echo ""
    read
    reboot
  fi
fi

search --no-floppy --fs-uuid --set=root {esp}

menuentry "{self.title}: unattended install" {{
  linux /live/vmlinuz {self.kernel_cmdline()}
  initrd /live/initrd.img
}}

menuentry "{self.title}: live shell only (no install)" {{
  linux /live/vmlinuz {self.kernel_cmdline(shell=True)}
  initrd /live/initrd.img
}}
"""


@dataclass(frozen=True)
class BootArgs:
    """The dark_instux.* parameters read back from /proc/cmdline by the installer."""

    build_id: str
    config_partuuid: str
    payload_partuuid: str
    mode: str = "install"

    @classmethod
    def parse(cls, cmdline: str) -> BootArgs | None:
        """Read the ``dark_instux.*`` parameters from a kernel command line.

        Args:
            cmdline: Content of ``/proc/cmdline``.

        Returns:
            The parameters, or ``None`` if the build, config or payload parameter is missing.
        """
        values = {}
        for word in cmdline.split():
            key, sep, value = word.partition("=")
            if sep and key.startswith("dark_instux."):
                values[key[len("dark_instux.") :]] = value
        if not {"build", "config", "payload"} <= values.keys():
            return None
        return cls(values["build"], values["config"], values["payload"], values.get("mode", "install"))
