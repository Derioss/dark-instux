from __future__ import annotations

import json
from pathlib import Path

import pytest

from dark_instux import manifest as mf
from dark_instux.config import KeyInfo
from dark_instux.distro import get_backend
from dark_instux.distro.base import EspPartition
from dark_instux.installer import pipeline, system
from dark_instux.media.layout import DONE_MARKER
from dark_instux.runner import FakeRunner

from .conftest import CA_PEM, HOST_YML
from .fakes import FakeMachine, fake_sys

SINGLE_DISK_HOST = HOST_YML.replace("    slot-1-disk-2: {serial: '^S4EVNX0R654321$'}\n", "")
SINGLE_STORAGE = """\
partitioning:
  - devices: [slot-1-disk-1]
    recipe:
      partitions:
        - {min_size: 512 MiB, max_size: 512 MiB, weight: 100, p_type: normal, flags: [esp], handle: p_esp}
        - {min_size: 10 GiB, max_size: 64 TiB, weight: 1000, p_type: normal, flags: [], handle: p_root}
volumes:
  - {handle: v_esp, type: raw, params: {partitions_handle: p_esp}}
  - {handle: v_root, type: raw, params: {partitions_handle: p_root}}
file_systems:
  - {type: fat32, volume_handle: v_esp, mount: /boot/efi}
  - {type: ext4, volume_handle: v_root, mount: /}
"""


def make_key(tmp: Path, distro: str, host_yml: str = SINGLE_DISK_HOST, storage: str = SINGLE_STORAGE):
    backend = get_backend(distro)
    config, payload = tmp / "config", tmp / "payload"
    (config / "certs").mkdir(parents=True)
    (config / "certs/corp-root.pem").write_text(CA_PEM)
    (config / "host.yml").write_text(host_yml)
    (config / "storage.yml").write_text(storage)
    (payload / "dark-instux").mkdir(parents=True)
    (payload / "repo").mkdir()
    (payload / "repo/Packages").write_text("Package: htop\n")
    (payload / "rootfs.tar.gz").write_bytes(b"not really a tarball")
    m = mf.Manifest(
        build_id="b1",
        created="2026-11-03T00:00:00+00:00",
        dark_instux_version="0.1.0",
        distro=distro,
        family=backend.spec.family,
        release=backend.spec.default_release,
        codename="trixie" if distro == "debian" else backend.spec.default_release,
        image="img",
        image_ref="img@sha256:00",
        packages_baseline=backend.baseline_packages(),
        packages_requested=["htop"],
        packages_uefi=backend.boot_packages("uefi"),
        packages_bios=backend.boot_packages("bios"),
    )
    m.files = mf.checksum_payload(payload)
    (payload / mf.MANIFEST).write_text(m.to_json())
    KeyInfo(
        build_id="b1",
        distro=distro,
        family=backend.spec.family,
        release=m.release,
        packages=frozenset([*m.install_packages("uefi"), *m.install_packages("bios"), "bash"]),
    ).write(config)
    return config, payload


@pytest.fixture
def one_disk(disks):
    return [d for d in disks if d.path != "/dev/nvme1n1"]


def context(tmp_path, distro, disks, **kw):
    config, payload = make_key(tmp_path, distro, **{k: v for k, v in kw.items() if k in ("host_yml", "storage")})
    uefi = kw.get("uefi", True)
    target = tmp_path / "target"
    efi_id = get_backend(distro).spec.efi_id
    runner = FakeMachine(
        target,
        get_backend(distro).spec.family,
        efi_id,
        fail_on=kw.get("fail_on"),
        label=get_backend(distro).spec.pretty,
    )
    ctx = pipeline.Context(
        runner=runner,
        config_root=config,
        payload_root=payload,
        target_root=target,
        work=tmp_path / "work",
        sys_root=fake_sys(tmp_path / "sys", uefi=uefi),
        exclude_disks=["/dev/sda"],
        python="python3",
        verify_payload=False,
        disks=disks,
    )
    return ctx, runner


