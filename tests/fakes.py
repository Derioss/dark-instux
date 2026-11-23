"""A fake live machine for installer tests: commands are recorded, side effects simulated."""

from __future__ import annotations

from pathlib import Path

from dark_instux.runner import FakeRunner, Result


def inner(argv: list[str]) -> list[str]:
    """The command inside `chroot ROOT /usr/bin/env -i K=V ... cmd`."""
    i = 4
    while i < len(argv) and "=" in argv[i] and not argv[i].startswith("/"):
        i += 1
    return argv[i:]


def make_rootfs(root: Path, family: str) -> None:
    for d in ("etc", "usr/share/zoneinfo/Europe", "var/lib", "boot/efi", "root", "home"):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "usr/share/zoneinfo/Europe/Paris").write_text("TZif")
    (root / ".dockerenv").write_text("")
    if family == "debian":
        (root / "etc/apt/sources.list.d").mkdir(parents=True)
        (root / "etc/apt/apt.conf.d").mkdir(parents=True)
        (root / "etc/apt/sources.list.d/debian.sources").write_text(
            "Types: deb\nURIs: http://deb.debian.org/debian\nSuites: trixie trixie-updates\nComponents: main\n"
        )
        (root / "usr/sbin").mkdir(parents=True)
        (root / "usr/sbin/update-initramfs").write_text("")
    else:
        (root / "etc/yum.repos.d").mkdir(parents=True)
        (root / "etc/yum.repos.d/almalinux-baseos.repo").write_text("[baseos]\n")


class FakeMachine(FakeRunner):
    """Simulates py_part_recipe, tar, findmnt and the chroot tools of one target."""

    def __init__(self, target: Path, family: str, efi_id: str, *, separate_boot=False, fail_on=None, label="Debian"):
        super().__init__()
        self.target = target
        self.family = family
        self.efi_id = efi_id
        self.users: set[str] = set()
        self.fail_on = fail_on
        self.separate_boot = separate_boot
        h = self.handlers
        h[("findmnt",)] = self.findmnt
        h[("mountpoint",)] = lambda a: Result(0 if (separate_boot and a[-1].endswith("/boot")) else 1)
        h[("tar",)] = self.tar
        h[("chroot",)] = self.chroot
        self.efi = {"0001": "UEFI USB Key", "0003": label}  # stale entry with our label
        self.efi_order = ["0001", "0003"]
        h[("efibootmgr",)] = self.efibootmgr
        h[("lsblk",)] = self.lsblk
        h[("mdadm",)] = ""

    def efibootmgr(self, argv):
        if "--delete-bootnum" in argv:
            num = argv[argv.index("--bootnum") + 1]
            self.efi.pop(num, None)
            self.efi_order.remove(num)
        elif "--create" in argv:
            num = f"{max(int(n, 16) for n in self.efi) + 1:04X}"
            self.efi[num] = argv[argv.index("--label") + 1]
            self.efi_order.insert(0, num)
        elif "--bootnext" in argv:
            self.bootnext = argv[argv.index("--bootnext") + 1]
        lines = [f"BootOrder: {','.join(self.efi_order)}"]
        lines += [f"Boot{n}* {label}\tHD(1,GPT)" for n, label in self.efi.items()]
        return "\n".join(lines) + "\n"

    def lsblk(self, argv):
        # Every target disk has a BIOS boot partition as its first partition.
        disk = argv[-1]
        if "PATH,PARTTYPE" in argv:
            return f"{disk}\n{disk}p1 21686148-6449-6e6f-744e-656564454649\n{disk}p2 c12a7328-f81f-11d2-ba4b-00a0c93ec93b\n"
        return ""

    def run(self, argv, **kw):
        argv = [str(a) for a in argv]
        if self.fail_on and any(self.fail_on in a for a in argv):
            self.calls.append(argv)
            return self._fail(argv, kw)
        if "py_part_recipe" in argv:
            return self.ppr(argv, kw)
        return super().run(argv, **kw)

    def _fail(self, argv, kw):
        from dark_instux.runner import CommandError

        if kw.get("check", True):
            raise CommandError(argv, 1, "simulated failure")
        return Result(1, "")

    def ppr(self, argv, kw) -> Result:
        self.calls.append(argv)
        cmd = argv[argv.index("py_part_recipe") + 1]
        if cmd == "apply":
            Path(argv[argv.index("--output") + 1]).write_text("version: 1\n")
        if cmd == "fstab":
            return Result(0, "UUID=root-uuid / ext4 defaults 0 1\nUUID=AAAA-BBBB /boot/efi vfat umask=0077 0 2")
        return Result(0, "")

    def findmnt(self, argv):
        if "--mountpoint" in argv:
            mp = argv[-1]
            if mp.endswith("/boot/efi"):
                return "AAAA-BBBB /dev/sda1"
            if mp.endswith("/boot"):
                return "boot-uuid /dev/sda2"
            return "root-uuid /dev/sda3"
        return ""

    def tar(self, argv):
        if "-C" in argv:
            make_rootfs(Path(argv[argv.index("-C") + 1]), self.family)
        return ""

    def chroot(self, argv):
        cmd = inner(argv)
        t = self.target
        if cmd[:2] == ["getent", "passwd"]:
            name = cmd[2]
            return Result(0, f"{name}:x:1000:1000::/home/{name}:/bin/bash") if name in self.users else Result(2)
        if cmd[0] == "useradd":
            self.users.add(cmd[-1])
        if cmd[0] == "grub-install":
            (t / f"boot/efi/EFI/{self.efi_id}").mkdir(parents=True, exist_ok=True)
            (t / f"boot/efi/EFI/{self.efi_id}/shimx64.efi").write_bytes(b"shim")
        if cmd[0] in ("apt-get", "dnf") and "install" in cmd:
            chrony = "/etc/chrony/chrony.conf" if self.family == "debian" else "/etc/chrony.conf"
            (t / chrony.lstrip("/")).parent.mkdir(parents=True, exist_ok=True)
            (t / chrony.lstrip("/")).write_text("pool 2.debian.pool.ntp.org iburst\nmakestep 1 3\n")
            if self.family == "redhat":
                efi = t / f"boot/efi/EFI/{self.efi_id}"
                efi.mkdir(parents=True, exist_ok=True)
                (efi / "shimx64.efi").write_bytes(b"shim")
        return Result(0, "")


def fake_sys(root: Path, esp: str = "sda1", raid_members: list[str] | None = None, uefi: bool = True) -> Path:
    """A /sys tree: firmware/efi (UEFI boot), sda with partitions, optionally an md array."""
    devices = root / "devices/pci0/block"
    block = root / "class/block"
    block.mkdir(parents=True)
    if uefi:
        (root / "firmware/efi").mkdir(parents=True)
    for disk, parts in (("sda", ["sda1", "sda2", "sda3"]), ("sdb", ["sdb1", "sdb2"])):
        for n, p in enumerate(parts, 1):
            d = devices / disk / p
            d.mkdir(parents=True)
            (d / "partition").write_text(f"{n}\n")
            (block / p).symlink_to(d)
    if raid_members:
        md = root / "devices/virtual/block/md10"
        (md / "md").mkdir(parents=True)
        (md / "slaves").mkdir()
        for m in raid_members:
            (md / "slaves" / m).symlink_to(block / m)
        (block / "md10").symlink_to(md)
    return root
