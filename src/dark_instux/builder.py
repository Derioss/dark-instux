"""``dark-instux build``: from a distribution name to a written key.

Stages, each cached in the work directory so a failed build resumes:
  1. pull     the distro container image, pinned by digest
  2. rootfs   export it as rootfs.tar.gz
  3. repo     resolve upgrades + baseline + requested packages, index them
  4. live     build the live system (shared by every distro)
  5. stage    lay out ESP, CONFIG and PAYLOAD directories, write the manifest, sign it
  6. write    partition, format, copy and verify the device or image
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import shutil
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import dark_instux
from dark_instux import manifest as mf
from dark_instux.config import KeyInfo, validate_config
from dark_instux.config.template import HOST_TEMPLATE, storage_profile, storage_profiles
from dark_instux.distro import get_backend
from dark_instux.errors import DarkInstuxError, ProblemsError
from dark_instux.media import guard
from dark_instux.media.container import Engine
from dark_instux.media.layout import MIB, KeyLayout
from dark_instux.media.live import DEFAULT_PPR, build_live, stage_esp
from dark_instux.media.writer import block_device, find_bios_grub_install, write_key
from dark_instux.runner import Runner
from dark_instux.util import dir_size, human, sha256_file

LOG = logging.getLogger("dark_instux.build")

HOST_TOOLS = [
    "sfdisk",
    "wipefs",
    "mkfs.vfat",
    "mkfs.ext4",
    "lsblk",
    "losetup",
    "partx",
    "udevadm",
    "mount",
    "umount",
    "tar",
    "gzip",
    "mksquashfs",
    "ssh-keygen",
    "cp",
]
_PKG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9+._:-]*$")


@dataclass
class BuildOptions:
    distro: str
    storage: str  # a stock profile name or a file
    device: str | None = None
    image: Path | None = None
    release: str | None = None
    packages: list[str] = field(default_factory=list)
    host: Path | None = None
    workdir: Path = Path("/var/tmp/dark-instux")
    engine: str | None = None
    image_override: str | None = None
    signing_key: Path | None = None
    ppr_spec: str = DEFAULT_PPR
    allow_fixed_disk: bool = False
    rebuild: bool = False
    title: str | None = None
    uefi_only: bool = False  # skip legacy BIOS support on the key and the installed systems
    pmbr_boot_flag: bool = False  # for old BIOSes that only boot a disk with an active MBR entry
    install_recommends: bool = False  # also Recommends (apt) / weak dependencies (dnf): desktops need them
    apt_components: list[str] = field(default_factory=list)  # e.g. main contrib non-free-firmware (Debian family)


@dataclass
class BuildResult:
    build_id: str
    fingerprint: str
    manifest: mf.Manifest
    target: str
    problems_in_host: list[str] = field(default_factory=list)


def read_package_list(path: str | Path) -> list[str]:
    """One package per line; blank lines and # comments ignored."""
    pkgs = []
    for line in Path(path).read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        pkgs += line.split()
    return pkgs


def check_packages(names: list[str]) -> None:
    """Reject package names that are not plain package identifiers.

    Args:
        names: Package names requested on the command line or in a package file.

    Raises:
        DarkInstuxError: If any name contains characters outside the allowed set.
    """
    bad = [n for n in names if not _PKG_RE.match(n)]
    if bad:
        raise DarkInstuxError(f"invalid package name(s): {', '.join(bad)}")


def load_storage_text(spec: str) -> tuple[str, str]:
    """(text, source description) for a profile name or a file path."""
    p = Path(spec)
    if p.is_file():
        return p.read_text(), str(p.resolve())
    if spec in storage_profiles():
        return storage_profile(spec), f"profile:{spec}"
    raise DarkInstuxError(f"--storage {spec!r}: no such file or stock profile ({', '.join(storage_profiles())})")