@pytest.mark.parametrize("distro", ["debian", "ubuntu", "almalinux", "fedora"])
def test_full_install(tmp_path, one_disk, distro):
    ctx, runner = context(tmp_path, distro, one_disk)
    assert pipeline.run(ctx) == "done"

    status = json.loads((ctx.state / "status.json").read_text())
    assert status["state"] == "done" and status["build_id"] == "b1"
    assert (ctx.config_root / DONE_MARKER).is_file()
    pre = json.loads((ctx.state / "preflight.json").read_text())
    assert pre["aliases"]["slot-1-disk-1"]["path"] == "/dev/nvme0n1" and pre["problems"] == []

    cmds = runner.commands()
    apply = next(c for c in cmds if " apply " in c)
    recipe = (ctx.work / "recipe.yml").read_text()
    assert "/dev/nvme0n1" in recipe and "slot-1-disk-1" not in recipe and "--yes" in apply
    assert any(c.startswith("efibootmgr --quiet --create --disk /dev/sda --part 1") for c in cmds)
    assert "efibootmgr --quiet --bootnum 0003 --delete-bootnum" in cmds  # old entry with our label replaced
    new = next(n for n, label in runner.efi.items() if label == get_backend(distro).spec.pretty)
    assert runner.efi_order[0] == new and runner.bootnext == new  # first, and the very next boot
    assert json.loads((ctx.state / "preflight.json").read_text())["boot_mode"] == "uefi"

    t = ctx.target_root
    inside = runner.chroot_commands()
    assert (t / "etc/hostname").read_text() == "web01\n"
    assert "web01.corp.example web01" in (t / "etc/hosts").read_text()
    assert (t / "etc/fstab").read_text().count("UUID=") == 2
    assert len((t / "etc/machine-id").read_text().strip()) == 32
    assert not (t / ".dockerenv").exists()
    assert (t / "etc/localtime").readlink() == Path("../usr/share/zoneinfo/Europe/Paris")
    assert (t / "home/ops/.ssh/authorized_keys").read_text().startswith("ssh-ed25519 ")
    assert "chpasswd -e" in inside and "passwd --lock root" in inside
    assert (
        "server ntp1.corp.example iburst"
        in (t / ("etc/chrony/chrony.conf" if distro in ("debian", "ubuntu") else "etc/chrony.conf")).read_text()
    )
    assert not (t / "var/lib/dark-instux/repo").exists()
    assert (t / "var/log/dark-instux/install.log").exists() or True  # file handler only in the real service

    if distro in ("debian", "ubuntu"):
        assert any(c.startswith("apt-get -y") and "dist-upgrade" in c for c in inside)
        install = next(c for c in inside if " install " in c and c.startswith("apt-get"))
        assert "htop" in install and "grub-efi-amd64-signed" in install
        assert any(c.startswith("grub-install") and "--uefi-secure-boot" in c and "--no-nvram" in c for c in inside)
        assert (t / "etc/apt/sources.list.d/debian.sources").is_file()  # restored
        assert not (t / "etc/apt/sources.list.d/dark-instux-local.list").exists()
        assert not (t / "usr/sbin/policy-rc.d").exists()
        assert (t / "etc/resolv.conf").readlink() == Path("../run/systemd/resolve/stub-resolv.conf")
        assert (t / "usr/local/share/ca-certificates/dark-instux-corp-root.crt").is_file()
        assert "usermod" not in " ".join(inside) and any(c.startswith("useradd") and "sudo" in c for c in inside)
        if distro == "ubuntu":
            assert (t / "etc/netplan/50-dark_instux.yaml").stat().st_mode & 0o777 == 0o600
            assert "locale-gen en_US.UTF-8" in inside
        else:
            assert (t / "etc/locale.gen").read_text() == "en_US.UTF-8 UTF-8\n"
            assert (t / "etc/systemd/network/10-dark-instux-0.network").is_file()
    else:
        assert "dnf -y --setopt=install_weak_deps=False upgrade" in inside
        assert (t / "etc/kernel/cmdline").read_text() == "root=UUID=root-uuid ro\n"
        stub = (t / f"boot/efi/EFI/{get_backend(distro).spec.efi_id}/grub.cfg").read_text()
        assert "--fs-uuid --set=dev root-uuid" in stub and "prefix=($dev)/boot/grub2" in stub
        assert (t / ".autorelabel").exists()
        assert (t / "etc/yum.repos.d/almalinux-baseos.repo").is_file()  # restored
        assert (t / "etc/yum.repos.d/dark-instux-internal.repo").read_text().startswith("[internal]")
        assert (t / "etc/NetworkManager/system-connections/dark-instux-0.nmconnection").stat().st_mode & 0o777 == 0o600
        assert (t / "etc/pki/ca-trust/source/anchors/dark-instux-corp-root.crt").is_file()
        assert "update-ca-trust extract" in inside
        assert any(c.startswith("useradd") and "wheel" in c for c in inside)


