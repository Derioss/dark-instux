"""Red Hat family: AlmaLinux and Fedora (dnf, dracut, BLS, NetworkManager, SELinux)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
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

LOCAL_REPO_FILE = "/etc/yum.repos.d/dark-instux-local.repo"
DNF = ["dnf", "-y", "--setopt=install_weak_deps=False"]
SELINUX_FILE_CONTEXTS = "/etc/selinux/targeted/contexts/files/file_contexts"
# Files that must carry a label once the target is relabeled (one per mounted filesystem).
SELINUX_PROBES = ("/etc/passwd", "/usr/bin/bash", "/var", "/var/log", "/boot", "/home")
# Not labeled by setfiles: the ESP is FAT (no xattrs), the others are pseudo filesystems.
SELINUX_SKIP = ("/boot/efi", "/proc", "/sys", "/dev", "/run")

CONTAINER_MASKED_UNITS = (
    "systemd-remount-fs.service",
    "systemd-logind.service",
    "getty.target",
    "console-getty.service",
    "dev-hugepages.mount",
    "sys-fs-fuse-connections.mount",
)

# Run in the distro container by the builder. Arguments: the packages.
RESOLVE_SCRIPT = r"""
set -eu
POOL=/out/repo
mkdir -p "$POOL"
rpm -qa --qf '%{NAME}\n' | sort -u > /tmp/base-packages.txt
if [ "${DARK_INSTUX_RECOMMENDS:-false}" = true ]; then WEAK=True; else WEAK=False; fi
# keepcache: without it, dnf 4.20+ deletes the --destdir downloads after the next real transaction.
DNF="dnf -y --setopt=install_weak_deps=$WEAK --setopt=keepcache=True"
$DNF upgrade --downloadonly --destdir="$POOL"
$DNF upgrade
$DNF install --downloadonly --destdir="$POOL" "$@"
if [ -n "${DARK_INSTUX_BIOS_PACKAGES:-}" ]; then
  $DNF install --downloadonly --destdir="$POOL" $DARK_INSTUX_BIOS_PACKAGES
fi
# Index tools are installed last so they never end up in the downloaded set.
$DNF install createrepo_c
if ! find "$POOL" -name '*.rpm' | grep -q .; then echo "no package was downloaded to $POOL" >&2; exit 1; fi
createrepo_c --quiet "$POOL"
{ cat /tmp/base-packages.txt; find "$POOL" -name '*.rpm' -exec rpm -qp --nosignature --qf '%{NAME}\n' {} +; } \
  | sort -u > /out/available-packages.txt