def preflight(opts: BuildOptions) -> str | None:
    """Check the build machine; return its grub-install for BIOS keys (None with --uefi-only)."""
    if os.geteuid() != 0:
        raise DarkInstuxError("dark-instux build needs root (run it with sudo)")
    missing = [t for t in HOST_TOOLS if not shutil.which(t)]
    if missing:
        raise DarkInstuxError(f"missing tools on this machine: {', '.join(missing)}")
    if bool(opts.device) == bool(opts.image):
        raise DarkInstuxError("give exactly one of --device or --image")
    if opts.uefi_only:
        if opts.pmbr_boot_flag:
            raise DarkInstuxError("--pmbr-boot-flag is for legacy BIOS keys, not with --uefi-only")
        return None
    grub_install = find_bios_grub_install()
    if not grub_install:
        raise DarkInstuxError(
            "legacy BIOS support needs GRUB for BIOS on this machine "
            "(Debian/Ubuntu: apt install grub-pc-bin; Fedora/AlmaLinux: dnf install grub2-pc-modules grub2-tools), "
            "or build a UEFI-only key with --uefi-only"
        )
    return grub_install


class _Stamp:
    """Cache marker of a stage: its inputs, so a changed input rebuilds it."""

    def __init__(self, path: Path, inputs: dict) -> None:
        self.path = path
        self.inputs = json.dumps(inputs, sort_keys=True)

    def valid(self) -> bool:
        return self.path.is_file() and self.path.read_text() == self.inputs

    def done(self) -> None:
        self.path.write_text(self.inputs)


