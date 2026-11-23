# dark-instux developer guide

This guide explains how dark-instux is put together, how to work on it, and how to extend it: a new
`host.yml` field, a new installer step, a new distribution. For using dark-instux, see
[README.md](README.md); for the exact contents of a key and its build and boot sequence, see
[docs/key-anatomy.md](docs/key-anatomy.md). Two end-to-end tutorials double as manual acceptance
tests, each with its files in `examples/tutorials/` and QEMU commands:
[docs/tutorials/podman-server-anssi.md](docs/tutorials/podman-server-anssi.md) (UEFI, 4 disks,
RAID 1, ESP on RAID, hardened `noexec` mounts) and
[docs/tutorials/xfce-laptop-bios.md](docs/tutorials/xfce-laptop-bios.md) (SeaBIOS, LVM,
`--install-recommends`, `--apt-components`, NetworkManager).

---

## Contents

1. [Getting started](#getting-started)
2. [Architecture](#architecture)
3. [Repository layout](#repository-layout)
4. [Core building blocks](#core-building-blocks)
5. [Configuration (config/)](#configuration-config)
6. [Disk matching (disks/)](#disk-matching-disks)
7. [The builder](#the-builder)
8. [The live system](#the-live-system)
9. [The manifest](#the-manifest)
10. [The installer](#the-installer)
11. [Distribution backends](#distribution-backends)
12. [Testing](#testing)
13. [Testing a real key in QEMU](#testing-a-real-key-in-qemu)
14. [Debugging](#debugging)
15. [Recipes: common changes](#recipes-common-changes)
16. [Conventions](#conventions)
17. [Known gaps](#known-gaps)

---

## Getting started

```sh
git clone <this repository> dark-instux && cd dark-instux
uv sync                                   # .venv with pyyaml, pytest, ruff
uv run pytest                             # ~100 tests, under a second, no root needed
uv run ruff check . && uv run ruff format --check .
uv run dark-instux --help
uv build                                  # sdist + wheel in dist/ (uv's own build backend)
```

Python 3.10 or newer. The only runtime dependency is PyYAML, on purpose: the installer runs from
the live system, offline, with Debian's Python packages (`python3-yaml`, `python3-parted`).

py_part_recipe is **not** a dependency of the package. The live system installs it; on a
workstation it is optional (`validate` uses its validator when it is importable). To run the test
that checks the stock profiles against it:

```sh
uv pip install py-part-recipe   # needs libparted-dev to build pyparted
uv run pytest -k py_part_recipe
```

---

## Architecture

dark-instux is two programs and one carrier. They share the configuration, disk matching, distro
backends and manifest code.

```mermaid
flowchart LR
    subgraph Builder["Builder: dark-instux build (workstation, root, online)"]
        direction TB
        BCLI["cli.py"] --> BLD["builder.py"]
        BLD --> ENG["media/container.py"]
        BLD --> LIVE["media/live.py"]
        BLD --> LAY["media/layout.py"]
        BLD --> WR["media/writer.py + guard.py"]
    end
    subgraph Shared["Shared core"]
        direction TB
        CFG["config/"]
        DSK["disks/"]
        DIS["distro/"]
        MAN["manifest/"]
        RUN["runner.py, util.py, errors.py"]
    end
    subgraph Installer["Installer: dark-instux install (live system, root, offline)"]
        direction TB
        MAIN["installer/main.py"] --> PIPE["installer/pipeline.py"]
        PIPE --> SYS["installer/system.py"]
        PIPE --> PPR["py_part_recipe (subprocess)"]
    end
    Builder -- "uses" --> Shared
    Installer -- "uses" --> Shared
    WR -- "writes" --> KEY[("USB key")]
    KEY -- "boots" --> MAIN
```

Three design rules explain most of the code:

1. **Resolve with the distribution's own tools, never in Python.** Package dependencies are
   resolved by apt or dnf inside the distribution's container image. The installer then replays
   the same commands (full upgrade, then install) against the local copy, so the downloaded set is
   exactly what it needs.
2. **Nothing touches a target disk before preflight passes.** Every check that can run early runs
   in preflight: signature, checksums, configuration, disk resolution, wipe policy.
3. **Every external command goes through a `Runner`.** That is what makes the whole installer
   testable without root, disks or a distribution.

---

## Repository layout

```
dark-instux/
├── pyproject.toml            uv project, ruff and pytest settings, entry point dark-instux = dark_instux.cli:main
├── README.md                 user guide
├── DEVELOPMENT.md            this file
├── examples/                 host.yml, storage.yml, certs/ used by the tests and the docs
├── src/dark_instux/
│   ├── cli.py                argparse commands and exit codes
│   ├── errors.py             Problem, ProblemsError and subclasses
│   ├── runner.py             Runner, ChrootRunner, FakeRunner, CommandError
│   ├── util.py               sha256, atomic_write, walk_files, Target (paths inside /target)
│   ├── builder.py            dark-instux build pipeline
│   ├── config/
│   │   ├── host.py           host.yml models and loader (reports every problem)
│   │   ├── storage.py        storage.yml alias checks and substitution
│   │   ├── keyinfo.py        CONFIG/dark-instux/key.json + available-packages.txt
│   │   ├── edit.py           comment-preserving edit for set-disk --write
│   │   ├── template.py       host.yml template, access to stock profiles
│   │   └── __init__.py       validate_config(): everything validate and preflight check
│   ├── disks/
│   │   ├── model.py          Disk
│   │   ├── matchers.py       matcher parsing, regex fullmatch, scan escaping
│   │   ├── inventory.py      lsblk + /dev/disk/by-id
│   │   └── resolve.py        alias -> exactly one disk, wipe policy
│   ├── distro/
│   │   ├── base.py           Backend interface, shared steps, BootInfo, DistroSpec
│   │   ├── debian.py         Debian, Ubuntu
│   │   ├── redhat.py         AlmaLinux, Fedora
│   │   ├── network.py        networkd / netplan / NetworkManager renderers
│   │   └── __init__.py       registry: get_backend()
│   ├── manifest/__init__.py  Manifest, checksums, ssh-keygen signing
│   ├── media/
│   │   ├── container.py      Engine: pull by digest, export, run scripts
│   │   ├── layout.py         KeyLayout (partitions, ids, grub.cfg, cmdline), BootArgs
│   │   ├── live.py           live system build, ESP staging
│   │   ├── guard.py          refuse unsafe target devices
│   │   └── writer.py         partition, format, copy, read back and verify
│   ├── installer/
│   │   ├── main.py           entry point: find the key, logging, reboot/poweroff
│   │   ├── pipeline.py       Context, Status, the stages, run()
│   │   └── system.py         findmnt, sysfs ESP lookup, chroot mounts, efibootmgr
│   └── profiles/*.yml        stock storage profiles (package data)
└── tests/
    ├── conftest.py           HOST_YML, STORAGE_YML, fake disks
    ├── fakes.py              FakeMachine (simulated target), fake_sys (sysfs tree)
    └── test_*.py
```

---

## Core building blocks

### Runner, ChrootRunner, FakeRunner

```mermaid
classDiagram
    class Runner {
        +run(argv, check, capture, input, env, cwd) Result
        +output(argv) str
    }
    class ChrootRunner {
        +base: Runner
        +root: str
        +run(argv) Result
        +sh(script) Result
    }
    class FakeRunner {
        +calls: list
        +handlers: dict
        +commands() list
        +chroot_commands() list
    }
    class FakeMachine
    Runner <|-- FakeRunner
    FakeRunner <|-- FakeMachine
    ChrootRunner --> Runner : wraps
```

- `Runner.run()` logs the command line, streams its output into the log line by line (a long
  `apt-get` is visible live), and raises `CommandError` (with the last 15 lines of output) on a
  non-zero exit unless `check=False`. `capture=True` keeps stderr separate and returns stdout.
- `ChrootRunner` prefixes `chroot ROOT /usr/bin/env -i` with a clean environment
  (`DEBIAN_FRONTEND=noninteractive`, `LANG=C.UTF-8`, a fixed `PATH`). Backends receive one and never
  build chroot commands themselves.
- `FakeRunner` records every call. `handlers` maps a command prefix tuple to a fixed stdout, an exit
  code, a `Result` or a function; the longest matching prefix wins.

### Target

`util.Target(root)` reads and writes paths *inside* the installed system: `t.write("/etc/hostname",
...)` writes `/target/etc/hostname` atomically with a mode. Backends use it for every file, so the
tests only need a temporary directory.

### Problems, not exceptions one at a time

Validation collects `Problem(path, message)` objects and raises one `ProblemsError` subclass
(`ConfigError`, `DiskResolutionError`, `ManifestError`, `DeviceRefused`) holding all of them. The
admin sees every mistake in one run, each with its location (`storage.disks.os-disk: matches no
disk`). Follow this pattern for any new check.

---

## Configuration (config/)

```mermaid
flowchart LR
    H["host.yml"] --> LH["loads_host()"]
    LH --> HC["HostConfig"]
    S["storage.yml"] --> LS["loads_storage()"]
    HC --> CS["check_storage(): aliases, / and ESP"]
    LS --> CS
    CS --> PPR["py_part_recipe validator (optional)"]
    HC --> CF["check_files(): certs, repo keys"]
    KI["key.json + available-packages.txt"] --> CK["check_against_key()"]
    HC --> CK
    PPR & CF & CK --> VC["validate_config(): one ConfigError with every problem"]
```

- `config/host.py` uses plain frozen dataclasses and a small `_Reader` that records problems
  (unknown keys, missing keys, wrong types, invalid values) instead of raising. pydantic was left
  out to keep the live system's dependencies to what Debian packages.
- Paths in `host.yml` are relative to its directory, which on a key is the CONFIG partition.
- `validate_config()` is the single entry point. `dark-instux validate` calls it on a workstation and
  the installer's preflight calls it on the target, so both enforce the same rules.
- `storage.substitute_devices()` replaces aliases by device paths in a copy of the recipe; any
  `devices:` entry starting with `/dev/` is kept literally.

---

## Disk matching (disks/)

- `inventory.parse_lsblk()` turns `lsblk --json --bytes` into `Disk` objects, coping with old and
  new lsblk output (booleans as `"1"` or `true`, padded strings). `has_data` is true when the disk
  has a partition table, a file system signature or children.
- `matchers.parse_matcher()` compiles a matcher. String fields use `re.fullmatch` on
  `normalize(value)` (whitespace collapsed, casefolded), so a typo cannot match a longer serial.
- `resolve.resolve_aliases()` filters out excluded devices (the boot key) and non-disk kinds, then
  requires exactly one match per alias and no shared disk, reporting all problems together.

---

## The builder

`builder.build()` runs six stages. Stages 2 and 3 are cached in
`WORKDIR/<distro>-<release>/` with a stamp file holding the stage's inputs as JSON (image digest,
package list, resolve script): change an input and the stage runs again.

```mermaid
sequenceDiagram
    participant B as builder.build()
    participant E as Engine (podman/docker)
    participant C as Distro container
    participant L as live.build_live()
    participant W as writer.write_key()
    B->>B: preflight (root, tools, target device guard)
    B->>E: 1. pull image, read digest
    B->>E: 2. create + export -> rootfs.tar -> gzip
    B->>C: 3. resolve script (stdin) with packages, /out mounted
    C-->>B: repo/, available-packages.txt, codename
    B->>L: 4. live system (cached in WORKDIR/live)
    L-->>B: vmlinuz, initrd, squashfs, shim, grub
    B->>B: 5. stage esp/ config/ payload/, manifest, sign, key.json
    B->>W: 6. partition, format, copy, read back, verify
```

Details worth knowing:

- **Images are used by digest.** `Engine.pull()` returns `repo@sha256:...`; the rootfs export and
  the package resolution both use that reference, and the manifest records it.
- **Resolve scripts** live in the backends (`RESOLVE_SCRIPT`). They run with `/bin/sh -s` and get
  the packages as arguments. Their contract: leave `/out/repo/` (an indexed repository),
  `/out/available-packages.txt` (installed in the image + in the repository) and `/out/codename`.
  Index tools (`apt-utils`, `createrepo_c`) are installed *after* the downloads so they never end
  up on the key.
- **Staging** hard-links from the cache when it is on the same file system (`_link_or_copy`), so
  staging a multi-GB payload is instant.
- **The key layout** (`media/layout.py`) generates per-build PARTUUIDs and FAT serials. The kernel
  command line carries them (`dark_instux.config=`, `dark_instux.payload=`), and GRUB finds CONFIG by its
  FAT serial for the reinstall guard.
- **Writing** (`media/writer.py`) is the same for a device and an image: an image is attached with
  `losetup --partscan`. Unless the build is `--uefi-only`, the key also gets GRUB for legacy BIOS:
  `install_bios_grub()` runs the **workstation's** `grub-install --target=i386-pc` (or
  `grub2-install`), which writes the MBR boot code, the core image into partition 4 and the
  modules onto the ESP (`find_bios_grub_install()` checks for `/usr/lib/grub/i386-pc` in
  `preflight`). Its version does not matter: BIOS GRUB only reads the menu and loads the live
  kernel. `--pmbr-boot-flag` then marks the protective MBR entry active
  (`set_pmbr_boot_flag()`). Finally the payload is unmounted, remounted read-only and checked
  against the manifest, so what is verified is what was read back from the key.
- **Boot loader packages for both modes**: the build resolves the baseline, the UEFI set
  (`boot_packages("uefi")`) and, unless `--uefi-only`, the BIOS set (`boot_packages("bios")`,
  passed to the resolve script as `DARK_INSTUX_BIOS_PACKAGES` and downloaded in a separate pass
  because `grub-pc` conflicts with the UEFI GRUB packages on Debian). The manifest records them as
  `packages_uefi` and `packages_bios`; an empty `packages_bios` means a UEFI-only key.

---

## The live system

`media/live.py` builds one Debian live system, shared by every target distribution and cached in
`WORKDIR/live/`.

1. A `debian:trixie` container installs the kernel, `live-boot`, Python with `python3-parted` and
   `python3-yaml`, the disk tools, `efibootmgr`, `openssh-client` (manifest verification) and the
   signed `shim` and `grub`.
2. py_part_recipe is pip-installed with `--no-deps --target /opt/dark-instux/lib`, and a copy of the
   `dark-instux` package is copied next to it.
3. The container is exported and extracted on the host, `customize()` adds the systemd unit
   `dark-instux-install.service`, the `/usr/local/sbin/dark-instux` wrapper, a root autologin on tty2 and
   masks the getty on tty1 (the installer's console).
4. `mksquashfs` packs it; the kernel, initrd, shim and GRUB are copied out for the ESP.

The live cache is keyed on a fingerprint of its inputs (`live_fingerprint()`: base image, package
list, build script, py_part_recipe spec and **the dark-instux source code**), stored in
`WORKDIR/live/out/stamp`. Changing installer code therefore rebuilds the live system on the next
build. `--py-part-recipe` defaults to `DEFAULT_PPR` in `media/live.py`, pinned to an exact
py-part-recipe release from PyPI (`py-part-recipe==0.2.1`) so keys are reproducible. Changing it
rebuilds the live system.

The ESP holds `EFI/BOOT/BOOTX64.EFI` (shim), `grubx64.efi`, and `grub.cfg` in `EFI/BOOT`,
`EFI/debian`, `boot/grub` and `boot/grub2`. UEFI: Debian's signed GRUB has a built-in prefix of
`/EFI/debian`, so that copy is the one read. Legacy BIOS: GRUB installed by `grub-install` reads
`boot/grub/grub.cfg`, by `grub2-install` `boot/grub2/grub.cfg`. All copies are the same menu; its
reinstall guard branches on `$grub_platform` (`efi`: `exit` to the firmware; `pc`: ask to remove
the key, then `reboot`).

---

## The manifest

`PAYLOAD/dark-instux/manifest.json` records the build (id, distro, release, image digest, packages,
storage source and checksum, partition ids) and the SHA-256 of every file under `rootfs.tar.gz`,
`repo/` and `live/`.

It is signed with `ssh-keygen -Y sign -n dark-instux` using an ed25519 key: the signature
(`manifest.json.sig`) and an `allowed_signers` file go next to it, and `ssh-keygen -Y verify`
checks it. This avoids GnuPG on both sides. The builder makes one key per work directory unless
`--signing-key` is given.

The local repository is not signed separately: its metadata is covered by the manifest checksums.
On the target apt uses it with `[trusted=yes]` and dnf with `repo_gpgcheck=0`, but dnf keeps
`gpgcheck=1` with the keys the distribution's own `.repo` files list (Fedora 45 enforces RPM
signatures).

---

## The installer

### Start-up

`dark-instux-install.service` runs `dark-instux install` when the kernel command line has `dark_instux.build`.
`installer/main.py`:

1. parses `dark_instux.*` from `/proc/cmdline` (`BootArgs`); `dark_instux.mode=shell` exits immediately;
2. mounts CONFIG read-write and finds or mounts PAYLOAD read-only, by PARTUUID;
3. finds the key's disk (`lsblk PKNAME`) and excludes it from disk matching;
4. logs to the console and to `CONFIG/dark-instux/logs/install-<time>.log`;
5. runs the pipeline, then: `done` in UEFI mode reboots; `done` in BIOS mode shows "remove the
   USB key" and restarts when the key disappears (`wait_for_key_removal_then_reboot()`, which only
   uses memory and `/dev`, because the live system's files leave with the key); `checked` powers
   off; `failed` stays up with a banner.

For manual runs: `dark-instux install --config DIR --payload DIR --target /target --after none`.

### Pipeline

```mermaid
stateDiagram-v2
    [*] --> preflight
    preflight --> checked: install.mode is check
    preflight --> partition
    partition --> mount_unpack
    mount_unpack --> prepare_chroot
    prepare_chroot --> packages
    packages --> configure
    configure --> admin
    admin --> boot
    boot --> repositories
    repositories --> finish
    finish --> done
    checked --> [*]: power off
    done --> [*]: reboot
    preflight --> failed: any error
    partition --> failed
    packages --> failed
    boot --> failed
    failed --> [*]: stay up, nothing more
```

| Stage | Function | Does |
| --- | --- | --- |
| `preflight` | `stage_preflight` | Boot mode (`detect_boot_mode()`: `/sys/firmware/efi`), signature and checksums, `validate_config` with that mode, inventory, alias resolution, wipe policy; writes `preflight.json` (even on failure) |
| `partition` | `stage_partition` | Substitutes aliases, writes `recipe.yml`, runs `py_part_recipe apply --yes`, copies the report to CONFIG |
| `mount-unpack` | `stage_mount_and_unpack` | `py_part_recipe mount`, extracts `rootfs.tar.gz` with numeric owners, xattrs and ACLs |
| `prepare-chroot` | `stage_prepare_chroot` | fstab, mdadm.conf, `BootInfo`, chroot mounts, `backend.prepare()`, `backend.setup_local_repo()` |
| `packages` | `stage_packages` | `backend.install_packages()` with baseline + requested + `packages.extra` |
| `configure` | `stage_configure` | identity, timezone, locale, keyboard, NTP, CA certificates, network |
| `admin` | `stage_admin` | user, password hash, SSH keys, sudo, root locked, sshd enabled |
| `boot` | `stage_boot` | `backend.install_bootloader()`; in UEFI mode then the UEFI entries and `BootNext` with efibootmgr; in BIOS mode, the protective MBR of each disk marked active if the manifest says `pmbr_boot_flag` |
| `repositories` | `stage_repositories` | unbinds the local repo, `finalize_repos()`, `cleanup()` |
| `finish` | `stage_finish` | copies logs to `/var/log/dark-instux`, unmounts everything |

`pipeline.run()` updates `CONFIG/dark-instux/status.json` (with `os.sync()`, the key may be pulled at
any time) before every stage, catches every exception, records the stage and error, and writes
`dark-instux/DONE` only after the last stage.

### Context

`pipeline.Context` carries everything between stages: the runner, the CONFIG/PAYLOAD/target paths,
the excluded disks, and what the stages produce (`host`, `recipe`, `manifest`, `backend`,
`resolved`, `boot`, `mounts`, `report`). Its `disks`, `sys_root` and `verify_payload` fields exist
so the tests can inject a disk inventory and a fake sysfs, and skip `ssh-keygen`.

### Chroot mounts

`system.ChrootMounts` mounts `/dev` (rbind), `proc`, `/sys` (rbind, which brings efivars), a
**private tmpfs on `/run`** with only `/run/udev` bound, and the key's repository read-only on
`/var/lib/dark-instux/repo`. `/run` is not bound from the live system on purpose: `systemctl` in the
chroot would otherwise talk to the live system's systemd.

### Boot modes, ESP, UEFI entries and BIOS disks

The key boots either way; **the installed system boots the way the key was booted**.
`ctx.boot_mode` is `"uefi"` or `"bios"`, set at the start of preflight, and drives:

| | UEFI | BIOS |
| --- | --- | --- |
| Layout requirement (`check_storage(mode=...)`) | ESP on `/boot/efi` | a partition with `flags: [bios_grub]` |
| Boot loader packages (`manifest.install_packages(mode)`) | `packages_uefi` | `packages_bios` |
| `BootInfo` | `esp`: from sysfs, one per RAID member | `bios_disks`: target disks with a BIOS boot partition (`lsblk PARTTYPE`), with a stable `/dev/disk/by-id` name |
| `stage_boot` | `set_efi_entries()` + `efibootmgr --bootnext` | nothing (the BIOS owns the boot order) |
| End | reboot | remove-key, then restart |

`BootInfo` is computed from `findmnt` on `/target`, `/target/boot` and `/target/boot/efi`.
`system.esp_partitions()` follows sysfs: a plain partition gives one `(disk, number)`; an md RAID 1
ESP gives one per member, and `set_efi_entries()` creates one UEFI entry per member (the first disk
first in `BootOrder`) after deleting stale entries with the same label, and returns the preferred
entry, which `stage_boot` sets as `BootNext`. `BootNext` is a one-time override the firmware honours
before its boot order, so the first boot after the install is the installed system even when the
firmware (or QEMU's `bootindex`) prefers the USB key.

---

## Distribution backends

```mermaid
classDiagram
    class Backend {
        <<abstract>>
        +spec: DistroSpec
        +baseline_packages()
        +boot_packages(mode)
        +resolve_script()
        +prepare(t, ch, boot)
        +setup_local_repo(t, ch)
        +install_packages(t, ch, packages)
        +configure_identity / timezone / ntp / pki / admin
        +configure_locale(t, ch, host)
        +configure_keyboard(t, ch, host)
        +configure_network(t, ch, host)
        +install_bootloader(t, ch, boot)
        +finalize_repos(t, ch, host, config_root, codename)
        +cleanup(t, ch)
    }
    class DebianFamily
    class RedHatFamily
    Backend <|-- DebianFamily
    Backend <|-- RedHatFamily
    DebianFamily <|-- Debian
    DebianFamily <|-- Ubuntu
    RedHatFamily <|-- AlmaLinux
    RedHatFamily <|-- Fedora
```

`Backend` implements the steps that are the same everywhere (hostname and hosts, timezone, chrony,
CA certificates, admin user) and uses class attributes for the names that differ:
`sudo_group`, `ssh_service`, `chrony_conf`, `chrony_service`, `ca_anchor_dir`, `ca_update`,
`mdadm_conf`.

Call order during an installation:

```mermaid
sequenceDiagram
    participant P as pipeline
    participant B as Backend
    P->>B: prepare(boot)  machine-id, policy-rc.d / kernel cmdline
    P->>B: setup_local_repo()  move distro sources aside
    P->>B: install_packages(pkgs)  upgrade, then install
    P->>B: configure_identity, timezone, locale, keyboard, ntp, pki, network
    P->>B: configure_admin()
    P->>B: install_bootloader(boot)  initramfs, shim + GRUB
    P->>B: finalize_repos()  restore or drop sources, add post_install
    P->>B: cleanup()
```

| | Debian family | Red Hat family |
| --- | --- | --- |
| Before packages | `policy-rc.d` (no service starts), debconf: no NVRAM writes, extra removable path | `/etc/kernel/cmdline`, `/etc/default/grub` (kernel-install reads them) |
| Local repo | flat repo, `deb [trusted=yes] file:... ./` | `file://` baseurl, distro GPG keys |
| Initramfs | `update-initramfs`, or `dracut` when absent (Ubuntu 26.04) | `dracut --regenerate-all` |
| Boot packages, UEFI | `grub-efi-amd64`, `grub-efi-amd64-signed`, `shim-signed` | `grub2-efi-x64`, `shim-x64` |
| Boot packages, BIOS | `grub-pc` (conflicts with the UEFI set: resolved in a separate download pass) | `grub2-pc`, `grub2-pc-modules` |
| Bootloader, UEFI | `grub-install --uefi-secure-boot --force-extra-removable --no-nvram`, `update-grub` | shim/GRUB from packages, `grub2-mkconfig`, a `grub.cfg` stub on the ESP pointing at `/boot` |
| Bootloader, BIOS | debconf `grub-pc/install_devices` = the disks' by-id names (later upgrades reinstall there), `grub-install --target=i386-pc` per disk, `update-grub` | `grub2-install --target=i386-pc` per disk, `grub2-mkconfig` |
| Network | networkd (Debian), netplan (Ubuntu), systemd-resolved | NetworkManager keyfiles, global DNS drop-in |
| Extra | | `vgimportdevices --all` (LVM devices file), `/.autorelabel` |

UEFI NVRAM entries are never written by the distribution tools; the installer does it once, the
same way for every distribution.

---

## Testing

```sh
uv run pytest                       # everything
uv run pytest tests/test_installer.py -k fedora -vv
uv run pytest -x --lf               # stop at the first failure, rerun the last failures
```

| File | Covers |
| --- | --- |
| `test_config.py` | host.yml fields, every-problem reporting, storage aliases, boot partition checks per mode |
| `test_matchers.py`, `test_resolve.py` | matcher semantics, exactly-one resolution, boot key exclusion, wipe policy |
| `test_network.py` | networkd, netplan, NetworkManager output |
| `test_installer.py` | the whole pipeline for all four distributions in **UEFI and legacy BIOS** mode, check mode, failures, tampering, ESP on RAID, efibootmgr and BootNext, BIOS disks, the PMBR flag copied to BIOS disks, the remove-key restart, chroot mounts |
| `test_builder.py` | build staging with fakes (BIOS-capable and `--uefi-only` keys), caching, device guard, BIOS GRUB on the key, `--pmbr-boot-flag`, manifest signing, set-disk editing, template safety |
| `test_runner_layout.py` | real `Runner`, `FakeRunner`, key layout, GRUB guard, boot arguments |
| `test_inventory_cli.py` | lsblk parsing, CLI commands |

### How the installer tests work

`tests/fakes.py` provides `FakeMachine`, a `FakeRunner` that simulates side effects:

- `py_part_recipe apply` writes a report, `fstab` returns lines;
- `tar -C TARGET` creates a minimal root filesystem for the family (`make_rootfs`);
- `findmnt` returns a UUID and source per mount point;
- inside the chroot, `useradd` and `getent` remember users, `grub-install` creates `shimx64.efi`,
  `apt-get`/`dnf install` create chrony's configuration (as the package would);
- `efibootmgr` keeps real state: entries, `BootOrder` and `BootNext` change as commands run;
- `lsblk PATH,PARTTYPE` reports a BIOS boot partition on every target disk (for BIOS mode);
- `fail_on="grub-install"` makes any command containing that text fail.

`fake_sys()` builds a `/sys` tree: `class/block` with symlinks, optionally an md array, and
`firmware/efi` unless `uefi=False`, which is how a test switches the installer to legacy BIOS mode. A test
then builds a key directory (`make_key`) and runs `pipeline.run(ctx)`; assertions read the files
written in the temporary target and `runner.chroot_commands()`.

To test a new backend behaviour: add the side effect it depends on to `FakeMachine.chroot`, run the
pipeline, assert on files and commands.

---

## Testing a real key in QEMU

The unit tests do not boot anything. To test a real key, build an image and boot it **in both
modes**: with OVMF (UEFI, Secure Boot on) as below, then with SeaBIOS (legacy BIOS, QEMU's default)
as shown after it. Firmware file names vary by distribution (`ovmf` on Debian/Ubuntu, `edk2-ovmf`
on Fedora).

```sh
# 1. Build an image (root)
sudo dark-instux build --distro debian --storage single-lvm --image /var/tmp/key.img

# 2. Edit its CONFIG partition
LOOP=$(sudo losetup --find --show --partscan /var/tmp/key.img)
sudo mount ${LOOP}p2 /mnt
sudoedit /mnt/host.yml        # mode: install, os-disk: {serial: '^TESTDISK0001$'}, an SSH key...
dark-instux validate /mnt/host.yml
sudo umount /mnt && sudo losetup -d "$LOOP"

# 3. A blank target disk and a copy of the firmware variables
qemu-img create -f qcow2 /var/tmp/target.qcow2 40G
cp /usr/share/OVMF/OVMF_VARS_4M.ms.fd /var/tmp/vars.fd     # MS keys enrolled: Secure Boot on

# 4. Boot: the key as a USB stick, the target as an NVMe disk with a known serial
qemu-system-x86_64 -enable-kvm -m 4096 -smp 2 \
  -machine q35,smm=on -global driver=cfi.pflash01,property=secure,value=on \
  -drive if=pflash,format=raw,unit=0,readonly=on,file=/usr/share/OVMF/OVMF_CODE_4M.secboot.fd \
  -drive if=pflash,format=raw,unit=1,file=/var/tmp/vars.fd \
  -device qemu-xhci -drive if=none,id=key,format=raw,file=/var/tmp/key.img \
  -device usb-storage,drive=key,removable=on,bootindex=1,id=usbkey \
  -drive if=none,id=d0,format=qcow2,file=/var/tmp/target.qcow2 \
  -device nvme,drive=d0,serial=TESTDISK0001 \
  -nic user,hostfwd=tcp::2222-:22
```

Check (UEFI): the install finishes and reboots by itself, `ssh -p 2222 admin@localhost` works, and rebooting with
the key still attached returns to the installed system (the `DONE` guard). Repeat with
`raid1-lvm` and two NVMe devices (`serial=TESTDISK0001`, `serial=TESTDISK0002`) and with every
distribution.

To give the disk priority in QEMU after the install, set `bootindex=1` on the target disk and
`bootindex=2` on the key, and drop the network boot ROM with `romfile=` on `-nic`: the blank disk is
skipped on the first boot, the installed one boots afterwards.

**Legacy BIOS.** Leave out the two `-drive if=pflash` lines and `smm=on`/`-global`: QEMU then boots
SeaBIOS, a legacy BIOS. A SATA target is closer to old laptops:

```sh
qemu-system-x86_64 -enable-kvm -m 2048 -smp 2 -machine q35 \
  -device qemu-xhci -drive if=none,id=key,format=raw,file=/var/tmp/key.img \
  -device usb-storage,drive=key,removable=on,bootindex=1,id=usbkey \
  -device ahci,id=ahci -drive if=none,id=d0,format=qcow2,file=/var/tmp/target.qcow2 \
  -device ide-hd,drive=d0,bus=ahci.0,serial=TESTDISK0001 \
  -monitor stdio -nic user,hostfwd=tcp::2222-:22
```

At the end the screen says "Remove the USB key now". In QEMU, "pull it out" from the monitor by
typing `device_del usbkey` at the `(qemu)` prompt; the machine restarts into the installed system.

---

## Debugging

**On a failed target** (Alt+F2 gives a root shell in the live system):

```sh
journalctl -u dark-instux-install -b
cat /run/dark-instux/config/dark-instux/status.json
ls /target                               # left mounted after a failure
chroot /target /bin/bash                 # inspect the half-installed system
```

The installer leaves the target and its chroot mounts in place after a failure, on purpose.

**Rerun the installer by hand** after fixing something in the live system (or with a modified copy
of the code): unmount what the failed run left (`umount -R /target`), then
`dark-instux install --after none`.

**Builder**: `dark-instux build -v` prints every command. The cache is in `/var/tmp/dark-instux/`:

```
/var/tmp/dark-instux/
├── debian-trixie/
│   ├── rootfs.tar.gz, rootfs.stamp
│   ├── repo-out/ (repo/, available-packages.txt, codename), repo.stamp
│   └── staging/ (esp/, config/, payload/)    <- exactly what was written to the key
├── live/ (out/: vmlinuz, initrd.img, filesystem.squashfs, shim, grub)
└── signing/dark-instux-signing-key(.pub)
```

Inspect `staging/` to see what a key contains without writing one.

---

## Recipes: common changes

### Add a field to host.yml

1. Add it to the dataclass in `config/host.py` (with a default if optional).
2. Parse it in `loads_host()` with the `_Reader` helpers; add the key name to the `optional=` (or
   `required=`) tuple of its section, otherwise it is reported as an unknown key.
3. Add cross-file checks to `check_files()` or `check_against_key()` in `config/__init__.py`.
4. Use it in a backend (or `Backend` for every distribution).
5. Document it in the template (`config/template.py`) and the README's host.yml reference.
6. Tests: a valid value in `test_config.py`, an invalid one in the parametrized
   `test_field_validation`, and its effect in `test_installer.py`.

### Add an installer stage

1. Write `stage_name(ctx: Context) -> None` in `installer/pipeline.py`. Raise `DarkInstuxError` (or let
   `CommandError` propagate) on failure; `run()` records it.
2. Insert it in `STAGES` at the right place. Anything that can be checked without writing to a
   disk belongs in `stage_preflight` instead.
3. Add the side effects it needs to `FakeMachine` and assert on them.

### Add a distribution

1. Create a `DistroSpec` and a backend class, usually a subclass of `DebianFamily` or
   `RedHatFamily` that overrides a few attributes or methods (see `Ubuntu`). A new family implements
   every abstract method of `Backend`.
2. Register it in `distro/__init__.py` (`BACKENDS`); the CLI choices follow.
3. Write its resolve script if the family's one does not fit; respect the `/out` contract, and
   download `DARK_INSTUX_BIOS_PACKAGES` too (in a separate pass if they conflict with the UEFI ones).
4. Implement `boot_packages(mode)` and both branches of `install_bootloader()` (`boot.mode` is
   `"uefi"` or `"bios"`).
5. Add it to the parametrized `test_full_install` **and** `test_full_install_legacy_bios`, and make
   the fakes cover its tools.
6. Test a real key in QEMU before calling it supported, in both modes (OVMF and SeaBIOS).

### Add a matcher field

Add the attribute to `Disk`, fill it in `inventory.parse_lsblk()` (add the lsblk column to
`LSBLK_COLUMNS`), add the name to `STRING_FIELDS` in `matchers.py`, test it in `test_matchers.py`.

### Add a stock storage profile

Drop a `.yml` file in `src/dark_instux/profiles/` with a first comment line describing it and the
aliases it uses. `test_stock_profiles_*` check it has `/` and a fat32 ESP, and against py_part_recipe
when it is installed.

---

## Conventions

- **Errors**: expected failures are `DarkInstuxError` subclasses; validation failures carry `Problem`
  lists. Never `print` from library code; the CLI turns errors into messages and exit codes
  (`0` ok, `1` invalid, `2` failed, `3` cancelled, `64` usage).
- **Logging**: `logging.getLogger("dark_instux.<area>")`. Commands log on `dark_instux.run` (hidden by the
  build CLI unless `-v`). In the installer everything goes to the console and the log file on
  CONFIG.
- **Files in the target**: always through `Target` (atomic, explicit mode). Secrets-adjacent files
  get restrictive modes (`0600` keyfiles and authorized_keys, `0440` sudoers).
- **Commands**: always argument lists, never shell strings built from user data. The only shell
  scripts are the fixed resolve and live-build scripts, which take user data as `"$@"` arguments.
- **Style**: ruff (`E`, `F`, `I`, `UP`, `B`, `SIM`), line length 120, `from __future__ import
  annotations`, type hints on public functions.
- **Commits**: run `uv run pytest && uv run ruff check . && uv run ruff format --check .` first.

---

## Known gaps

- No real key has been built and booted yet by the automated tests; the QEMU procedure above is
  manual. An automated version (root, KVM) is the next milestone.
- dnf5's `install --downloadonly --destdir` on Fedora 45 is assumed to behave like dnf4's; confirm
  on the first real Fedora build.
- No LUKS, no aarch64 (see the design document's roadmap).
- Legacy BIOS: the installed disk gets the boot loader of the mode it was installed in only (not
  hybrid). The `--pmbr-boot-flag` workaround for old BIOSes is untested on real hardware.
- `noexec` on `/var` or `/tmp`: the dpkg hook covers Debian and Ubuntu hosts; Red Hat hosts get no
  equivalent yet (rpm scriptlets run from `/var/tmp` by default).
- Container images: Ubuntu's are *minimized* (no man pages or docs, see `unminimize`). Debian's
  standard images are not, so the Debian tutorials are unaffected.