. /etc/os-release
printf '%s\n' "${VERSION_ID:-}" > /out/codename
"""


def distro_gpg_keys(repo_text: str) -> list[str]:
    """Local (file://) gpgkey URLs of the enabled sections of a .repo file."""
    keys: list[str] = []
    enabled = True
    section_keys: list[str] = []
    for line in [*repo_text.splitlines(), "[end]"]:
        s = line.strip()
        if s.startswith("["):
            if enabled:
                keys += section_keys
            enabled, section_keys = True, []
        elif re.match(r"^enabled\s*=\s*0", s):
            enabled = False
        elif s.startswith("gpgkey"):
            section_keys += [k for k in re.split(r"[\s,]+", s.split("=", 1)[1]) if k.startswith("file://")]
    return keys


# Console keymaps whose name differs from the xkb layout.
KEYMAP_FROM_XKB = {"gb": "uk", "latam": "la-latin1"}


class RedHatFamily(Backend):
    sudo_group = "wheel"
    ssh_service = "sshd"
    chrony_conf = "/etc/chrony.conf"
    chrony_service = "chronyd"
    ca_anchor_dir = "/etc/pki/ca-trust/source/anchors"
    ca_update = ("update-ca-trust", "extract")
    mdadm_conf = "/etc/mdadm.conf"

    def baseline_packages(self) -> list[str]:
        """List the packages every installed system gets: kernel, init, network, SSH, storage tools and so on."""
        return [
            # boot and kernel
            "kernel",
            "dracut",
            "linux-firmware",
            "microcode_ctl",
            "systemd",
            "grub2-tools",
            "grubby",
            "efibootmgr",
            # storage
            "mdadm",
            "lvm2",
            "dosfstools",
            "e2fsprogs",
            "xfsprogs",
            "parted",
            # network and remote access
            "NetworkManager",
            "NetworkManager-tui",
            "firewalld",
            "iproute",
            "iproute-tc",
            "iputils",
            "openssh-server",
            "openssh-clients",
            "chrony",
            # security and logging
            "selinux-policy-targeted",
            "policycoreutils",
            "audit",
            "rpm-plugin-audit",
            "rsyslog",
            "logrotate",
            "cronie",
            "sudo",
            "shadow-utils",
            "ca-certificates",
            # base system and tools
            "util-linux",
            "procps-ng",
            "hostname",
            "glibc-all-langpacks",
            "tzdata",
            "kbd",
            "ncurses",
            "less",
            "man-db",
            "vim-minimal",
            "rootfiles",
            "dnf",
        ]

    def boot_packages(self, mode: str) -> list[str]:
        """List the bootloader packages for ``mode`` (``uefi`` or ``bios``)."""
        if mode == "bios":
            return ["grub2-pc", "grub2-pc-modules"]
        return ["grub2-efi-x64", "shim-x64"]

    def resolve_script(self) -> str:
        return RESOLVE_SCRIPT

    def prepare(self, t: Target, ch: ChrootRunner, boot: BootInfo) -> None:
        """Write the kernel command line and the GRUB defaults used when the kernel package is installed.

        Args:
            t: The target filesystem.
            ch: Runner executing commands inside the target chroot.
            boot: Boot mode, root UUID and kernel arguments of the installed system.
        """
        super().prepare(t, ch, boot)
        for unit in CONTAINER_MASKED_UNITS:
            link = t.path(f"/etc/systemd/system/{unit}")
            if link.is_symlink() and os.readlink(link) == "/dev/null":
                link.unlink()
        # kernel-install reads these when the kernel package is installed.
        cmdline = " ".join([f"root=UUID={boot.root_uuid}", *boot.kernel_args])
        t.write("/etc/kernel/cmdline", cmdline + "\n")
        t.write(
            "/etc/default/grub",
            "GRUB_TIMEOUT=5\n"
            "GRUB_DISTRIBUTOR=\"$(sed 's, release .*$,,g' /etc/system-release)\"\n"
            "GRUB_DEFAULT=saved\nGRUB_DISABLE_SUBMENU=true\n"
            'GRUB_TERMINAL_OUTPUT="console"\n'
            f'GRUB_CMDLINE_LINUX="{" ".join(boot.kernel_args)}"\n'
            'GRUB_DISABLE_RECOVERY="true"\nGRUB_ENABLE_BLSCFG=true\n',
        )

    def setup_local_repo(self, t: Target, ch: ChrootRunner) -> None:
        """Replace the dnf repositories with the offline one, keeping the originals aside.

        The packages keep being checked against the distribution's GPG keys.

        Args:
            t: The target filesystem.
            ch: Runner executing commands inside the target chroot.
        """
        orig = t.mkdir(ORIG_REPOS_DIR)
        keys: list[str] = []
        for f in sorted(t.path("/etc/yum.repos.d").glob("*.repo")):
            keys += distro_gpg_keys(f.read_text())
            shutil.move(f, orig / f.name)
        keys = list(dict.fromkeys(keys))
        # The packages are the distribution's own, signed with its keys: keep checking them
        # (Fedora 45 enforces RPM signatures). The repository metadata is covered by the manifest.
        check = f"gpgcheck=1\ngpgkey={' '.join(keys)}\n" if keys else "gpgcheck=0\n"
        t.write(
            LOCAL_REPO_FILE,
            "[dark-instux-local]\nname=dark-instux local repository\n"
            f"baseurl=file://{LOCAL_REPO_DIR}\nenabled=1\nrepo_gpgcheck=0\n{check}metadata_expire=never\n",
        )

    def install_packages(self, t: Target, ch: ChrootRunner, packages: list[str], recommends: bool = False) -> None:
        """Upgrade the system and install the packages from the offline repository.

        Also imports the LVM devices, which recent releases only activate if listed.

        Args:
            t: The target filesystem.
            ch: Runner executing commands inside the target chroot.
            packages: Packages to install.
            recommends: Install weak dependencies too, as when the repository was resolved.
        """
        dnf = ["dnf", "-y", f"--setopt=install_weak_deps={'True' if recommends else 'False'}"]
        ch.run([*dnf, "upgrade"])
        ch.run([*dnf, "install", *packages])
        # LVM on EL 9+ only activates the devices listed in its devices file.
        if t.exists("/etc/lvm/lvm.conf"):
            ch.run(["vgimportdevices", "--all"], check=False)

    def configure_locale(self, t: Target, ch: ChrootRunner, host: HostConfig) -> None:
        t.write("/etc/locale.conf", f"LANG={host.locale.lang}\n")

    def configure_keyboard(self, t: Target, ch: ChrootRunner, host: HostConfig) -> None:
        """Write the console keymap and the X11 keyboard layout from ``layout[:variant]``.

        Args:
            t: The target filesystem.
            ch: Runner executing commands inside the target chroot.
            host: The host configuration.
        """
        layout, _, variant = host.locale.keyboard.partition(":")
        keymap = KEYMAP_FROM_XKB.get(layout, layout) + (f"-{variant}" if variant else "")
        t.write("/etc/vconsole.conf", f"KEYMAP={keymap}\nFONT=eurlatgr\n")
        opts = [f'    Option "XkbLayout" "{layout}"']
        if variant:
            opts.append(f'    Option "XkbVariant" "{variant}"')
        t.write(
            "/etc/X11/xorg.conf.d/00-keyboard.conf",
            'Section "InputClass"\n    Identifier "system-keyboard"\n'
            '    MatchIsKeyboard "on"\n' + "\n".join(opts) + "\nEndSection\n",
        )

    def configure_network(self, t: Target, ch: ChrootRunner, host: HostConfig) -> None:
        """Write the NetworkManager connections and enable it.

        Args:
            t: The target filesystem.
            ch: Runner executing commands inside the target chroot.
            host: The host configuration.
        """
        for path, content in network.networkmanager_files(host).items():
            mode = 0o600 if path.endswith(".nmconnection") else 0o644
            t.write(path, content, mode)
        ch.run(["systemctl", "enable", "NetworkManager"])

    def enable_services(self, t: Target, ch: ChrootRunner, host: HostConfig) -> None:
        """Enable core system services in the target chroot.
        ?
            Args:
                t: The target filesystem.
                ch: Runner executing commands inside the target chroot.
                host: The host configuration.
        """
        ch.run(["systemctl", "enable", "firewalld", "rsyslog", "crond"])

    def install_bootloader(self, t: Target, ch: ChrootRunner, boot: BootInfo) -> None:
        """Rebuild the initramfs and install GRUB for the boot mode.

        Legacy BIOS installs GRUB on each boot disk. UEFI makes sure shim and GRUB are in the ESP, adds
        the fallback loader and a stub ``grub.cfg`` pointing to ``/boot``. The SELinux labels are set
        later, by ``finalize_security``, once nothing else writes to the target.

        Args:
            t: The target filesystem.
            ch: Runner executing commands inside the target chroot.
            boot: Boot mode, disks and boot filesystem of the installed system.

        Raises:
            DarkInstuxError: If the signed shim is missing after a UEFI install.
        """
        if boot.mode == "bios":
            ch.run(["dracut", "--force", "--regenerate-all"])
            for disk in boot.bios_disks:
                ch.run(["grub2-install", "--target=i386-pc", "--recheck", disk.path])
            ch.run(["grub2-mkconfig", "-o", "/boot/grub2/grub.cfg"])
            return
        efi = f"/boot/efi/EFI/{self.spec.efi_id}"
        if not t.path(f"{efi}/shimx64.efi").is_file():
            # shim/grub write the ESP when installed; reinstall now that it is mounted.
            ch.run([*DNF, "reinstall", "shim-x64", "grub2-efi-x64"])
        if not t.path(f"{efi}/shimx64.efi").is_file():
            raise DarkInstuxError(f"{efi}/shimx64.efi is missing; Secure Boot would fail")
        fallback = t.path("/boot/efi/EFI/BOOT/BOOTX64.EFI")
        if not fallback.is_file():
            fallback.parent.mkdir(parents=True, exist_ok=True)
            fallback.write_bytes(t.path(f"{efi}/shimx64.efi").read_bytes())
        ch.run(["dracut", "--force", "--regenerate-all"])
        ch.run(["grub2-mkconfig", "-o", "/boot/grub2/grub.cfg"])
        prefix = "/grub2" if boot.boot_is_separate else "/boot/grub2"
        t.write(
            f"{efi}/grub.cfg",
            "# Written by dark-instux: load the real configuration from /boot\n"
            "insmod part_gpt\ninsmod lvm\ninsmod mdraid1x\n"
            f"search --no-floppy --fs-uuid --set=dev {boot.boot_uuid}\n"
            f"set prefix=($dev){prefix}\nexport $prefix\nconfigfile $prefix/grub.cfg\n",
        )

    def finalize_repos(
        self,
        t: Target,
        ch: ChrootRunner,
        host: HostConfig,
        config_root: Path,
        codename: str,
        components: tuple[str, ...] = (),
    ) -> None:
        """Put the dnf repositories in their final state after the install.

        Removes the offline repository, restores or drops the default ones (``keep_default_repos``), and
        adds the ``post_install`` repositories.

        Args:
            t: The target filesystem.
            ch: Runner executing commands inside the target chroot.
            host: The host configuration.
            config_root: Root of the CONFIG partition, where repository keys are.
            codename: Release codename (unused here).
            components: Archive components (unused here).
        """
        t.remove(LOCAL_REPO_FILE)
        orig = t.path(ORIG_REPOS_DIR)
        for f in sorted(orig.glob("*.repo")) if orig.is_dir() else []:
            if host.keep_default_repos:
                shutil.move(f, t.path(f"/etc/yum.repos.d/{f.name}"))
            else:
                f.unlink()
        for repo in host.post_install_repos:
            name = self.repo_key_name(repo)
            lines = [f"[{name}]", f"name={repo.name}", f"baseurl={repo.url}", "enabled=1"]
            if repo.key:
                if re.match(r"^(https?|file)://", repo.key):
                    key_url = repo.key
                else:
                    key_path = f"/etc/pki/rpm-gpg/RPM-GPG-KEY-dark-instux-{name}"
                    t.write(key_path, (config_root / repo.key).read_text())
                    key_url = f"file://{key_path}"
                lines += ["gpgcheck=1", f"gpgkey={key_url}"]
            else:
                lines.append("gpgcheck=0")
            t.write(f"/etc/yum.repos.d/dark-instux-{name}.repo", "\n".join(lines) + "\n")

    def cleanup(self, t: Target, ch: ChrootRunner) -> None:
        ch.run(["dnf", "clean", "all"], check=False)
        t.remove(LOCAL_REPO_FILE)

    def finalize_security(self, t: Target, ch: ChrootRunner) -> None:
        """Set the SELinux labels of the whole target, then check that they are there.

        rpm cannot label files from a chroot when the machine runs without SELinux, so the first boot
        under enforcing SELinux would find no label at all. ``setfiles -r`` run from outside the chroot
        labels the tree from the target's own policy. It must run after every write to the target and
        with all its volumes mounted.

        ``setfiles`` does not cross filesystem boundaries, so each mount point under the target is
        discovered with ``findmnt`` and labelled separately. Pseudo-filesystems and the ESP (FAT, no
        xattrs) are skipped. A ``/.autorelabel`` marker is also touched so that dracut runs a full
        relabel on the first boot as a safety net, in the context of the running SELinux kernel.

        Args:
            t: The target filesystem, with all its volumes mounted.
            ch: Runner executing commands inside the target chroot (unused).

        Raises:
            DarkInstuxError: If setfiles or the policy is missing, setfiles fails, or files stay unlabeled.
        """
        if shutil.which("setfiles") is None:
            raise DarkInstuxError("setfiles is missing on this system (needed to label the SELinux target)")
        root = t.path("/")
        contexts = t.path(SELINUX_FILE_CONTEXTS)
        if not contexts.is_file():
            raise DarkInstuxError(f"{SELINUX_FILE_CONTEXTS} is missing: selinux-policy-targeted is not installed")
        mounts = subprocess.run(
            ["findmnt", "--submounts", "--noheadings", "--raw", "--output", "TARGET", "--mountpoint", str(root)],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.split()
        skips = [str(t.path(s)) for s in SELINUX_SKIP]
        # setfiles does not cross filesystem boundaries: label each mount on its own.
        for mount in dict.fromkeys([str(root), *mounts]):
            if any(mount == s or mount.startswith(s + "/") for s in skips):
                continue
            cmd = ["setfiles", "-F", "-r", str(root)]
            for s in skips:
                cmd += ["-e", s]
            cmd += [str(contexts), mount]
            done = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if done.returncode != 0:
                raise DarkInstuxError(f"setfiles failed on {mount} ({done.returncode}): {done.stderr.strip()[-500:]}")
                # Safety net: dracut runs fixfiles on first boot in the running kernel's SELinux context.
        autorelabel = t.path("/.autorelabel")
        autorelabel.write_text("")
        autorelabel.chmod(0o644)
        still_masked = [u for u in CONTAINER_MASKED_UNITS if t.path(f"/etc/systemd/system/{u}").is_symlink()]
        still_masked = [
            u
            for u in CONTAINER_MASKED_UNITS
            if t.path(f"/etc/systemd/system/{u}").is_symlink()
            and os.readlink(t.path(f"/etc/systemd/system/{u}")) == "/dev/null"
        ]
        if still_masked:
            raise DarkInstuxError(f"units still masked by the container image: {', '.join(still_masked)}")

        unlabeled = []
        for probe in SELINUX_PROBES:
            try:
                os.getxattr(t.path(probe), "security.selinux")
            except OSError:
                unlabeled.append(probe)
        if unlabeled:
            raise DarkInstuxError(
                f"the SELinux relabel left these paths without a label: {', '.join(unlabeled)}; "
                "the first boot would fail under enforcing SELinux"
            )


class AlmaLinux(RedHatFamily):
    spec = DistroSpec(
        name="almalinux",
        pretty="AlmaLinux",
        family="redhat",
        default_release="10",
        efi_id="almalinux",
        image_repo="docker.io/library/almalinux",
    )


class Fedora(RedHatFamily):
    spec = DistroSpec(
        name="fedora",
        pretty="Fedora",
        family="redhat",
        default_release="45",
        efi_id="fedora",
        image_repo="registry.fedoraproject.org/fedora",
    )