def build(opts: BuildOptions, runner: Runner | None = None, *, confirm=None) -> BuildResult:
    """Build a key: pull, resolve, stage, sign and write it to a device or image.

    Each expensive stage is cached in the work directory (see the module docstring), so a failed
    build resumes where it stopped. The device is checked before any download and again, with the
    real payload size, before anything is written.

    Args:
        opts: What to build and where to write it.
        runner: Command runner used for every external program. Defaults to a real ``Runner``.
        confirm: Optional callback called with the target device information just before writing.
            Returning a false value cancels the build.

    Returns:
        The build id, the manifest signing fingerprint, the manifest, the target and the problems
        still present in the ``host.yml`` copied to the key.

    Raises:
        DarkInstuxError: On invalid options, missing packages or tools, an unsuitable device, or
            when ``confirm`` declines.
        ProblemsError: If a prerequisite check collects validation problems.
    """
    runner = runner or Runner()
    grub_install = preflight(opts)
    backend = get_backend(opts.distro)
    spec = backend.spec
    release = spec.normalize_release(opts.release)
    image = opts.image_override or spec.image(release)
    check_packages(opts.packages)
    if opts.apt_components:
        if spec.family != "debian":
            raise DarkInstuxError("--apt-components only applies to Debian and Ubuntu")
        bad = [c for c in opts.apt_components if not re.match(r"^[a-z0-9-]+$", c)]
        if bad:
            raise DarkInstuxError(f"invalid archive component(s): {', '.join(bad)}")
    storage_text, storage_source = load_storage_text(opts.storage)

    if opts.device:  # fail before hours of downloads, size is checked again later
        info = guard.check_device(opts.device, runner, allow_fixed=opts.allow_fixed_disk)
        LOG.info("target device: %s", info.describe())

    work = opts.workdir / f"{spec.name}-{release}"
    if opts.rebuild and work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True, exist_ok=True)
    engine = Engine.detect(runner, opts.engine)

    # 1. pull
    LOG.info("[1/6] pulling %s", image)
    ref = engine.pull(image)
    LOG.info("image pinned as %s", ref)

    # 2. rootfs
    rootfs = work / "rootfs.tar.gz"
    stamp = _Stamp(work / "rootfs.stamp", {"ref": ref})
    if not (stamp.valid() and rootfs.is_file()):
        LOG.info("[2/6] exporting the root filesystem")
        tar = work / "rootfs.tar"
        engine.export(ref, tar)
        runner.run(["gzip", "-6", "-f", tar])
        stamp.done()
    else:
        LOG.info("[2/6] root filesystem cached")

    # 3. repo
    baseline = backend.baseline_packages()
    uefi_pkgs = backend.boot_packages("uefi")
    bios_pkgs = [] if opts.uefi_only else backend.boot_packages("bios")
    wanted = list(dict.fromkeys([*baseline, *uefi_pkgs, *opts.packages]))
    repo_out = work / "repo-out"
    stamp = _Stamp(
        work / "repo.stamp",
        {
            "ref": ref,
            "packages": wanted,
            "bios": bios_pkgs,
            "script": backend.resolve_script(),
            "recommends": opts.install_recommends,
            "components": opts.apt_components,
        },
    )
    if not (stamp.valid() and (repo_out / "repo").is_dir()):
        LOG.info("[3/6] resolving %d packages and their dependencies", len(wanted) + len(bios_pkgs))
        if repo_out.exists():
            shutil.rmtree(repo_out)
        repo_out.mkdir()
        engine.run_script(
            ref,
            backend.resolve_script(),
            wanted,
            volumes=[(repo_out, "/out", "Z")],
            env={
                "DARK_INSTUX_BIOS_PACKAGES": " ".join(bios_pkgs),
                "DARK_INSTUX_RECOMMENDS": "true" if opts.install_recommends else "false",
                "DARK_INSTUX_APT_COMPONENTS": " ".join(opts.apt_components),
            },
        )
        if not any((repo_out / "repo").rglob("*.rpm")) and not any((repo_out / "repo").rglob("*.deb")):
            raise DarkInstuxError(
                f"the resolve script produced no packages in {repo_out / 'repo'}; "
                "check its output (rerun with --rebuild)"
            )
        stamp.done()
    else:
        LOG.info("[3/6] repository cached")
    codename = (repo_out / "codename").read_text().strip() if (repo_out / "codename").is_file() else release
    available = frozenset((repo_out / "available-packages.txt").read_text().split())
    missing = [p for p in [*wanted, *bios_pkgs] if p not in available]
    if missing:
        raise DarkInstuxError(f"the repository lacks: {', '.join(missing)}")

    # 4. live
    LOG.info("[4/6] live system")
    live = build_live(engine, runner, opts.workdir / "live", opts.ppr_spec)

    # 5. stage
    LOG.info("[5/6] staging the key")
    build_id = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
    staging = work / "staging"
    if staging.exists():
        shutil.rmtree(staging)
    esp, config, payload = (staging / n for n in ("esp", "config", "payload"))
    for d in (esp, config, payload):
        d.mkdir(parents=True)

    (payload / "live").mkdir()
    _link_or_copy(live.squashfs, payload / "live/filesystem.squashfs")
    _link_or_copy(rootfs, payload / "rootfs.tar.gz")
    _link_tree(repo_out / "repo", payload / "repo")

    payload_bytes = dir_size(payload)
    payload_mib = int(payload_bytes * 1.08 / MIB) + 256 if opts.image else None
    title = opts.title or f"dark-instux {spec.pretty} {release}"
    layout = KeyLayout(build_id=build_id, title=title, payload_mib=payload_mib, bios=not opts.uefi_only)
    stage_esp(esp, live, layout.grub_cfg(), build_id)

    manifest = mf.Manifest(
        build_id=build_id,
        created=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        dark_instux_version=dark_instux.__version__,
        distro=spec.name,
        family=spec.family,
        release=release,
        codename=codename,
        image=image,
        image_ref=ref,
        packages_baseline=baseline,
        packages_requested=list(opts.packages),
        packages_uefi=uefi_pkgs,
        packages_bios=bios_pkgs,
        install_recommends=opts.install_recommends,
        apt_components=list(opts.apt_components),
        pmbr_boot_flag=opts.pmbr_boot_flag,
        storage_source=storage_source,
        storage_sha256="",
        partitions={
            "esp": layout.esp_partuuid,
            "config": layout.config_partuuid,
            "payload": layout.payload_partuuid,
        },
    )
    (config / "storage.yml").write_text(storage_text)
    manifest.storage_sha256 = sha256_file(config / "storage.yml")
    (config / "certs").mkdir()
    (config / "keys").mkdir()
    if opts.host:
        shutil.copyfile(opts.host, config / "host.yml")
        for sub in ("certs", "keys"):
            src = opts.host.parent / sub
            if src.is_dir():
                shutil.copytree(src, config / sub, dirs_exist_ok=True)
    else:
        (config / "host.yml").write_text(HOST_TEMPLATE)
    (payload / "dark-instux").mkdir()
    manifest.files = mf.checksum_payload(payload)
    (payload / mf.MANIFEST).write_text(manifest.to_json())
    key = opts.signing_key or mf.generate_signing_key(opts.workdir / "signing", runner)
    fingerprint = mf.sign(payload, key, runner)
    KeyInfo(
        build_id=build_id,
        distro=spec.name,
        family=spec.family,
        release=release,
        codename=codename,
        created=manifest.created,
        dark_instux_version=dark_instux.__version__,
        signing_fingerprint=fingerprint,
        packages=available,
    ).write(config)
    (config / "dark-instux/logs").mkdir(parents=True, exist_ok=True)
    (config / "README.txt").write_text(_config_readme(spec.pretty, release, build_id, fingerprint, layout.bios))

    host_problems: list[str] = []
    try:
        validate_config(config / "host.yml")
    except ProblemsError as exc:
        host_problems = [str(p) for p in exc.problems]

    # 6. write
    target = str(opts.device or opts.image)
    if opts.device:
        info = guard.check_device(
            opts.device,
            runner,
            needed_bytes=layout.min_device_bytes(int(payload_bytes * 1.08) + 256 * MIB),
            allow_fixed=opts.allow_fixed_disk,
        )
        if confirm is not None and not confirm(info):
            raise DarkInstuxError("cancelled: nothing was written")
    LOG.info("[6/6] writing %s (%s of payload)", target, human(payload_bytes))
    image_bytes = layout.image_bytes() if opts.image else None
    with block_device(target, runner, image_bytes=image_bytes) as dev:
        write_key(dev, layout, staging, runner, grub_install=grub_install, pmbr_boot_flag=opts.pmbr_boot_flag)
    LOG.info("key %s written to %s; manifest signed by %s", build_id, target, fingerprint)
    return BuildResult(build_id, fingerprint, manifest, target, host_problems)