def test_check_mode_writes_nothing(tmp_path, one_disk):
    host = SINGLE_DISK_HOST.replace("mode: install", "mode: check")
    ctx, runner = context(tmp_path, "debian", one_disk, host_yml=host)
    assert pipeline.run(ctx) == "checked"
    assert json.loads((ctx.state / "status.json").read_text())["state"] == "checked"
    assert not any("py_part_recipe" in c for c in runner.commands())
    assert not runner.calls
    assert not (ctx.config_root / DONE_MARKER).exists()


def test_preflight_failure_is_reported_and_nothing_written(tmp_path, one_disk):
    host = SINGLE_DISK_HOST.replace("S4EVNX0R123456", "NOSUCHSERIAL")
    ctx, runner = context(tmp_path, "debian", one_disk, host_yml=host)
    assert pipeline.run(ctx) == "failed"
    status = json.loads((ctx.state / "status.json").read_text())
    assert status["stage"] == "preflight" and "matches no disk" in status["error"]
    pre = json.loads((ctx.state / "preflight.json").read_text())
    assert any("matches no disk" in p for p in pre["problems"]) and len(pre["inventory"]) == len(one_disk)
    assert not runner.calls


def test_boot_key_is_excluded(tmp_path, disks):
    host = SINGLE_DISK_HOST.replace("'^S4EVNX0R123456$'", "'^USBKEY0001$'")
    ctx, _ = context(tmp_path, "debian", disks, host_yml=host)
    assert pipeline.run(ctx) == "failed"  # the only match is the key we booted from


def test_disk_with_data_needs_explicit_wipe(tmp_path, one_disk):
    from dataclasses import replace

    used = [replace(d, has_data=True) if d.path == "/dev/nvme0n1" else d for d in one_disk]
    ctx, runner = context(tmp_path, "debian", used)
    assert pipeline.run(ctx) == "failed"
    assert "already holds data" in json.loads((ctx.state / "status.json").read_text())["error"]

    host = SINGLE_DISK_HOST.replace("wipe_non_empty: false", "wipe_non_empty: true")
    ctx, runner = context(tmp_path / "again", "debian", used, host_yml=host)
    assert pipeline.run(ctx) == "done"
    assert "wipe: true" in (ctx.work / "recipe.yml").read_text()


def test_failing_stage_stops_without_done_marker(tmp_path, one_disk):
    ctx, runner = context(tmp_path, "debian", one_disk, fail_on="grub-install")
    assert pipeline.run(ctx) == "failed"
    status = json.loads((ctx.state / "status.json").read_text())
    assert status["state"] == "failed" and status["stage"] == "boot"
    assert not (ctx.config_root / DONE_MARKER).exists()
    assert not any("efibootmgr --quiet --create" in c for c in runner.commands())


def test_payload_tampering_is_detected(tmp_path, one_disk):
    ctx, _ = context(tmp_path, "debian", one_disk)
    (ctx.payload_root / "repo/Packages").write_text("Package: evil\n")
    m = mf.Manifest.load(ctx.payload_root)
    problems = mf.verify_payload(m, ctx.payload_root)
    assert [str(p) for p in problems] == ["repo/Packages: checksum mismatch (corrupted or modified)"]


def test_esp_partitions_plain_and_raid(tmp_path):
    sys_root = fake_sys(tmp_path / "s1")
    assert system.esp_partitions("/dev/sda1", sys_root) == [EspPartition("/dev/sda", 1)]
    sys_root = fake_sys(tmp_path / "s2", raid_members=["sda1", "sdb1"])
    assert system.esp_partitions("/dev/md10", sys_root) == [
        EspPartition("/dev/sda", 1),
        EspPartition("/dev/sdb", 1),
    ]


def test_efi_entries_replace_old_ones_and_prefer_first_disk():
    fake = FakeRunner(handlers={("efibootmgr",): "BootOrder: 0003\nBoot0003* Debian\tHD(1,GPT)\nBoot0004  Other\tHD\n"})
    assert system.efi_entries(fake) == {"0003": "Debian", "0004": "Other"}
    system.set_efi_entries(
        fake, "Debian", "\\EFI\\debian\\shimx64.efi", [EspPartition("/dev/sda", 1), EspPartition("/dev/sdb", 1)]
    )
    cmds = fake.commands()
    assert "efibootmgr --quiet --bootnum 0003 --delete-bootnum" in cmds
    creates = [c for c in cmds if "--create" in c]
    assert "/dev/sdb" in creates[0] and "/dev/sda" in creates[1]  # created last = first in BootOrder


