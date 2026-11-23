"""Command line entry point: ``dark-instux <command>``.

Exit codes: 0 success, 1 invalid configuration, disk or manifest problem,
2 build or installation failed, 3 cancelled, 64 usage error.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from dark_instux import __version__
from dark_instux.config import boot_modes, validate_config
from dark_instux.config.edit import set_disk_in_file
from dark_instux.config.template import HOST_TEMPLATE, storage_profile, storage_profiles
from dark_instux.disks.inventory import list_disks
from dark_instux.disks.matchers import STRING_FIELDS, matcher_from_scan
from dark_instux.disks.resolve import resolve_aliases
from dark_instux.distro import BACKENDS
from dark_instux.errors import DarkInstuxError, ProblemsError

EXIT_OK = 0
EXIT_INVALID = 1
EXIT_FAILED = 2
EXIT_CANCELLED = 3
EXIT_USAGE = 64


def _print_problems(exc: ProblemsError) -> None:
    """Print the problems carried by a ``ProblemsError`` on standard error, one per line."""
    print(f"{len(exc.problems)} problem(s) found:", file=sys.stderr)
    for problem in exc.problems:
        print(f"  - {problem}", file=sys.stderr)


def cmd_validate(args: argparse.Namespace) -> int:
    """Run ``dark-instux validate``: check a ``host.yml`` and the storage recipe it points to.

    Args:
        args: Parsed arguments; ``args.host`` is the path to ``host.yml``.

    Returns:
        ``EXIT_OK`` if the configuration is valid, ``EXIT_INVALID`` otherwise.
    """
    try:
        host, recipe = validate_config(args.host)
    except ProblemsError as exc:
        _print_problems(exc)
        return EXIT_INVALID
    modes = " and ".join({"uefi": "UEFI", "bios": "legacy BIOS"}[m] for m in boot_modes(recipe))
    print(f"OK: {host.fqdn}, {len(host.storage.disks)} disk alias(es), mode {host.mode}, boots: {modes}")
    if host.mode == "check":
        print("note: install.mode is 'check': the key will only report the disks it would use")
    return EXIT_OK


def cmd_disks(args: argparse.Namespace) -> int:
    """Run ``dark-instux disks``: list the disks, optionally resolving the aliases of a ``host.yml``.

    Args:
        args: Parsed arguments (``host``, ``exclude`` and ``json``).

    Returns:
        ``EXIT_OK``, or ``EXIT_INVALID`` if the disks cannot be listed or an alias cannot be resolved.
    """
    try:
        disks = list_disks()
    except DarkInstuxError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_INVALID
    mapping: dict[str, str] = {}
    if args.host:
        try:
            host, _ = validate_config(args.host)
            resolved = resolve_aliases(host.storage.disks, disks, exclude=args.exclude)
        except ProblemsError as exc:
            _print_problems(exc)
            return EXIT_INVALID
        mapping = {alias: disk.path for alias, disk in resolved.items()}
    if args.json:
        print(json.dumps({"disks": [vars(d) for d in disks], "aliases": mapping}, indent=2))
    else:
        for disk in disks:
            print(disk.describe())
        for alias, path in sorted(mapping.items()):
            print(f"{alias} -> {path}")
    return EXIT_OK


def cmd_set_disk(args: argparse.Namespace) -> int:
    """Run ``dark-instux set-disk``: turn a scanned barcode into a disk matcher.

    The scanned text comes from ``--scan`` or from standard input. The matcher is printed, or written
    into ``host.yml`` when ``--write`` is given.

    Args:
        args: Parsed arguments (``alias``, ``field``, ``scan`` and ``write``).

    Returns:
        ``EXIT_OK``, ``EXIT_USAGE`` for an unusable scan, or ``EXIT_INVALID`` if ``host.yml`` cannot be updated.
    """
    if args.scan is None and sys.stdin.isatty():
        print(
            f"scan the barcode of {args.alias} (or type the {args.field}), then Enter:",
            file=sys.stderr,
        )
    scanned = args.scan if args.scan is not None else sys.stdin.readline()
    try:
        pattern = matcher_from_scan(scanned)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if args.write:
        try:
            set_disk_in_file(args.write, args.alias, args.field, pattern)
        except (DarkInstuxError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_INVALID
        print(f"{args.write}: storage.disks.{args.alias} = {{{args.field}: '{pattern}'}}")
        return EXIT_OK
    quoted = pattern.replace("'", "''")  # YAML single quotes: no escapes except ''
    print(f"{args.alias}: {{{args.field}: '{quoted}'}}")
    return EXIT_OK


def cmd_template(args: argparse.Namespace) -> int:
    """Run ``dark-instux template``: print the ``host.yml`` template or a stock storage profile.

    Args:
        args: Parsed arguments; ``args.profile`` selects a storage profile instead of the template.

    Returns:
        ``EXIT_OK``, or ``EXIT_USAGE`` if the profile does not exist.
    """
    if args.profile:
        try:
            print(storage_profile(args.profile), end="")
        except FileNotFoundError:
            print(f"unknown profile; available: {', '.join(storage_profiles())}", file=sys.stderr)
            return EXIT_USAGE
    else:
        print(HOST_TEMPLATE, end="")
    return EXIT_OK


def cmd_profiles(args: argparse.Namespace) -> int:
    """Run ``dark-instux profiles``: list the stock storage profiles with their first comment line."""
    for name in storage_profiles():
        first = storage_profile(name).splitlines()[0].lstrip("# ")
        print(f"{name:14} {first}")
    return EXIT_OK


def cmd_verify(args: argparse.Namespace) -> int:
    """Run ``dark-instux verify``: check a mounted PAYLOAD partition against its signed manifest.

    Args:
        args: Parsed arguments; ``args.payload`` is the mount point of the PAYLOAD partition.

    Returns:
        ``EXIT_OK`` if the signature and all checksums match, ``EXIT_INVALID`` otherwise.
    """
    from dark_instux import manifest as mf
    from dark_instux.runner import Runner

    try:
        m = mf.verify(args.payload, Runner())
    except ProblemsError as exc:
        _print_problems(exc)
        return EXIT_INVALID
    print(f"OK: build {m.build_id}, {m.distro} {m.release}, {len(m.files)} files verified")
    return EXIT_OK


def _setup_cli_logging(verbose: bool) -> None:
    """Configure logging for the command line.

    Args:
        verbose: Show debug output, with logger names, including the output of every command run.
    """
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(levelname).1s %(name)s: %(message)s" if verbose else "%(message)s",
    )
    if not verbose:
        logging.getLogger("dark_instux.run").setLevel(logging.WARNING)


def cmd_build(args: argparse.Namespace) -> int:
    """Run ``dark-instux build``: build a key and write it to a device or an image.

    Args:
        args: Parsed arguments, see ``build_parser`` for the options.

    Returns:
        ``EXIT_OK`` on success, ``EXIT_CANCELLED`` if the user declined, ``EXIT_FAILED`` on any other
        failure, or 130 on interruption.
    """
    from dark_instux.builder import BuildOptions, build, read_package_list

    _setup_cli_logging(args.verbose)
    packages = list(args.package)
    for f in args.packages_file:
        packages += read_package_list(f)
    opts = BuildOptions(
        distro=args.distro,
        release=args.release,
        storage=args.storage,
        device=args.device,
        image=Path(args.image) if args.image else None,
        packages=packages,
        host=Path(args.host) if args.host else None,
        workdir=Path(args.workdir),
        engine=args.engine,
        image_override=args.container_image,
        signing_key=Path(args.signing_key) if args.signing_key else None,
        ppr_spec=args.py_part_recipe,
        allow_fixed_disk=args.allow_fixed_disk,
        rebuild=args.rebuild,
        uefi_only=args.uefi_only,
        pmbr_boot_flag=args.pmbr_boot_flag,
        install_recommends=args.install_recommends,
        apt_components=[c for c in (args.apt_components or "").replace(",", " ").split() if c],
    )

    def confirm(info) -> bool:
        """Ask the user to type YES before the device is erased, unless ``--yes`` was given."""
        if args.yes:
            return True
        print(f"\nALL DATA on {info.describe()} will be destroyed.", file=sys.stderr)
        try:
            return input("Type YES to continue: ").strip() == "YES"
        except EOFError:
            return False

    try:
        result = build(opts, confirm=confirm)
    except ProblemsError as exc:
        _print_problems(exc)
        return EXIT_FAILED
    except DarkInstuxError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_CANCELLED if str(exc).startswith("cancelled") else EXIT_FAILED
    except KeyboardInterrupt:
        return 130
    print(f"\nKey written: {result.target}")
    print(f"  build              {result.build_id}")
    print(f"  {result.manifest.distro} {result.manifest.release} ({result.manifest.image_ref})")
    print(f"  signing key        {result.fingerprint}")
    if result.problems_in_host:
        print("\nhost.yml on the key still needs editing:")
        for p in result.problems_in_host:
            print(f"  - {p}")
    print("\nNext: edit CONFIG/host.yml, then run: dark-instux validate <CONFIG>/host.yml")
    return EXIT_OK


def cmd_install(args: argparse.Namespace) -> int:
    """Run ``dark-instux install``: run the installer from the live system.

    Args:
        args: Parsed arguments (``config``, ``payload``, ``target``, ``after`` and ``skip_verify``).

    Returns:
        The installer exit code, or ``EXIT_FAILED`` if it raised an error.
    """
    from dark_instux.installer.main import InstallOptions, install_main

    opts = InstallOptions(
        config=Path(args.config) if args.config else None,
        payload=Path(args.payload) if args.payload else None,
        target=Path(args.target),
        after=args.after,
        verify=not args.skip_verify,
    )
    try:
        return install_main(opts)
    except DarkInstuxError as exc:
        print(f"dark-instux install: {exc}", file=sys.stderr)
        return EXIT_FAILED


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser with all the sub-commands.

    Returns:
        The parser; each sub-command stores its handler in ``func``.
    """
    parser = argparse.ArgumentParser(prog="dark-instux", description=__doc__.splitlines()[0])
    parser.add_argument("--version", action="version", version=f"dark-instux {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("build", help="build a USB key (root)")
    p.add_argument("--distro", required=True, choices=sorted(BACKENDS))
    p.add_argument("--release", help="release to install (default: the current one per distro)")
    p.add_argument(
        "--storage",
        required=True,
        help=f"storage.yml file or profile ({', '.join(storage_profiles())})",
    )
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument("--device", help="USB key to write, e.g. /dev/sdX (all data is lost)")
    target.add_argument("--image", help="write a disk image file instead of a device")
    p.add_argument("--package", "-p", action="append", default=[], help="extra package (repeatable)")
    p.add_argument("--packages-file", action="append", default=[], help="file with one package per line")
    p.add_argument("--host", help="prefilled host.yml to put on the key (default: the template)")
    p.add_argument("--workdir", default="/var/tmp/dark-instux", help="cache directory (default: %(default)s)")
    p.add_argument("--engine", choices=("podman", "docker"), help="container engine (default: podman if found)")
    p.add_argument("--container-image", help="override the distro container image")
    p.add_argument("--signing-key", help="ed25519 private key to sign the manifest (default: one per workdir)")
    p.add_argument("--py-part-recipe", default=None, help="pip spec for py_part_recipe in the live system")
    p.add_argument("--allow-fixed-disk", action="store_true", help="allow a non-removable target device")
    p.add_argument("--uefi-only", action="store_true", help="no legacy BIOS support (key and installed systems)")
    p.add_argument(
        "--install-recommends",
        action="store_true",
        help="also install recommended packages (apt Recommends, dnf weak deps): use it for desktops",
    )
    p.add_argument(
        "--apt-components",
        metavar="LIST",
        help="Debian/Ubuntu archive components, e.g. main,contrib,non-free-firmware (default: the image's)",
    )
    p.add_argument(
        "--pmbr-boot-flag",
        action="store_true",
        help="mark the MBR entry active, for old BIOSes that ignore the key (BIOS installs: the disks too)",
    )
    p.add_argument("--rebuild", action="store_true", help="ignore the cache for this distro/release")
    p.add_argument("--yes", "-y", action="store_true", help="do not ask before writing the device")
    p.add_argument("--verbose", "-v", action="store_true")
    p.set_defaults(func=cmd_build)

    p = sub.add_parser("validate", help="check host.yml and the storage recipe it points to")
    p.add_argument("host", help="path to host.yml (on the key: the CONFIG partition)")
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("set-disk", help="turn a scanned barcode into a disk matcher")
    p.add_argument("alias", help="alias name, for example slot-1-disk-1")
    p.add_argument("--field", choices=STRING_FIELDS, default="serial")
    p.add_argument("--scan", help="scanned text; read from standard input when omitted")
    p.add_argument("--write", metavar="HOST_YML", help="update this host.yml in place")
    p.set_defaults(func=cmd_set_disk)

    p = sub.add_parser("disks", help="list disks, and resolve the aliases of a host.yml")
    p.add_argument("--host", help="host.yml whose aliases should be resolved")
    p.add_argument("--exclude", action="append", default=[], help="device path to ignore")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=cmd_disks)

    p = sub.add_parser("template", help="print the host.yml template or a storage profile")
    p.add_argument("--profile", help="print this storage profile instead")
    p.set_defaults(func=cmd_template)

    p = sub.add_parser("profiles", help="list the stock storage profiles")
    p.set_defaults(func=cmd_profiles)

    p = sub.add_parser("verify", help="verify a mounted PAYLOAD partition against its signed manifest")
    p.add_argument("payload", help="mount point of the PAYLOAD partition")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("install", help="run the installer (live system; root)")
    p.add_argument("--config", help="CONFIG directory (default: found from the kernel command line)")
    p.add_argument("--payload", help="PAYLOAD directory (with --config)")
    p.add_argument("--target", default="/target")
    p.add_argument("--after", choices=("auto", "reboot", "poweroff", "remove-key", "none"), default="auto")
    p.add_argument("--skip-verify", action="store_true", help="skip the payload checksums (debugging)")
    p.set_defaults(func=cmd_install)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Command line entry point.

    Args:
        argv: Arguments to parse; defaults to ``sys.argv[1:]``.

    Returns:
        The process exit code.
    """
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else EXIT_USAGE
        return EXIT_OK if code == 0 else EXIT_USAGE
    if getattr(args, "py_part_recipe", "x") is None:
        from dark_instux.media.live import DEFAULT_PPR

        args.py_part_recipe = DEFAULT_PPR
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
