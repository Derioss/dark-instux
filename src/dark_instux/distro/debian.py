"""Debian family: Debian and Ubuntu (apt, initramfs-tools, systemd-networkd)."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

from dark_instux.config.host import HostConfig
from dark_instux.distro import network
from dark_instux.distro.base import (
    LOCAL_REPO_DIR,
    ORIG_REPOS_DIR,
    Backend,
    BootInfo,
    DistroSpec,
)
from dark_instux.errors import DarkInstuxError
from dark_instux.runner import ChrootRunner
from dark_instux.util import Target

APT_CONF = "/etc/apt/apt.conf.d/99dark-instux-install"
LOCAL_LIST = "/etc/apt/sources.list.d/dark-instux-local.list"
POLICY_RC = "/usr/sbin/policy-rc.d"
APT = [
    "apt-get",
    "-y",
    "-o",
    "Dpkg::Options::=--force-confdef",
    "-o",
    "Dpkg::Options::=--force-confold",
]

# Run in the distro container by the builder. Arguments: the packages.
# The installer later replays the same steps (dist-upgrade, then install) from
# the local repository, so the downloaded set is exactly what it needs.
RESOLVE_SCRIPT = r"""
set -eu
export DEBIAN_FRONTEND=noninteractive
POOL=/out/repo
mkdir -p "$POOL/partial"
dpkg-query -W -f '${Package}\n' | sort -u > /tmp/base-packages.txt
# Official images delete downloaded packages after each run; keep them.
rm -f /etc/apt/apt.conf.d/docker-clean
# Extra archive components (contrib, non-free-firmware...), when asked for.
if [ -n "${DARK_INSTUX_APT_COMPONENTS:-}" ]; then
  for f in /etc/apt/sources.list.d/*.sources; do
    [ -e "$f" ] && sed -i "s/^Components:.*/Components: $DARK_INSTUX_APT_COMPONENTS/" "$f"
  done
fi
apt-get update
RECOMMENDS="${DARK_INSTUX_RECOMMENDS:-false}"
APT="apt-get -y -o APT::Install-Recommends=$RECOMMENDS"
APT="$APT -o APT::Keep-Downloaded-Packages=true -o Dir::Cache::archives=$POOL"
$APT dist-upgrade
$APT install --download-only "$@"
# Boot loader for legacy BIOS: conflicts with the UEFI one, so a separate download pass.
if [ -n "${DARK_INSTUX_BIOS_PACKAGES:-}" ]; then
  $APT install --download-only $DARK_INSTUX_BIOS_PACKAGES