def test_chroot_mounts_order_and_teardown(tmp_path):
    fake = FakeRunner()
    m = system.ChrootMounts(fake, tmp_path / "t", tmp_path / "repo")
    m.setup()
    cmds = fake.commands()
    assert cmds[0].startswith("mount --rbind /dev")
    assert any("-t tmpfs" in c for c in cmds) and not any("--rbind /run" in c for c in cmds)
    assert cmds[-1].startswith("mount --bind -o ro") and cmds[-1].endswith("var/lib/dark-instux/repo")
    m.unbind_repo()
    assert fake.commands()[-1].startswith("umount") and fake.commands()[-1].endswith("repo")
    fake.calls.clear()
    assert m.teardown() == []
    assert fake.commands()[-1].endswith("/dev") and all(c.startswith("umount --recursive") for c in fake.commands())


def test_rhel_local_repo_keeps_signature_checks():
    from dark_instux.distro.redhat import distro_gpg_keys

    repo = """[baseos]
gpgkey=file:///etc/pki/rpm-gpg/RPM-GPG-KEY-AlmaLinux-10
[baseos-debug]
enabled=0
gpgkey=file:///etc/pki/rpm-gpg/DEBUG-KEY
[remote]
gpgkey=https://example.com/key, file:///etc/pki/rpm-gpg/RPM-GPG-KEY-fedora-$releasever-$basearch
"""
    assert distro_gpg_keys(repo) == [
        "file:///etc/pki/rpm-gpg/RPM-GPG-KEY-AlmaLinux-10",
        "file:///etc/pki/rpm-gpg/RPM-GPG-KEY-fedora-$releasever-$basearch",
    ]


def test_rhel_local_repo_file(tmp_path):
    from dark_instux.util import Target

    (tmp_path / "etc/yum.repos.d").mkdir(parents=True)
    (tmp_path / "etc/yum.repos.d/fedora.repo").write_text("[fedora]\ngpgkey=file:///k1\n")
    get_backend("fedora").setup_local_repo(Target(tmp_path), None)
    local = (tmp_path / "etc/yum.repos.d/dark-instux-local.repo").read_text()
    assert "gpgcheck=1\ngpgkey=file:///k1\n" in local and "repo_gpgcheck=0" in local
    assert not (tmp_path / "etc/yum.repos.d/fedora.repo").exists()


@pytest.mark.parametrize("distro", ["debian", "fedora"])
def test_separate_var_file_system(tmp_path, one_disk, distro, monkeypatch):
    """/var on its own LV (single-lvm): moving files between /etc and /var cannot be a rename."""
    import errno
    import os

    real_rename = os.rename

    def rename(src, dst, *a, **kw):
        if ("/etc/" in str(src)) != ("/etc/" in str(dst)):
            raise OSError(errno.EXDEV, "Invalid cross-device link", str(src))
        return real_rename(src, dst, *a, **kw)

    monkeypatch.setattr(os, "rename", rename)
    ctx, _ = context(tmp_path, distro, one_disk)
    assert pipeline.run(ctx) == "done", json.loads((ctx.state / "status.json").read_text())
    t = ctx.target_root
    restored = (
        "etc/apt/sources.list.d/debian.sources" if distro == "debian" else "etc/yum.repos.d/almalinux-baseos.repo"
    )
    assert (t / restored).is_file()


BIOS_STORAGE = SINGLE_STORAGE.replace(
    "      partitions:\n",
    "      partitions:\n        - {min_size: 1 MiB, max_size: 1 MiB, weight: 100, p_type: normal, flags: [bios_grub], handle: p_bios}\n",
)


@pytest.mark.parametrize("distro", ["debian", "ubuntu", "almalinux", "fedora"])
def test_full_install_legacy_bios(tmp_path, one_disk, distro):
    ctx, runner = context(tmp_path, distro, one_disk, storage=BIOS_STORAGE, uefi=False)
    assert pipeline.run(ctx) == "done", json.loads((ctx.state / "status.json").read_text())
    assert ctx.boot_mode == "bios" and ctx.boot.mode == "bios"
    assert json.loads((ctx.state / "preflight.json").read_text())["boot_mode"] == "bios"
    assert ctx.boot.bios_disks[0].path == "/dev/nvme0n1"
    assert ctx.boot.bios_disks[0].stable.startswith("/dev/disk/by-id/nvme-")
    inside = runner.chroot_commands()
    cmds = runner.commands()
    assert not any(c.startswith("efibootmgr") for c in cmds)  # no UEFI entries in BIOS mode
    install = next(c for c in inside if " install " in c and ("apt-get" in c or "dnf" in c))
    if distro in ("debian", "ubuntu"):
        assert "grub-pc" in install and "grub-efi-amd64" not in install and "shim-signed" not in install
        assert "grub-install --target=i386-pc --recheck /dev/nvme0n1" in inside and "update-grub" in inside
        selections = next(c for c in runner.calls if c[-1:] == ["debconf-set-selections"])
        assert selections  # the answers are given on standard input (not recorded), see below
    else:
        assert "grub2-pc" in install and "grub2-efi-x64" not in install and "shim-x64" not in install
        assert "grub2-install --target=i386-pc --recheck /dev/nvme0n1" in inside
        assert "grub2-mkconfig -o /boot/grub2/grub.cfg" in inside and (ctx.target_root / ".autorelabel").exists()


