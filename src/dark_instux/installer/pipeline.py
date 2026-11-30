"""The unattended installer: a linear pipeline of stages.

Nothing is written to a target disk before `preflight` passes. A failing stage
stops the run, records the stage and the cause in CONFIG/dark-instux/status.json,
and leaves the machine up (never reboots); the key has no DONE marker, so
booting it again starts over.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import shutil
import sys
import traceback
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

import yaml

from dark_instux import manifest as mf
from dark_instux.config import HostConfig, KeyInfo, substitute_devices, validate_config
from dark_instux.disks.inventory import list_disks
from dark_instux.disks.model import Disk
from dark_instux.disks.resolve import ensure_wipe_allowed, resolve_aliases
from dark_instux.distro import Backend, BootInfo, get_backend
from dark_instux.errors import DarkInstuxError, ProblemsError
from dark_instux.installer import system
from dark_instux.media.layout import DONE_MARKER
from dark_instux.runner import ChrootRunner, Runner
from dark_instux.util import Target, atomic_write

LOG = logging.getLogger("dark_instux.install")
STATE_DIR = "dark-instux"


class CheckModeDone(Exception):
    """install.mode is check: preflight passed and nothing more is to be done."""


@dataclass
class Context:
    runner: Runner
    config_root: Path
    payload_root: Path
    target_root: Path = Path("/target")
    work: Path = Path("/run/dark-instux")
    sys_root: Path = Path("/sys")
    exclude_disks: list[str] = field(default_factory=list)
    python: str = sys.executable
    verify_payload: bool = True
    disks: list[Disk] | None = None  # injected by tests; read from the system otherwise

    host: HostConfig | None = None
    recipe: dict | None = None
    manifest: mf.Manifest | None = None
    backend: Backend | None = None
    resolved: dict[str, Disk] = field(default_factory=dict)
    boot: BootInfo | None = None
    mounts: system.ChrootMounts | None = None
    report: Path | None = None
    boot_mode: str = ""  # "uefi" or "bios", set by preflight

    @property
    def state(self) -> Path:
        return self.config_root / STATE_DIR

    @property
    def target(self) -> Target:
        return Target(self.target_root)

    @property
    def chroot(self) -> ChrootRunner:
        return ChrootRunner(self.runner, self.target_root)

    def ppr(self, *args: str, capture: bool = False):
        cmd = [self.python, "-m", "py_part_recipe", *args]
        return self.runner.output(cmd) if capture else self.runner.run(cmd)


class Status:
    """CONFIG/dark-instux/status.json, rewritten (and synced) at every change."""

    def __init__(self, ctx: Context) -> None:
        """Start a status record in the state directory, in the ``running`` state.

        Args:
            ctx: The installation context, which gives the state directory.
        """
        self.path = ctx.state / "status.json"
        self.data = {
            "state": "running",
            "stage": None,
            "started": _now(),
            "updated": _now(),
            "build_id": None,
            "hostname": None,
            "error": None,
        }

    def update(self, **kw) -> None:
        """Update fields of the status, and write ``status.json`` to disk atomically.

        Args:
            **kw: Fields to set, for example ``stage`` or ``state``.
        """
        self.data.update(kw, updated=_now())
        atomic_write(self.path, json.dumps(self.data, indent=2) + "\n")
        os.sync()


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


# ----------------------------------------------------------------- stages


def stage_preflight(ctx: Context) -> None:
    """Verify the key, validate the configuration, resolve disks. Writes nothing to disks."""
    report: dict = {"time": _now(), "problems": []}
    ctx.boot_mode = detect_boot_mode(ctx.sys_root)
    report["boot_mode"] = ctx.boot_mode
    LOG.info(
        "**** this machine booted the key in %s mode: it will be installed for %s ****",
        ctx.boot_mode.upper(),
        "UEFI" if ctx.boot_mode == "uefi" else "legacy BIOS",
    )
    try:
        if ctx.verify_payload:
            LOG.info(
                "verifying the manifest signature and %s",
                "every payload checksum (this reads the whole payload)",
            )
            ctx.manifest = mf.verify(ctx.payload_root, ctx.runner)
        else:
            ctx.manifest = mf.Manifest.load(ctx.payload_root)
        m = ctx.manifest
        report.update(build_id=m.build_id, distro=m.distro, release=m.release)
        ctx.backend = get_backend(m.distro)
        key = KeyInfo.read(ctx.config_root)
        if ctx.boot_mode not in m.boot_modes:
            raise DarkInstuxError(f"this key was built without {ctx.boot_mode} support (--uefi-only)")
        ctx.host, ctx.recipe = validate_config(ctx.config_root / "host.yml", key, ctx.boot_mode)
        report["mode"] = ctx.host.mode
        report["hostname"] = ctx.host.fqdn

        disks = ctx.disks if ctx.disks is not None else list_disks()
        report["inventory"] = [_disk_dict(d) for d in disks]
        report["excluded"] = list(ctx.exclude_disks)
        ctx.resolved = resolve_aliases(ctx.host.storage.disks, disks, exclude=ctx.exclude_disks)
        report["aliases"] = {a: _disk_dict(d) for a, d in ctx.resolved.items()}
        for alias, disk in sorted(ctx.resolved.items()):
            LOG.info("disk %s -> %s", alias, disk.describe())
        ensure_wipe_allowed(ctx.resolved, ctx.host.storage.wipe_non_empty)
    except ProblemsError as exc:
        report["problems"] = [str(p) for p in exc.problems]
        raise
    except DarkInstuxError as exc:
        report["problems"] = [str(exc)]
        raise
    finally:
        atomic_write(ctx.state / "preflight.json", json.dumps(report, indent=2) + "\n")
        os.sync()
    if ctx.host.mode == "check":
        raise CheckModeDone()


def detect_boot_mode(sys_root: Path) -> str:
    """UEFI firmware exposes /sys/firmware/efi; a legacy BIOS boot does not."""
    return "uefi" if (sys_root / "firmware/efi").is_dir() else "bios"


def _disk_dict(d: Disk) -> dict:
    """Convert a disk to a JSON-serializable dictionary."""
    data = asdict(d)
    data["by_id"] = list(d.by_id)
    return data


def stage_partition(ctx: Context) -> None:
    """Apply storage.yml with the aliases replaced by the resolved disks."""
    assert ctx.host and ctx.recipe is not None
    recipe = substitute_devices(ctx.recipe, {a: d.path for a, d in ctx.resolved.items()})
    if ctx.host.storage.wipe_non_empty:
        for group in recipe.get("partitioning") or []:
            group.setdefault("recipe", {})["wipe"] = True
    ctx.work.mkdir(parents=True, exist_ok=True)
    recipe_file = ctx.work / "recipe.yml"
    recipe_file.write_text(yaml.safe_dump(recipe, sort_keys=False))
    ctx.report = ctx.work / "report.yml"
    ctx.ppr("apply", str(recipe_file), "--yes", "--format", "yaml", "--output", str(ctx.report))
    shutil.copyfile(ctx.report, ctx.state / "report.yml")


def allow_exec_during_install(ctx: Context) -> None:
    """py_part_recipe mounts with the recipe's options. Hardened layouts put noexec
    on /var, /tmp...: package scripts could not run. Lift it until the install ends;
    the installed system gets the options from its fstab."""
    out = ctx.runner.output(
        [
            "findmnt",
            "--submounts",
            "--noheadings",
            "--raw",
            "--output",
            "TARGET,OPTIONS",
            "--mountpoint",
            str(ctx.target_root),
        ],
        check=False,
    )
    for line in out.splitlines():
        target, _, options = line.rpartition(" ")
        if target and "noexec" in options.split(","):
            LOG.info("%s is mounted noexec: remounting it exec for the installation", target)
            ctx.runner.run(["mount", "-o", "remount,exec", target])


def stage_mount_and_unpack(ctx: Context) -> None:
    """Create and mount the planned filesystems under the target, then unpack the root filesystem into them.
    Args:
        ctx: The installation context.
    """
    assert ctx.report
    ctx.target_root.mkdir(parents=True, exist_ok=True)
    ctx.ppr("mount", str(ctx.report), "--root", str(ctx.target_root))
    allow_exec_during_install(ctx)
    LOG.info("unpacking the root filesystem")
    ctx.runner.run(
        [
            "tar",
            "--numeric-owner",
            "--xattrs",
            "--xattrs-include=*",
            "--acls",
            "-xpzf",
            str(ctx.payload_root / "rootfs.tar.gz"),
            "-C",
            str(ctx.target_root),
            "--wildcards",
            "--exclude=dev/*",
            "--exclude=./dev/*",
            "--exclude=proc/*",
            "--exclude=./proc/*",
            "--exclude=sys/*",
            "--exclude=./sys/*",
        ]
    )
    for leftover in ("/.dockerenv", "/run/.containerenv"):
        ctx.target.remove(leftover)


def boot_info(ctx: Context) -> BootInfo:
    """Collect what the bootloader installation needs to know about the mounted target.

    Args:
        ctx: The installation context, with the target mounted.

    Returns:
        The root and boot UUIDs, the ESP partitions (UEFI) and the BIOS boot disks (legacy BIOS).

    Raises:
        DarkInstuxError: If a BIOS install has no disk with a ``bios_grub`` partition.
    """
    r = ctx.target_root
    root_uuid, _ = system.mount_source(ctx.runner, r)
    separate = system.is_mountpoint(ctx.runner, r / "boot")
    boot_uuid = system.mount_source(ctx.runner, r / "boot")[0] if separate else root_uuid
    esp: tuple = ()
    if ctx.boot_mode == "uefi" or system.is_mountpoint(ctx.runner, r / "boot/efi"):
        _, esp_source = system.mount_source(ctx.runner, r / "boot/efi")
        esp = tuple(system.esp_partitions(esp_source, ctx.sys_root))
    bios_disks: tuple = ()
    if ctx.boot_mode == "bios":
        bios_disks = tuple(system.bios_boot_disks(ctx.runner, ctx.resolved.values()))
        if not bios_disks:
            raise DarkInstuxError("no disk received a bios_grub partition: GRUB for BIOS has nowhere to go")
    return BootInfo(
        root_uuid=root_uuid,
        boot_uuid=boot_uuid,
        boot_is_separate=separate,
        esp=esp,
        mode=ctx.boot_mode,
        bios_disks=bios_disks,
    )


def stage_prepare_chroot(ctx: Context) -> None:
    """fstab, mdadm.conf, chroot mounts, local repository, distro preparation."""
    assert ctx.backend and ctx.report
    t = ctx.target
    t.write(
        "/etc/fstab",
        "# Written by dark-instux from the py_part_recipe report\n"
        + ctx.ppr("fstab", str(ctx.report), capture=True)
        + "\n",
    )
    scan = system.mdadm_scan(ctx.runner)
    if scan:
        t.write(ctx.backend.mdadm_conf, "# Written by dark-instux\nHOMEHOST <system>\n" + scan + "\n")
    ctx.boot = boot_info(ctx)
    LOG.info("boot: %s", ctx.boot)
    ctx.mounts = system.ChrootMounts(ctx.runner, ctx.target_root, ctx.payload_root / "repo")
    ctx.mounts.setup()
    ctx.backend.prepare(t, ctx.chroot, ctx.boot)
    ctx.backend.setup_local_repo(t, ctx.chroot)


def stage_packages(ctx: Context) -> None:
    """Install the baseline, boot, network and extra packages from the offline repository.
    Args:
        ctx: The installation context.
    """
    assert ctx.backend and ctx.manifest and ctx.host
    packages = list(
        dict.fromkeys(
            [
                *ctx.manifest.install_packages(ctx.boot_mode),
                *ctx.backend.network_packages(ctx.host),
                *ctx.host.extra_packages,
            ]
        )
    )
    LOG.info(
        "installing %d packages (plus the offline upgrade)%s",
        len(packages),
        ", with recommended packages" if ctx.manifest.install_recommends else "",
    )
    ctx.backend.install_packages(ctx.target, ctx.chroot, packages, ctx.manifest.install_recommends)


def stage_configure(ctx: Context) -> None:
    """Apply identity, time zone, locale, keyboard, NTP, CA certificates and network settings.
    Args:
        ctx: The installation context.
    """
    assert ctx.backend and ctx.host
    b, t, ch, h = ctx.backend, ctx.target, ctx.chroot, ctx.host
    b.configure_identity(t, ch, h)
    b.configure_timezone(t, ch, h)
    b.configure_locale(t, ch, h)
    b.configure_keyboard(t, ch, h)
    b.configure_ntp(t, ch, h)
    b.configure_pki(t, ch, h, ctx.config_root)
    b.configure_network(t, ch, h)
    b.enable_services(t, ch, h)


def stage_admin(ctx: Context) -> None:
    assert ctx.backend and ctx.host
    ctx.backend.configure_admin(ctx.target, ctx.chroot, ctx.host)


def stage_boot(ctx: Context) -> None:
    """Install the bootloader and register the UEFI boot entries.

    On UEFI the new entry is made first and used for the next boot only. If it cannot be written the
    removable-media path still boots the system. On legacy BIOS the protective MBR of the boot disks
    is marked active when the key was built with ``--pmbr-boot-flag``.

    Args:
        ctx: The installation context.
    """
    assert ctx.backend and ctx.boot
    ctx.backend.install_bootloader(ctx.target, ctx.chroot, ctx.boot)
    if ctx.boot.mode != "uefi":
        # BIOS: the boot order is the BIOS's own setting. A BIOS that needed the key's
        # protective MBR marked active (--pmbr-boot-flag) needs the same on the disks.
        if ctx.manifest and ctx.manifest.pmbr_boot_flag:
            for disk in ctx.boot.bios_disks:
                LOG.info("marking the protective MBR of %s active (key built with --pmbr-boot-flag)", disk.path)
                system.set_pmbr_boot_flag(disk.path)
        return
    try:
        entry = system.set_efi_entries(
            ctx.runner, ctx.backend.spec.pretty, ctx.backend.efi_loader(), list(ctx.boot.esp)
        )
        if entry:
            # One-time override: the next boot is the installed system even if the
            # firmware (or QEMU's bootindex) would otherwise prefer the USB key.
            ctx.runner.run(["efibootmgr", "--quiet", "--bootnext", entry])
            LOG.info("UEFI entry Boot%s set first and as BootNext", entry)
    except DarkInstuxError as exc:
        # The removable-media path \EFI\BOOT\BOOTX64.EFI still boots the system.
        LOG.warning("could not write the UEFI boot entry (%s); relying on the fallback path", exc)


def stage_repositories(ctx: Context) -> None:
    """Remove the offline repository, then set up the final package repositories and clean the caches.
    Args:
        ctx: The installation context.
    """
    assert ctx.backend and ctx.host and ctx.manifest and ctx.mounts
    ctx.mounts.unbind_repo()
    ctx.backend.finalize_repos(
        ctx.target, ctx.chroot, ctx.host, ctx.config_root, ctx.manifest.codename, tuple(ctx.manifest.apt_components)
    )
    ctx.backend.cleanup(ctx.target, ctx.chroot)


def stage_finish(ctx: Context) -> None:
    """Copy the reports and the install log into the new system, label it, then unmount everything.
    Args:
        ctx: The installation context.
    """
    assert ctx.report and ctx.backend
    logs = ctx.target.mkdir("/var/log/dark-instux", 0o700)
    for name in ("preflight.json", "report.yml"):
        if (ctx.state / name).is_file():
            shutil.copyfile(ctx.state / name, logs / name)
    for handler in logging.getLogger().handlers:
        if isinstance(handler, logging.FileHandler):
            handler.flush()
            shutil.copyfile(handler.baseFilename, logs / "install.log")
    ctx.runner.run(["sync"])
    if ctx.mounts:
        busy = ctx.mounts.teardown()
        if busy:
            LOG.warning("still mounted: %s", ", ".join(busy))
    # Last write to the target: anything written after this has no SELinux label.
    LOG.info("labeling the installed system")
    ctx.backend.finalize_security(ctx.target, ctx.chroot)
    ctx.runner.run(["sync"])
    ctx.ppr("umount", str(ctx.report), "--root", str(ctx.target_root))


STAGES: list[tuple[str, Callable[[Context], None]]] = [
    ("preflight", stage_preflight),
    ("partition", stage_partition),
    ("mount-unpack", stage_mount_and_unpack),
    ("prepare-chroot", stage_prepare_chroot),
    ("packages", stage_packages),
    ("configure", stage_configure),
    ("admin", stage_admin),
    ("boot", stage_boot),
    ("repositories", stage_repositories),
    ("finish", stage_finish),
]


def run(ctx: Context, stages=STAGES) -> str:
    """Run every stage; return 'done', 'checked' or 'failed'."""
    ctx.state.mkdir(parents=True, exist_ok=True)
    status = Status(ctx)
    status.update()
    for name, func in stages:
        LOG.info("==== stage %s", name)
        status.update(stage=name)
        try:
            func(ctx)
        except CheckModeDone:
            LOG.info("check mode: preflight passed, nothing was written to any disk")
            status.update(state="checked", stage=name)
            return "checked"
        except Exception as exc:  # report everything, never reboot
            LOG.error("stage %s failed: %s", name, exc)
            LOG.debug("%s", traceback.format_exc())
            status.update(state="failed", error=str(exc))
            return "failed"
        if ctx.manifest and status.data["build_id"] is None:
            status.update(build_id=ctx.manifest.build_id, hostname=ctx.host.fqdn if ctx.host else None)
    (ctx.config_root / DONE_MARKER).write_text(f"{_now()} {ctx.host.fqdn if ctx.host else ''}\n")
    status.update(state="done", stage=None)
    return "done"