def _same_fs(a: Path, b: Path) -> bool:
    """Tell whether two paths live on the same filesystem (so hard links work)."""
    try:
        return a.stat().st_dev == b.stat().st_dev
    except OSError:
        return False


def _link_or_copy(src: Path, dst: Path) -> None:
    """Hard-link ``src`` to ``dst`` when they share a filesystem, copy it otherwise."""
    if _same_fs(src, dst.parent):
        os.link(src, dst)
    else:
        shutil.copyfile(src, dst)


def _link_tree(src: Path, dst: Path) -> None:
    """Recreate the directory tree ``src`` under ``dst`` with hard links or copies of the files."""
    for p in sorted(src.rglob("*")):
        rel = p.relative_to(src)
        if p.is_dir():
            (dst / rel).mkdir(parents=True, exist_ok=True)
        elif p.is_file():
            (dst / rel).parent.mkdir(parents=True, exist_ok=True)
            _link_or_copy(p, dst / rel)


def _config_readme(pretty: str, release: str, build_id: str, fingerprint: str, bios: bool) -> str:
    """Render the README.txt placed on the CONFIG partition.

    Args:
        pretty: Human readable distribution name.
        release: Distribution release.
        build_id: Identifier of this build.
        fingerprint: Fingerprint of the manifest signing key.
        bios: Whether the key also boots legacy BIOS machines.

    Returns:
        The text of the README.
    """
    modes = "UEFI (Secure Boot on or off) and legacy BIOS" if bios else "UEFI only (built with --uefi-only)"
    return f"""\
dark-instux key -- {pretty} {release}
build {build_id}
manifest signing key {fingerprint}
boots: {modes}

1. Edit host.yml (and storage.yml if needed). Put CA certificates in certs/
   and repository keys in keys/.
2. Check it:   dark-instux validate host.yml
3. Boot the target machine from this key. The installed system boots the way
   the key was booted: UEFI or legacy BIOS (on machines that offer both, the
   boot menu lists the key twice, e.g. "UEFI: SanDisk" and "SanDisk").
   With install.mode: check the key only reports the disks it would use
   (dark-instux/preflight.json, including "boot_mode") and powers off.
   With install.mode: install it installs, then
     - UEFI: reboots into the new system by itself;
     - legacy BIOS: asks you to remove the key, and restarts once it is removed.

Results are written in dark-instux/: status.json, preflight.json, logs/.
After a successful install dark-instux/DONE exists and the key no longer installs;
delete that file to install the same host again.
"""