fi
rm -rf "$POOL/partial" "$POOL/lock"
# Index tools are installed last so they never end up in the downloaded set.
apt-get install -y --no-install-recommends apt-utils
cd "$POOL"
apt-ftparchive packages . > Packages
gzip -9c Packages > Packages.gz
apt-ftparchive -o APT::FTPArchive::Release::Origin=dark-instux release . > Release
{ cat /tmp/base-packages.txt; sed -n 's/^Package: //p' Packages; } | sort -u > /out/available-packages.txt
. /etc/os-release
printf '%s\n' "${VERSION_CODENAME:-}" > /out/codename
"""


NOEXEC_HOOK = "/etc/apt/apt.conf.d/50dark-instux-noexec"
_DPKG_EXEC_DIRS = ("/var", "/tmp", "/var/tmp")


def noexec_apt_hook(fstab: str) -> str:
    """dpkg runs package scripts from /var/lib/dpkg and helpers from /tmp: with
    hardened (ANSSI-style) noexec mounts, lift noexec while dpkg runs only."""
    dirs = []
    for line in fstab.splitlines():
        fields = line.split()
        if (
            len(fields) >= 4
            and not fields[0].startswith("#")
            and fields[1] in _DPKG_EXEC_DIRS
            and "noexec" in fields[3].split(",")
        ):
            dirs.append(fields[1])
    if not dirs:
        return ""
    pre = "".join(f' "mount -o remount,exec {d}";' for d in dirs)
    post = "".join(f' "mount -o remount,noexec {d} || true";' for d in dirs)
    return (
        "// Written by dark-instux: these file systems are mounted noexec (hardening);\n"
        "// dpkg needs to execute package scripts there while it runs.\n"
        f"DPkg::Pre-Invoke {{{pre} }};\n"
        f"DPkg::Post-Invoke {{{post} }};\n"
    )


class DebianFamily(Backend):
    netplan = False
    kernel_package = "linux-image-amd64"
    # Empty: let the kernel package pull the release's default (dracut on Ubuntu 26.04).
    initramfs_packages: tuple[str, ...] = ("initramfs-tools",)

    def baseline_packages(self) -> list[str]:
        """List the packages every installed system gets: kernel, init, network, SSH, storage tools and so on."""
        pkgs = [
            self.kernel_package,
            *self.initramfs_packages,
            "systemd-sysv",
            "systemd-resolved",
            "dbus",
            "udev",
            "kmod",
            "efibootmgr",
            "openssh-server",
            "chrony",
            "sudo",
            "locales",
            "tzdata",
            "console-setup",
            "keyboard-configuration",
            "ca-certificates",
            "mdadm",
            "lvm2",
            "dosfstools",
            "e2fsprogs",
            "xfsprogs",
            "iproute2",
            "zstd",
            "less",
        ]
        if self.netplan:
            pkgs.append("netplan.io")
        return pkgs

    def boot_packages(self, mode: str) -> list[str]:
        """List the bootloader packages for ``mode`` (``uefi`` or ``bios``)."""
        if mode == "bios":
            return ["grub-pc"]
        return ["grub-efi-amd64", "grub-efi-amd64-signed", "shim-signed"]

    def resolve_script(self) -> str:
        return RESOLVE_SCRIPT

    def prepare(self, t: Target, ch: ChrootRunner, boot: BootInfo) -> None:
        """Prepare the chroot before packages are installed.

        Prevents services from starting inside the chroot and preseeds the GRUB debconf questions, so
        that the packages neither prompt nor touch the firmware variables.

        Args:
            t: The target filesystem.
            ch: Runner executing commands inside the target chroot.
            boot: Boot mode and disks of the installed system.
        """
        super().prepare(t, ch, boot)
        # No service may start inside the chroot.
        t.write(POLICY_RC, "#!/bin/sh\nexit 101\n", 0o755)
        if boot.mode == "bios":
            # grub-pc asks where to install itself, now and on every later upgrade:
            # answer with stable names of the boot disks.
            devices = ", ".join(d.stable for d in boot.bios_disks)
            selections = (
                f"grub-pc grub-pc/install_devices multiselect {devices}\n"
                "grub-pc grub-pc/install_devices_empty boolean false\n"
            )
        else:
            # GRUB packages must not touch NVRAM by themselves; the installer does it.
            selections = (
                "grub-efi-amd64 grub2/update_nvram boolean false\n"
                "grub-efi-amd64 grub2/force_efi_extra_removable boolean true\n"
                "grub-efi-amd64-signed grub2/update_nvram boolean false\n"
            )
        ch.run(["debconf-set-selections"], input=selections)

    def setup_local_repo(self, t: Target, ch: ChrootRunner) -> None:
        """Replace the apt sources with the key's offline repository, keeping the originals aside.

        Args:
            t: The target filesystem.
            ch: Runner executing commands inside the target chroot.
        """
        orig = t.mkdir(ORIG_REPOS_DIR)
        for rel in ["/etc/apt/sources.list"] + [
            f"/etc/apt/sources.list.d/{p.name}" for p in sorted(t.path("/etc/apt/sources.list.d").glob("*"))
        ]:
            src = t.path(rel)
            if src.is_file():
                shutil.move(src, orig / src.name)
        t.write(LOCAL_LIST, f"deb [trusted=yes] file:{LOCAL_REPO_DIR} ./\n")
        t.write(APT_CONF, 'APT::Install-Recommends "false";\nAcquire::Languages "none";\n')

    def install_packages(self, t: Target, ch: ChrootRunner, packages: list[str], recommends: bool = False) -> None:
        """Upgrade the system and install the packages from the offline repository.

        Args:
            t: The target filesystem.
            ch: Runner executing commands inside the target chroot.
            packages: Packages to install.
            recommends: Install recommended packages too, as when the repository was resolved.
        """
        # Same Recommends policy as when the key's repository was resolved.
        apt = [*APT, "-o", f"APT::Install-Recommends={'true' if recommends else 'false'}"]
        ch.run(["apt-get", "update"])
        ch.run([*apt, "dist-upgrade"])
        ch.run([*apt, "install", *packages])

    def configure_locale(self, t: Target, ch: ChrootRunner, host: HostConfig) -> None:
        """Generate the configured locale and make it the default.

        Args:
            t: The target filesystem.
            ch: Runner executing commands inside the target chroot.
            host: The host configuration.
        """
        lang = host.locale.lang
        charset = lang.split(".", 1)[1] if "." in lang else "ISO-8859-1"
        t.write("/etc/locale.gen", f"{lang} {charset}\n")
        ch.run(["locale-gen"])
        t.write("/etc/default/locale", f"LANG={lang}\n")

    def configure_timezone(self, t: Target, ch: ChrootRunner, host: HostConfig) -> None:
        super().configure_timezone(t, ch, host)
        t.write("/etc/timezone", host.locale.timezone + "\n")

    def configure_keyboard(self, t: Target, ch: ChrootRunner, host: HostConfig) -> None:
        """Write the console keyboard layout from ``layout[:variant]``.

        Args:
            t: The target filesystem.
            ch: Runner executing commands inside the target chroot.
            host: The host configuration.
        """
        layout, _, variant = host.locale.keyboard.partition(":")
        t.write(
            "/etc/default/keyboard",
            f'XKBMODEL="pc105"\nXKBLAYOUT="{layout}"\nXKBVARIANT="{variant}"\nXKBOPTIONS=""\nBACKSPACE="guess"\n',
        )

    def network_packages(self, host: HostConfig) -> list[str]:
        return ["network-manager"] if host.network_backend == "networkmanager" else []

    def configure_network(self, t: Target, ch: ChrootRunner, host: HostConfig) -> None:
        """Configure networking with NetworkManager, or with systemd-networkd (through netplan if used).

        Args:
            t: The target filesystem.
            ch: Runner executing commands inside the target chroot.
            host: The host configuration; ``host.network_backend`` selects the backend.
        """
        t.symlink("/etc/resolv.conf", "../run/systemd/resolve/stub-resolv.conf")
        if host.network_backend == "networkmanager":
            # Desktops and laptops: NetworkManager (Wi-Fi, applet); it hands DNS to systemd-resolved.
            for path, content in network.networkmanager_files(host).items():
                t.write(path, content, 0o600 if path.endswith(".nmconnection") else 0o644)
            ch.run(["systemctl", "enable", "NetworkManager", "systemd-resolved"])
            ch.run(["systemctl", "disable", "systemd-networkd"], check=False)
            return
        files = network.networkd_files(host)
        if self.netplan:
            files = {k: v for k, v in files.items() if "resolved.conf.d" in k}
            t.write("/etc/netplan/50-dark_instux.yaml", network.netplan_yaml(host), 0o600)
        for path, content in files.items():
            t.write(path, content)
        ch.run(["systemctl", "enable", "systemd-networkd", "systemd-resolved"])

    def install_bootloader(self, t: Target, ch: ChrootRunner, boot: BootInfo) -> None:
        """Rebuild the initramfs and install GRUB for the boot mode.

        Legacy BIOS installs GRUB on each boot disk. UEFI installs the signed shim and GRUB in the ESP,
        without touching NVRAM, and checks that the shim is there.

        Args:
            t: The target filesystem.
            ch: Runner executing commands inside the target chroot.
            boot: Boot mode and disks of the installed system.

        Raises:
            DarkInstuxError: If the signed shim is missing after a UEFI install.
        """
        # The installer wrote mdadm.conf and fstab before the packages; rebuild with them.
        if t.exists("/usr/sbin/update-initramfs") or t.exists("/sbin/update-initramfs"):
            ch.run(["update-initramfs", "-u", "-k", "all"])
        else:
            ch.run(["dracut", "--force", "--regenerate-all"])
        if boot.mode == "bios":
            for disk in boot.bios_disks:
                ch.run(["grub-install", "--target=i386-pc", "--recheck", disk.path])
            ch.run(["update-grub"])
            return
        ch.run(
            [
                "grub-install",
                "--target=x86_64-efi",
                "--efi-directory=/boot/efi",
                f"--bootloader-id={self.spec.efi_id}",
                "--uefi-secure-boot",
                "--force-extra-removable",
                "--no-nvram",
                "--recheck",
            ]
        )
        ch.run(["update-grub"])
        shim = t.path(f"/boot/efi/EFI/{self.spec.efi_id}/shimx64.efi")
        if not shim.is_file():
            raise DarkInstuxError(f"grub-install did not install {shim}; Secure Boot would fail")

    def finalize_repos(
        self,
        t: Target,
        ch: ChrootRunner,
        host: HostConfig,
        config_root: Path,
        codename: str,
        components: tuple[str, ...] = (),
    ) -> None:
        """Put the apt sources in their final state after the install.

        Removes the offline repository, restores or drops the default sources (``keep_default_repos``),
        aligns their components with the key's, and adds the ``post_install`` repositories.

        Args:
            t: The target filesystem.
            ch: Runner executing commands inside the target chroot.
            host: The host configuration.
            config_root: Root of the CONFIG partition, where repository keys are.
            codename: Release codename, the default suite of added repositories.
            components: Archive components the key was built with.
        """
        t.remove(LOCAL_LIST)
        orig = t.path(ORIG_REPOS_DIR)
        for f in sorted(orig.glob("*")) if orig.is_dir() else []:
            if host.keep_default_repos:
                dest = "/etc/apt/sources.list" if f.name == "sources.list" else f"/etc/apt/sources.list.d/{f.name}"
                shutil.move(f, t.path(dest))
            else:
                f.unlink()
        if components and host.keep_default_repos:
            # Same archive components as the key (e.g. non-free-firmware), so the
            # firmware and packages installed from it keep getting updates.
            for src in sorted(t.path("/etc/apt/sources.list.d").glob("*.sources")):
                if src.name.startswith("dark-instux-"):
                    continue
                text = re.sub(r"(?m)^Components:.*$", "Components: " + " ".join(components), src.read_text())
                src.write_text(text)
        for repo in host.post_install_repos:
            name = self.repo_key_name(repo)
            lines = [
                "Types: deb",
                f"URIs: {repo.url}",
                "Suites: " + " ".join(repo.suites or (codename,)),
                "Components: " + " ".join(repo.components),
            ]
            if repo.key:
                key_path = f"/etc/apt/keyrings/dark-instux-{name}.asc"
                t.write(key_path, (config_root / repo.key).read_text())
                lines.append(f"Signed-By: {key_path}")
            t.write(f"/etc/apt/sources.list.d/dark-instux-{name}.sources", "\n".join(lines) + "\n")

    def cleanup(self, t: Target, ch: ChrootRunner) -> None:
        """Clean the package cache and remove the temporary apt settings and package lists.

        Args:
            t: The target filesystem.
            ch: Runner executing commands inside the target chroot.
        """
        ch.run(["apt-get", "clean"], check=False)
        hook = noexec_apt_hook(t.read("/etc/fstab") if t.exists("/etc/fstab") else "")
        if hook:
            t.write(NOEXEC_HOOK, hook)
        for p in (POLICY_RC, APT_CONF, LOCAL_LIST):
            t.remove(p)
        lists = t.path("/var/lib/apt/lists")
        for f in lists.glob("*") if lists.is_dir() else []:
            if f.is_file() and f.name != "lock":
                f.unlink()


class Debian(DebianFamily):
    spec = DistroSpec(
        name="debian",
        pretty="Debian",
        family="debian",
        default_release="trixie",
        efi_id="debian",
        image_repo="docker.io/library/debian",
        release_aliases={"12": "bookworm", "13": "trixie", "14": "forky", "stable": "trixie"},
    )


class Ubuntu(DebianFamily):
    netplan = True
    kernel_package = "linux-generic"
    initramfs_packages = ()
    spec = DistroSpec(
        name="ubuntu",
        pretty="Ubuntu",
        family="debian",
        default_release="26.04",
        efi_id="ubuntu",
        image_repo="docker.io/library/ubuntu",
        release_aliases={"noble": "24.04", "resolute": "26.04", "lts": "26.04"},
    )

    def configure_locale(self, t: Target, ch: ChrootRunner, host: HostConfig) -> None:
        ch.run(["locale-gen", host.locale.lang])
        t.write("/etc/default/locale", f"LANG={host.locale.lang}\n")
