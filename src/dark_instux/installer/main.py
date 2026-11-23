"""``dark-instux install``: entry point of the live system's installer service."""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from dark_instux.errors import DarkInstuxError
from dark_instux.installer import pipeline, system
from dark_instux.media.layout import BootArgs
from dark_instux.runner import Runner

LOG = logging.getLogger("dark_instux.install")
RUN_DIR = Path("/run/dark-instux")

BANNER_FAILED = """
==========================================================================
 dark-instux: INSTALLATION FAILED at stage {stage}
 {error}
 Nothing more will happen. Details: dark-instux/status.json and dark-instux/logs/
 on the CONFIG partition of the key, or tty2 (Alt+F2) for a root shell.
==========================================================================
"""


@dataclass
class InstallOptions:
    config: Path | None = None
    payload: Path | None = None
    target: Path = Path("/target")
    after: str = "auto"  # auto | reboot | poweroff | none
    verify: bool = True


def _mount_by_partuuid(runner: Runner, partuuid: str, where: Path, *opts: str) -> Path:
    """Mount a partition identified by its PARTUUID, or find where it is already mounted.

    Args:
        runner: Command runner.
        partuuid: Partition UUID.
        where: Mount point to use if the partition is not mounted.
        *opts: Mount options.

    Returns:
        The mount point in use.
    """
    dev = f"/dev/disk/by-partuuid/{partuuid}"
    current = runner.output(
        ["findmnt", "--noheadings", "--first-only", "--output", "TARGET", "--source", f"PARTUUID={partuuid}"],
        check=False,
    )
    if current:
        return Path(current.splitlines()[0])
    where.mkdir(parents=True, exist_ok=True)
    runner.run(["udevadm", "settle"], check=False)
    cmd = ["mount"] + (["-o", ",".join(opts)] if opts else []) + [dev, str(where)]
    runner.run(cmd)
    return where


BANNER_REMOVE_KEY = """
==========================================================================
 dark-instux: INSTALLATION COMPLETE ({host})

     Remove the USB key now.
     The machine restarts by itself as soon as the key is removed.

 (This machine boots in legacy BIOS mode: it would boot the key again.)
==========================================================================
"""


def wait_for_key_removal_then_reboot(payload_partuuid: str, poll: float = 1.0) -> None:
    """Wait until the key disappears, then reboot without touching it.

    The live system runs from the key: once it is removed no program can be
    loaded from it. Everything needed here is already in memory (this module,
    ctypes, the libc), /dev is in RAM, and the reboot is a direct system call.
    """
    import ctypes
    import time

    libc = ctypes.CDLL(None, use_errno=True)
    host = os.uname().nodename
    print(BANNER_REMOVE_KEY.format(host=host), file=sys.stderr, flush=True)
    os.sync()
    marker = f"/dev/disk/by-partuuid/{payload_partuuid}"
    while os.path.exists(marker):
        time.sleep(poll)
    print("dark-instux: key removed, restarting...", file=sys.stderr, flush=True)
    time.sleep(2)
    os.sync()
    libc.reboot(0x01234567)  # LINUX_REBOOT_CMD_RESTART
    print(f"dark-instux: restart failed (errno {ctypes.get_errno()}); restart the machine by hand.", file=sys.stderr)


def setup_logging(state_dir: Path, build_id: str) -> Path:
    """Log to the console and to a timestamped file in the key's state directory.

    Args:
        state_dir: Directory of the installer state on the CONFIG partition.
        build_id: Identifier of the key build, for the first log line.

    Returns:
        The path of the log file.
    """
    logs = state_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = logs / f"install-{stamp}.log"
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    console = logging.StreamHandler(sys.stderr)
    console.setLevel(logging.INFO)
    console.setFormatter(logging.Formatter("dark-instux: %(message)s"))
    file = logging.FileHandler(path, encoding="utf-8")
    file.setLevel(logging.DEBUG)
    file.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.handlers[:] = [console, file]
    LOG.info("dark-instux installer, key build %s, log %s", build_id, path.name)
    return path


def install_main(opts: InstallOptions, runner: Runner | None = None) -> int:
    """Run the installer, then reboot, power off or ask for the key to be removed.

    The CONFIG and PAYLOAD partitions come from the kernel command line unless ``opts.config`` is
    given (a manual run). The disk the key booted from is never a candidate for the install.

    Args:
        opts: Installer options.
        runner: Command runner; defaults to a real ``Runner``.

    Returns:
        0 on success, 2 if the installation failed, 64 if the kernel command line has no dark_instux
        parameters.

    Raises:
        DarkInstuxError: If ``--config`` is given without ``--payload``.
    """
    runner = runner or Runner()
    args = BootArgs.parse(Path("/proc/cmdline").read_text()) if opts.config is None else None
    if opts.config is None:
        if args is None:
            print(
                "dark-instux install: no dark_instux.* parameters on the kernel command line",
                file=sys.stderr,
            )
            return 64
        if args.mode == "shell":
            print("dark-instux: shell mode, the installer does nothing (use tty2)", file=sys.stderr)
            return 0
        config = _mount_by_partuuid(runner, args.config_partuuid, RUN_DIR / "config")
        payload = _mount_by_partuuid(runner, args.payload_partuuid, RUN_DIR / "payload", "ro")
        boot_disk = system.parent_disk(runner, f"/dev/disk/by-partuuid/{args.payload_partuuid}")
        build_id = args.build_id
    else:
        if opts.payload is None:
            raise DarkInstuxError("--config needs --payload")
        config, payload, boot_disk, build_id = opts.config, opts.payload, None, "manual"

    setup_logging(config / pipeline.STATE_DIR, build_id)
    exclude = [boot_disk] if boot_disk else []
    if boot_disk:
        LOG.info("booted from %s: it is never a candidate disk", boot_disk)
    ctx = pipeline.Context(
        runner=runner,
        config_root=config,
        payload_root=payload,
        target_root=opts.target,
        work=RUN_DIR,
        exclude_disks=exclude,
        verify_payload=opts.verify,
    )
    result = pipeline.run(ctx)
    runner.run(["sync"], check=False)

    if result == "failed":
        data = json.loads((ctx.state / "status.json").read_text())
        print(BANNER_FAILED.format(stage=data.get("stage"), error=data.get("error")), file=sys.stderr)
        return 2
    after = opts.after
    if after == "auto":
        if result != "done":
            after = "poweroff"
        elif ctx.boot_mode == "bios":
            after = "remove-key"  # a BIOS boot order cannot be changed: ask for the key
        else:
            after = "reboot"  # UEFI: the installed system is first and BootNext
        if opts.config is not None:
            after = "none"  # run by hand: leave the machine alone
    LOG.info("%s: %s", "installation complete" if result == "done" else "check complete", after)
    logging.shutdown()
    if after == "remove-key" and args is not None:
        runner.run(["umount", str(config)], check=False)
        wait_for_key_removal_then_reboot(args.payload_partuuid)
    elif after == "reboot":
        runner.run(["umount", str(config)], check=False)
        runner.run(["systemctl", "reboot"], check=False)
    elif after == "poweroff":
        runner.run(["umount", str(config)], check=False)
        runner.run(["systemctl", "poweroff"], check=False)
    return 0