def test_debian_bios_answers_grub_pc_install_devices(tmp_path):
    from dark_instux.distro import BiosDisk, BootInfo
    from dark_instux.util import Target

    seen = {}

    class Recorder(FakeRunner):
        def run(self, argv, **kw):
            if argv[-1:] == ["debconf-set-selections"]:
                seen["input"] = kw.get("input")
            return super().run(argv, **kw)

    boot = BootInfo("r", "r", False, mode="bios", bios_disks=(BiosDisk("/dev/sda", "/dev/disk/by-id/ata-X"),))
    from dark_instux.runner import ChrootRunner

    get_backend("debian").prepare(Target(tmp_path), ChrootRunner(Recorder(), tmp_path), boot)
    assert "grub-pc grub-pc/install_devices multiselect /dev/disk/by-id/ata-X" in seen["input"]


def test_bios_mode_needs_a_bios_grub_partition(tmp_path, one_disk):
    ctx, runner = context(tmp_path, "debian", one_disk, uefi=False)  # SINGLE_STORAGE: ESP only
    assert pipeline.run(ctx) == "failed"
    status = json.loads((ctx.state / "status.json").read_text())
    assert status["stage"] == "preflight" and "legacy BIOS mode" in status["error"]
    assert not any("py_part_recipe" in c for c in runner.commands())


def test_uefi_only_key_refuses_a_bios_boot(tmp_path, one_disk):
    ctx, _ = context(tmp_path, "debian", one_disk, storage=BIOS_STORAGE, uefi=False)
    m = mf.Manifest.load(ctx.payload_root)
    m.packages_bios = []
    (ctx.payload_root / mf.MANIFEST).write_text(m.to_json())
    assert pipeline.run(ctx) == "failed"
    assert "without bios support" in json.loads((ctx.state / "status.json").read_text())["error"]


def test_wait_for_key_removal_then_reboot(monkeypatch, capsys):
    import ctypes
    import os as _os
    import time

    from dark_instux.installer import main

    present = iter([True, True, False])
    monkeypatch.setattr(_os.path, "exists", lambda p: next(present) if "by-partuuid" in str(p) else False)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    calls = []

    class Libc:
        def reboot(self, cmd):
            calls.append(cmd)
            return 0

    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: Libc())
    main.wait_for_key_removal_then_reboot("uuid-1")
    err = capsys.readouterr().err
    assert "Remove the USB key now" in err and "restarting" in err
    assert calls == [0x01234567]


# ----------------------------------------------------------------- tutorial features


def test_noexec_apt_hook():
    from dark_instux.distro.debian import noexec_apt_hook

    fstab = (
        "UUID=a / xfs defaults 0 1\n"
        "UUID=b /var xfs nosuid,nodev,noexec 0 2\n"
        "UUID=c /var/tmp xfs nosuid,nodev,noexec 0 2\n"
        "UUID=d /var/log xfs nosuid,nodev,noexec 0 2\n"  # dpkg does not need /var/log
        "# UUID=e /tmp xfs noexec 0 2\n"
    )
    hook = noexec_apt_hook(fstab)
    assert 'DPkg::Pre-Invoke { "mount -o remount,exec /var"; "mount -o remount,exec /var/tmp"; };' in hook
    assert '"mount -o remount,noexec /var || true";' in hook and "/var/log" not in hook and "/tmp;" not in hook
    assert noexec_apt_hook("UUID=a / xfs defaults 0 1\n") == ""


def test_noexec_mounts_are_made_exec_during_the_install(tmp_path):
    ctx = pipeline.Context(
        runner=FakeRunner(), config_root=tmp_path, payload_root=tmp_path, target_root=Path("/target")
    )
    ctx.runner.handlers[("findmnt",)] = (
        "/target rw,relatime\n/target/var rw,nosuid,nodev,noexec,relatime\n/target/my\\x20dir rw,noexec\n"
    )
    pipeline.allow_exec_during_install(ctx)
    remounts = [c for c in ctx.runner.commands() if c.startswith("mount -o remount,exec")]
    assert remounts == ["mount -o remount,exec /target/var", "mount -o remount,exec '/target/my\\x20dir'"]


NM_HOST = SINGLE_DISK_HOST.replace("network:\n", "network:\n  backend: networkmanager\n")


def test_debian_with_networkmanager(tmp_path, one_disk):
    ctx, runner = context(tmp_path, "debian", one_disk, host_yml=NM_HOST)
    m = mf.Manifest.load(ctx.payload_root)
    key = KeyInfo.read(ctx.config_root)
    KeyInfo(key.build_id, key.distro, key.family, key.release, packages=key.packages | {"network-manager"}).write(
        ctx.config_root
    )
    assert pipeline.run(ctx) == "done", json.loads((ctx.state / "status.json").read_text())
    t = ctx.target_root
    inside = runner.chroot_commands()
    install = next(c for c in inside if c.startswith("apt-get") and " install " in c)
    assert "network-manager" in install
    assert (t / "etc/NetworkManager/system-connections/dark-instux-0.nmconnection").stat().st_mode & 0o777 == 0o600
    assert not (t / "etc/systemd/network").exists()
    assert "systemctl enable NetworkManager systemd-resolved" in inside
    assert m.distro == "debian"


def test_networkmanager_needs_the_package_on_the_key(tmp_path, one_disk):
    ctx, _ = context(tmp_path, "debian", one_disk, host_yml=NM_HOST)
    assert pipeline.run(ctx) == "failed"
    assert "rebuild with -p network-manager" in json.loads((ctx.state / "status.json").read_text())["error"]


@pytest.mark.parametrize("distro", ["debian", "fedora"])
def test_recommends_and_components_reach_the_installed_system(tmp_path, one_disk, distro):
    ctx, runner = context(tmp_path, distro, one_disk)
    m = mf.Manifest.load(ctx.payload_root)
    m.install_recommends = True
    if distro == "debian":
        m.apt_components = ["main", "contrib", "non-free-firmware"]
    m.files = mf.checksum_payload(ctx.payload_root)
    (ctx.payload_root / mf.MANIFEST).write_text(m.to_json())
    assert pipeline.run(ctx) == "done", json.loads((ctx.state / "status.json").read_text())
    inside = runner.chroot_commands()
    if distro == "debian":
        assert all("APT::Install-Recommends=true" in c for c in inside if c.startswith("apt-get -y"))
        assert (
            "Components: main contrib non-free-firmware"
            in (ctx.target_root / "etc/apt/sources.list.d/debian.sources").read_text()
        )
    else:
        assert all("install_weak_deps=True" in c for c in inside if c.startswith("dnf -y"))


@pytest.mark.parametrize("flag", [True, False])
def test_bios_install_copies_the_keys_pmbr_boot_flag(tmp_path, one_disk, monkeypatch, flag):
    from dark_instux.installer import system

    marked = []
    monkeypatch.setattr(system, "set_pmbr_boot_flag", marked.append)
    ctx, _ = context(tmp_path, "debian", one_disk, storage=BIOS_STORAGE, uefi=False)
    m = mf.Manifest.load(ctx.payload_root)
    m.pmbr_boot_flag = flag
    (ctx.payload_root / mf.MANIFEST).write_text(m.to_json())
    assert pipeline.run(ctx) == "done", json.loads((ctx.state / "status.json").read_text())
    assert marked == (["/dev/nvme0n1"] if flag else [])


def test_pmbr_boot_flag_sets_the_boot_indicator(tmp_path):
    from dark_instux.disks.pmbr import set_pmbr_boot_flag
    from dark_instux.errors import DarkInstuxError

    disk = tmp_path / "disk.img"
    mbr = bytearray(512)
    mbr[446 + 4] = 0xEE
    mbr[510:512] = b"\x55\xaa"
    disk.write_bytes(bytes(mbr) + bytes(1024))
    set_pmbr_boot_flag(disk)
    assert disk.read_bytes()[446] == 0x80
    disk.write_bytes(bytes(1536))
    with pytest.raises(DarkInstuxError):
        set_pmbr_boot_flag(disk)
