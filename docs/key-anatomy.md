# Anatomy of a dark-instux key

This document describes what a dark-instux key contains, partition by partition and file by file, and
the steps that create, read and change each part: the build on the workstation, the boot on the
target, and the installation. It is the reference to use when you inspect a key, debug a boot or
change the layout.

- Using dark-instux: [README.md](../README.md)
- Working on the code: [DEVELOPMENT.md](../DEVELOPMENT.md)

---

## Contents

1. [The key at a glance](#the-key-at-a-glance)
2. [Partition 1: DINSTUX_ESP](#partition-1-dinstux_esp)
3. [Partition 2: CONFIG](#partition-2-config)
4. [Partition 3: DINSTUX_PAY](#partition-3-dinstux_pay)
5. [Partition 4: DINSTUX_BIOS and the MBR](#partition-4-dinstux_bios-and-the-mbr)
6. [Identifiers: how the pieces find each other](#identifiers-how-the-pieces-find-each-other)
7. [Step by step: building the key](#step-by-step-building-the-key)
8. [Step by step: booting the key](#step-by-step-booting-the-key)
9. [Step by step: installing from the key](#step-by-step-installing-from-the-key)
10. [Who reads and writes what](#who-reads-and-writes-what)
11. [Life cycle of a key](#life-cycle-of-a-key)
12. [Inspecting a key](#inspecting-a-key)
---

## The key at a glance

A dark-instux key is a GPT disk with three main partitions, plus a tiny fourth one that lets legacy
BIOS machines boot it (left out of keys built with `--uefi-only`):

```mermaid
flowchart TB
    FW["UEFI firmware + GRUB"]
    BIOS["Legacy BIOS + GRUB"]
    ADMIN["Admin, any OS"]
    LIVE["Live system + installer"]
    P4["Partition 4: DINSTUX_BIOS<br/>1 MiB, no file system<br/>GRUB for BIOS (+ MBR code)"]
    P1["Partition 1: DINSTUX_ESP<br/>FAT32, 512 MiB<br/>shim, GRUB, live kernel + initrd"]
    P2["Partition 2: CONFIG<br/>FAT32, 128 MiB<br/>admin files, status, logs"]
    P3["Partition 3: DINSTUX_PAY<br/>ext4, rest of the key<br/>rootfs, repository, live system, manifest"]
    FW -- "boots from" --> P1
    BIOS -- "boots from" --> P4
    P4 -- "reads menu, kernel" --> P1
    FW -. "checks dark-instux/DONE" .-> P2
    ADMIN -- "edits" --> P2
    LIVE -- "reads files, writes status and logs" --> P2
    LIVE -- "reads" --> P3
```

| # | Partition name (PARTLABEL) | File system label | File system | Size | GPT type | Read by | Written by (after the build) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `DINSTUX_ESP` | `DINSTUX_ESP` | FAT32 | 512 MiB | EFI System (`C12A7328-...`) | firmware, GRUB | nobody |
| 2 | `CONFIG` | `CONFIG` | FAT32 | 128 MiB | Microsoft basic data (`EBD0A0A2-...`) | admin, installer | admin, installer |
| 3 | `DINSTUX_PAY` | `DINSTUX_PAY` | ext4, no journal, 0 % reserved | rest | Linux file system (`0FC63DAF-...`) | live system, installer | nobody |
| 4 | `DINSTUX_BIOS` | | none | 1 MiB | BIOS boot (`21686148-...`) | BIOS (through the MBR code) | nobody |

On disk, partition 4 comes **first** (1 MiB to 2 MiB), then 1, 2 and 3. It is numbered 4 so the
three main partitions keep their numbers whether or not the key supports BIOS.

Design choices behind this split:

- **Only CONFIG is meant to be edited.** It is FAT32 with a "basic data" type, so Windows, macOS
  and Linux desktops all mount it automatically.
- **The ESP is hidden on purpose.** Desktops do not auto-mount "EFI System" partitions. The
  firmware does not need them mounted; it reads the partition directly.
- **The payload is ext4** because it holds files larger than FAT32's 4 GiB limit (the root
  filesystem, the squashfs) and only Linux reads it. It has no journal: it is written once, then
  only read.
- **The first partition starts at 1 MiB** (sector 2048) and every partition is 1 MiB aligned. A
  key needs at least `643 MiB + 1.08 × payload + 256 MiB`; the build checks this before writing.
- **The MBR is not empty.** GPT keeps a "protective MBR" in the first sector; on a BIOS-capable
  key its boot code area holds GRUB's first stage, which loads the rest from partition 4. With
  `--pmbr-boot-flag` its partition entry is also marked active, for old BIOSes that ignore
  disks without an active entry.

---

## Partition 1: DINSTUX_ESP

The EFI System Partition. A UEFI firmware starts the boot loader from here. In both modes, GRUB
reads its menu and loads the live system's kernel and initrd from here; BIOS GRUB also loads its
modules from `boot/grub/i386-pc/`.

```
DINSTUX_ESP/
├── EFI/
│   ├── BOOT/
│   │   ├── BOOTX64.EFI      shim, signed by Microsoft: the file UEFI firmware starts from removable media
│   │   ├── grubx64.efi      GRUB, signed by Debian; one file, its modules built in
│   │   ├── mmx64.efi        MokManager, if Debian's shim provides it (key enrolment UI)
│   │   └── grub.cfg         boot menu (fallback copy)
│   └── debian/
│       └── grub.cfg         boot menu: the copy Debian's signed GRUB reads (its built-in prefix is /EFI/debian)
├── boot/
│   ├── grub/
│   │   ├── grub.cfg         boot menu: the copy BIOS GRUB reads (installed by grub-install)
│   │   └── i386-pc/         BIOS GRUB modules (*.mod), written by grub-install at build time
│   └── grub2/
│       └── grub.cfg         same menu, where grub2-install (Fedora workstations) puts BIOS GRUB
├── live/
│   ├── vmlinuz              live system kernel (Debian, signed)
│   └── initrd.img           live system initrd, with the live-boot scripts
└── dark-instux/
    └── build-id             the build identifier, for humans
```

There is no `/boot/grub/x86_64-efi/` module folder and no target system kernel. The signed GRUB
contains every module it needs. The **target** system's kernel and GRUB are installed on the
target disk during the installation, from the repository on the payload partition.

All `grub.cfg` copies are identical: UEFI GRUB and BIOS GRUB read the same menu, and load the same
live kernel and initrd. The menu does three things:

```sh
# 1. Reinstall guard: find CONFIG by its FAT serial and look for the DONE marker
search --no-floppy --fs-uuid --set=dark_instux_cfg 3F2A-91C0
if [ -n "$dark_instux_cfg" ]; then
  if [ -e ($dark_instux_cfg)/dark-instux/DONE ]; then
    if [ "$grub_platform" = "efi" ]; then
      exit                                 # UEFI: back to the firmware, it boots the next entry
    fi
    echo "Remove the USB key, then press Enter to restart the machine."
    read                                   # BIOS: no reliable "next entry", ask for the key
    reboot
  fi
fi

# 2. Find this ESP by its FAT serial
search --no-floppy --fs-uuid --set=root 7B04-1D2E

# 3. Two entries; the first starts after 5 seconds
menuentry "dark-instux Debian trixie: unattended install" {
  linux /live/vmlinuz boot=live live-media=/dev/disk/by-partuuid/<payload> live-media-path=/live
        nopersistence dark_instux.build=<id> dark_instux.config=<config> dark_instux.payload=<payload>
        systemd.show_status=1
  initrd /live/initrd.img
}
menuentry "dark-instux Debian trixie: live shell only (no install)" {
  ... the same, plus dark_instux.mode=shell
}
```

**The kernel and initrd are the same on every key**, whatever distribution it installs: they belong
to the live system, which is always Debian.

---

## Partition 2: CONFIG

The admin's partition. The builder fills it, the admin edits it, the installer reports into it.

```
CONFIG/
├── host.yml                      the host's settings              written by: build (template or --host), admin
├── storage.yml                   the disk layout (py_part_recipe) written by: build (--storage), admin
├── certs/                        internal CA certificates (.pem)   written by: build (from --host's folder), admin
├── keys/                         package repository keys           written by: build (from --host's folder), admin
├── README.txt                    short instructions for this key   written by: build
└── dark-instux/
    ├── key.json                  what this key installs             written by: build
    ├── available-packages.txt    every installable package name     written by: build
    ├── status.json               state of the last run              written by: installer
    ├── preflight.json            disk resolution and inventory      written by: installer
    ├── report.yml                what py_part_recipe created        written by: installer
    ├── logs/
    │   └── install-<time>.log    one detailed log per run           written by: installer
    └── DONE                      present once the host is installed written by: installer
```

### Files written by the build

**`dark-instux/key.json`** describes the key so `dark-instux validate` can check `host.yml` on any
workstation, without mounting the ext4 payload:

```json
{
  "build_id": "20261103T182013Z-3fa2c1",
  "codename": "trixie",
  "created": "2026-11-03T18:20:13+00:00",
  "distro": "debian",
  "family": "debian",
  "release": "trixie",
  "signing_fingerprint": "SHA256:Xk3...",
  "dark_instux_version": "0.1.0"
}
```

**`dark-instux/available-packages.txt`** lists, one per line, every package name that can be
installed from this key: those already in the root filesystem plus those in the repository.
`packages.extra` in `host.yml` is checked against it.

**`host.yml`** is the template unless `--host` was given. The template starts in
`install.mode: check`, so an unedited key never erases a disk.

### Files written by the installer

| File | When | Contents |
| --- | --- | --- |
| `dark-instux/status.json` | before every stage, at the end | `state` (`running`, `checked`, `failed`, `done`), `stage`, `started`, `updated`, `build_id`, `hostname`, `error` |
| `dark-instux/preflight.json` | end of preflight, even when it fails | build, mode, hostname, every disk seen (`inventory`), the excluded boot disk, the resolved `aliases`, the `problems` |
| `dark-instux/report.yml` | after partitioning | py_part_recipe's report: partitions, RAID and LVM volumes, file systems with their UUIDs |
| `dark-instux/logs/install-*.log` | during every run | every step and command with its output, timestamped |
| `dark-instux/DONE` | after the last stage | date and host name; its presence stops the key from installing again |

The installer syncs CONFIG after every status change, so the files are complete even if the key is
pulled or the machine loses power.

---

## Partition 3: DINSTUX_PAY

Everything the installation needs, read-only after the build.

```
DINSTUX_PAY/
├── rootfs.tar.gz                  root filesystem of the distribution's official container image
├── repo/                          local package repository
│   ├── *.deb, Packages, Packages.gz, Release        (Debian, Ubuntu)
│   └── *.rpm, repodata/                             (AlmaLinux, Fedora)
├── live/
│   └── filesystem.squashfs        the live system's root (Debian, with the installer)
├── dark-instux/
│   ├── manifest.json              what was built, from what, and every file's checksum
│   ├── manifest.json.sig          ssh-keygen signature of manifest.json
│   └── allowed_signers            public key that verifies the signature
└── lost+found/                    created by mkfs.ext4
```

### rootfs.tar.gz

The root filesystem of the distribution's **official container image**, exported without ever
running it, gzipped. It is minimal: no kernel, no boot loader, no init system on Debian and
Ubuntu, no SSH server. Its `/boot` is empty. Everything a real machine needs comes from `repo/`.

### repo/

A flat package repository with:

- the **updates** of every package already in the root filesystem;
- the **baseline** packages: kernel, initramfs tool, signed shim and GRUB, efibootmgr, systemd,
  SSH server, chrony, sudo, locales, time zones, keyboard data, CA certificates, mdadm, LVM, file
  system tools, the network stack;
- the **packages given at build time**, with all their dependencies.

It was resolved by apt or dnf inside the same container image, pinned by digest, as the root
filesystem. The installer replays the same operations (full upgrade, then install) against it, so
it holds exactly what the installation needs. It is not signed separately: the manifest's
checksums cover every file in it.

### live/filesystem.squashfs

The live system's root filesystem, compressed with zstd: Debian trixie with Python, the disk tools
(`mdadm`, `lvm2`, `mkfs.*`, `parted`, `efibootmgr`), py_part_recipe and dark-instux in
`/opt/dark-instux/lib`, the `dark-instux` command in `/usr/local/sbin`, and the
`dark-instux-install.service` unit. It contains the same kernel version as `ESP/live/vmlinuz`, with its
modules.

### dark-instux/manifest.json

```json
{
  "schema": 1,
  "build_id": "20261103T182013Z-3fa2c1",
  "created": "2026-11-03T18:20:13+00:00",
  "dark_instux_version": "0.1.0",
  "distro": "debian", "family": "debian", "release": "trixie", "codename": "trixie",
  "image": "docker.io/library/debian:trixie",
  "image_ref": "docker.io/library/debian@sha256:...",
  "packages_baseline": ["linux-image-amd64", "initramfs-tools", "..."],
  "packages_requested": ["htop", "vim"],
  "packages_uefi": ["grub-efi-amd64", "grub-efi-amd64-signed", "shim-signed"],
  "packages_bios": ["grub-pc"],
  "install_recommends": false,
  "apt_components": [],
  "pmbr_boot_flag": false,
  "storage_source": "profile:single-lvm",
  "storage_sha256": "...",
  "partitions": {"esp": "<partuuid>", "config": "<partuuid>", "payload": "<partuuid>"},
  "files": {
    "rootfs.tar.gz": "<sha256>",
    "live/filesystem.squashfs": "<sha256>",
    "repo/Packages": "<sha256>",
    "repo/htop_3.4.1-1_amd64.deb": "<sha256>"
  }
}
```

- `files` covers everything under `rootfs.tar.gz`, `repo/` and `live/`. The ESP and CONFIG are not
  covered: the ESP's binaries are checked by Secure Boot, and CONFIG is meant to be edited.
- The installer installs `packages_baseline`, the boot loader set of the mode it booted in
  (`packages_uefi` or `packages_bios`), `packages_requested`, and `host.yml`'s `packages.extra`.
  `packages_bios` is empty on a `--uefi-only` key, which then refuses to install in BIOS mode.
- `install_recommends` and `apt_components` record `--install-recommends` and `--apt-components`;
  the installer installs with the same Recommends setting and writes the same components into the
  host's repository configuration. `pmbr_boot_flag` records `--pmbr-boot-flag`: a BIOS
  installation then marks the installed disks' protective MBR active too.
- `storage_sha256` records the `storage.yml` written at build time, for traceability. Editing
  `storage.yml` afterwards is allowed and does not break verification.

The signature is made with `ssh-keygen -Y sign -n dark-instux` (ed25519). `allowed_signers` holds the
public key; its fingerprint is printed by the build and stored in `key.json`.

---

## Partition 4: DINSTUX_BIOS and the MBR

Present on every key except those built with `--uefi-only`. They make the key bootable by a legacy
BIOS; UEFI firmware ignores both.

| Part | Where | Contents | Written by |
| --- | --- | --- | --- |
| MBR boot code | first 440 bytes of the key (sector 0) | GRUB's `boot.img`: loads the core image | `grub-install --target=i386-pc` during the build |
| MBR partition table | same sector, bytes 446-511 | GPT's protective entry (type `0xEE`); marked active with `--pmbr-boot-flag` | `sfdisk` (and `--pmbr-boot-flag`) |
| `DINSTUX_BIOS` | 1 MiB, from 1 MiB to 2 MiB on the key, GPT type "BIOS boot" | GRUB's core image: GPT and FAT support, finds the ESP | `grub-install` during the build |
| BIOS GRUB modules | ESP, `boot/grub/i386-pc/` (or `boot/grub2/i386-pc/`) | the rest of GRUB for BIOS | `grub-install` during the build |

Partition 4 has no file system and nothing to inspect. It comes first on the disk but is numbered
4, so partitions 1 to 3 have the same numbers on every key.

---

## Identifiers: how the pieces find each other

Every build generates fresh identifiers, so nothing relies on labels such as `CONFIG`, which a disk
in the target machine could also use.

| Identifier | Example | Generated | Used by |
| --- | --- | --- | --- |
| Build id | `20261103T182013Z-3fa2c1` | build, stage 5 (UTC time + random) | `dark_instux.build=` on the kernel command line, manifest, key.json, logs |
| ESP PARTUUID | `5b1f...` | build, stage 5 | manifest |
| CONFIG PARTUUID | `a8c2...` | build, stage 5 | `dark_instux.config=`: the installer mounts CONFIG with it |
| PAYLOAD PARTUUID | `0e7d...` | build, stage 5 | `live-media=` (live-boot) and `dark_instux.payload=` (installer) |
| ESP FAT serial | `7B04-1D2E` | build, stage 5 | GRUB `search --fs-uuid` to set its root |
| CONFIG FAT serial | `3F2A-91C0` | build, stage 5 | GRUB `search --fs-uuid` for the DONE guard |
| PAYLOAD ext4 UUID | `c41e...` | build, stage 5 | nothing yet (kept stable for future use) |
| Image digest | `sha256:...` | build, stage 1 | the rootfs export and the package resolution, recorded in the manifest |

The kernel command line carries the identifiers from GRUB to the live system:

| Parameter | Read by | Meaning |
| --- | --- | --- |
| `boot=live` | initrd (live-boot) | boot a live system |
| `live-media=/dev/disk/by-partuuid/<payload>` | live-boot | the partition holding the live system |
| `live-media-path=/live` | live-boot | the folder holding `filesystem.squashfs` |
| `nopersistence` | live-boot | never look for a persistence partition |
| `dark_instux.build=<id>` | systemd, installer | starts `dark-instux-install.service`; identifies the build |
| `dark_instux.config=<partuuid>` | installer | the CONFIG partition |
| `dark_instux.payload=<partuuid>` | installer | the PAYLOAD partition; its disk is excluded from the targets |
| `dark_instux.mode=shell` | installer | second menu entry: start the live system, do not install |
| `systemd.show_status=1` | systemd | show boot progress on the console |

---

## Step by step: building the key

`sudo dark-instux build` runs on the workstation. Each step produces part of the key, first in a cache
(`/var/tmp/dark-instux` by default) and then on the device.

```mermaid
flowchart TD
    S1["1 Pull the distro image, pin its digest"] --> S2["2 Export its root filesystem"]
    S2 --> R["rootfs.tar.gz"]
    S1 --> S3["3 Resolve and download packages in that image"]
    S3 --> REPO["repo/ + available-packages.txt"]
    S4["4 Build the live system in a Debian container"] --> LV["vmlinuz, initrd.img, filesystem.squashfs, shim, GRUB"]
    R & REPO & LV --> S5["5 Stage the partitions, write the manifest, sign it"]
    S5 --> ST["staging/esp, staging/config, staging/payload"]
    ST --> S6["6 Partition, format, copy, read back and verify"]
    S6 --> KEY[("USB key")]
```

| Step | What happens | Produces (cache) | Ends up on the key as |
| --- | --- | --- | --- |
| 0. Checks | root, required tools, the target device is a removable, unmounted disk | | |
| 1. Pull | `podman pull` the official image; read its digest | | `image_ref` in the manifest |
| 2. Root filesystem | `podman create` + `podman export` (never run), then `gzip` | `<distro>-<release>/rootfs.tar.gz` | `PAYLOAD/rootfs.tar.gz` |
| 3. Repository | a container of the same image upgrades, downloads the baseline and your packages, indexes them | `<distro>-<release>/repo-out/` | `PAYLOAD/repo/`, `CONFIG/dark-instux/available-packages.txt` |
| 4. Live system | a `debian:trixie` container installs the kernel, live-boot, Python, disk tools, py_part_recipe and dark-instux; `update-initramfs`; export; `mksquashfs` | `live/out/` | `ESP/live/vmlinuz`, `ESP/live/initrd.img`, `ESP/EFI/BOOT/*.efi`, `PAYLOAD/live/filesystem.squashfs` |
| 5. Staging | new identifiers and `grub.cfg`; copies the files into place; writes `host.yml`, `storage.yml`, `key.json`; checksums the payload; writes and signs the manifest | `<distro>-<release>/staging/{esp,config,payload}` | everything |
| 6. Writing | asks for `YES`; `wipefs`; `sfdisk` (GPT, the partitions with their PARTUUIDs); `mkfs.vfat` ×2 and `mkfs.ext4` with the generated serials and UUID; copies each staging folder; on a BIOS-capable key runs `grub-install --target=i386-pc` (MBR code + partition 4, modules on the ESP); unmounts, remounts the payload read-only and verifies every checksum and the signature | | the key |

Caching: steps 2 and 3 are reused while the image digest, package list and resolve script are
unchanged; step 4 is reused while its inputs and the dark-instux code are unchanged (it is shared by
every distribution). Steps 5 and 6 always run, so each key gets new identifiers.

With `--image FILE` instead of `--device`, step 6 creates the file at the exact size needed and
attaches it with `losetup`; the rest is identical.

---

## Step by step: booting the key

The key boots in two ways. **UEFI** comes first below; the **legacy BIOS** path differs only in its
first three steps and follows in [The same key on a legacy BIOS](#the-same-key-on-a-legacy-bios).
The way the machine boots the key is also the way the installed system will boot.

### UEFI

```mermaid
sequenceDiagram
    participant FW as UEFI firmware
    participant ESP as DINSTUX_ESP
    participant CFG as CONFIG
    participant PAY as DINSTUX_PAY
    participant K as Live kernel + initrd
    participant SD as systemd (live root)
    FW->>ESP: start EFI/BOOT/BOOTX64.EFI (shim)
    ESP->>ESP: shim verifies and starts grubx64.efi
    ESP->>CFG: GRUB: does dark-instux/DONE exist?
    alt DONE exists
        ESP-->>FW: exit: the firmware boots its next entry
    else no DONE
        ESP->>K: GRUB loads live/vmlinuz + live/initrd.img with the command line
        K->>PAY: live-boot mounts the partition by PARTUUID (read-only)
        K->>PAY: loop-mounts live/filesystem.squashfs
        K->>SD: overlay (squashfs + RAM) becomes /, switch_root
        SD->>SD: dark_instux.build present: start dark-instux-install.service
    end
```

1. **Firmware.** A UEFI machine booting from removable media starts `\EFI\BOOT\BOOTX64.EFI` on the
   first FAT EFI System partition: shim. With Secure Boot on, the firmware checks shim's Microsoft
   signature.
2. **Shim → GRUB.** Shim starts `grubx64.efi` from the same folder and checks its Debian signature.
3. **GRUB reads its menu.** Debian's signed GRUB looks for `/EFI/debian/grub.cfg` first; the other
   copies are fallbacks.
4. **Reinstall guard.** GRUB looks for the CONFIG partition by its FAT serial. If
   `dark-instux/DONE` is there, GRUB exits and the firmware moves on to its next boot entry, which is
   the installed system. Nothing else happens.
5. **Kernel and initrd.** After 5 seconds GRUB loads `live/vmlinuz` and `live/initrd.img` from the
   ESP, with the command line above. Shim checks the kernel's signature.
6. **live-boot (in the initrd)** waits for `/dev/disk/by-partuuid/<payload>`, mounts the payload
   partition read-only, loop-mounts `live/filesystem.squashfs`, stacks a RAM-backed overlay on it
   so the live system can write, and switches to it as the root. The payload stays mounted under
   `/run/live/medium`.
7. **systemd** boots the live system. `dark-instux-install.service` starts because the command line
   contains `dark_instux.build`. Its output goes to tty1; tty2 is a root shell for diagnostics.

### The same key on a legacy BIOS

Only the first three steps differ; from the kernel on, it is identical.

```mermaid
sequenceDiagram
    participant BIOS as Legacy BIOS
    participant MBR as Key MBR (sector 0)
    participant P4 as DINSTUX_BIOS
    participant ESP as DINSTUX_ESP
    participant CFG as CONFIG
    BIOS->>MBR: load and run the boot code (446 bytes)
    MBR->>P4: load GRUB's core image
    P4->>ESP: core finds the ESP, loads modules from boot/grub/i386-pc
    ESP->>CFG: GRUB: does dark-instux/DONE exist?
    alt DONE exists
        ESP-->>BIOS: message "remove the USB key", Enter restarts
    else no DONE
        ESP->>ESP: same menu, same live kernel + initrd, then steps 6 and 7 above
    end
```

1. **BIOS.** The BIOS reads the key's first sector and runs its boot code (GRUB's `boot.img`).
2. **Core image.** That code loads GRUB's core from partition 4. The core knows how to read GPT
   and FAT, finds the ESP and loads its modules from `boot/grub/i386-pc/`.
3. **Menu.** BIOS GRUB reads `boot/grub/grub.cfg` (or `boot/grub2/grub.cfg`), the same menu as
   UEFI, so the guard, the entries and the kernel command line are identical.

There is no Secure Boot on a BIOS. The installer's checksum and signature checks are the same.

What is checked, and by whom:

| Part | Checked by |
| --- | --- |
| shim, GRUB, live kernel | Secure Boot (firmware, shim) |
| initrd, `grub.cfg` | nothing |
| `filesystem.squashfs` | nothing at boot; covered by the manifest checksums, verified by the installer |
| `rootfs.tar.gz`, `repo/` | the installer (manifest checksums and signature) before any disk is written |

---

## Step by step: installing from the key

The installer (`dark-instux install`, run by the service) works from the three partitions as follows:

```mermaid
flowchart LR
    subgraph KEY["USB key"]
        CFG["CONFIG<br/>/run/dark-instux/config (rw)"]
        PAY["DINSTUX_PAY<br/>/run/live/medium (ro)"]
    end
    subgraph TGT["Target machine"]
        DISKS[("Target disks")]
        T["/target"]
    end
    CFG -- "host.yml, storage.yml, certs, keys" --> INST["installer"]
    PAY -- "manifest, rootfs.tar.gz" --> INST
    INST -- "status, preflight, report, logs, DONE" --> CFG
    INST -- "py_part_recipe apply" --> DISKS
    DISKS --> T
    PAY -- "repo/ bound read-only on /target/var/lib/dark-instux/repo" --> T
```

| Stage | Reads from the key | Writes to the key | Target disks |
| --- | --- | --- | --- |
| start-up | kernel command line; mounts CONFIG (rw) and PAYLOAD (ro) by PARTUUID | creates `logs/install-*.log` | |
| `preflight` | `manifest.json` + signature, every payload file (checksums), `host.yml`, `storage.yml`, `key.json`, `available-packages.txt` | `status.json`, `preflight.json` | **untouched**; the key's own disk is excluded |
| `partition` | | `report.yml` | partitioned, RAID/LVM built, formatted |
| `mount-unpack` | `rootfs.tar.gz` | | mounted on `/target`, root filesystem extracted |
| `prepare-chroot` | `repo/` (bound read-only into the target) | | fstab, mdadm.conf, machine-id, local repository configured |
| `packages` | `repo/` | | upgrade + baseline + your packages installed |
| `configure` | `certs/` | | host name, locale, keyboard, NTP, CA, network |
| `admin` | | | admin user, SSH keys, sudo |
| `boot` | | | initramfs; **UEFI**: signed shim + GRUB on the target's ESP, a UEFI entry put first and set as BootNext; **BIOS**: GRUB for BIOS on every disk with a `bios_grub` partition |
| `repositories` | `keys/` | | local repository removed, final repositories written |
| `finish` | | | logs copied to `/var/log/dark-instux/`, everything unmounted |
| end | | `DONE`, `status.json` = `done` | |

The installer detects the boot mode at the start (`/sys/firmware/efi` exists on UEFI only) and
records it in `preflight.json` as `boot_mode`. The installed system boots the same way the key was
booted. Preflight checks the layout has what that mode needs (an ESP, or a `bios_grub` partition),
and the `packages` stage installs the matching boot loader: the key carries both sets.

How it ends:

| Result | UEFI | Legacy BIOS |
| --- | --- | --- |
| Installed | unmounts CONFIG, reboots; BootNext makes the firmware start the installed system | unmounts CONFIG, shows **"Remove the USB key now"**, restarts as soon as the key is removed |
| Check mode | powers off | powers off |
| Failed | records the stage and error, stays up | same |

On a BIOS the live system runs from the key itself, so once the key is pulled out nothing can be
loaded from it any more. The installer prepares the restart in memory beforehand, watches `/dev`
(in RAM) for the key to disappear, and restarts with a direct system call.

---

## Who reads and writes what

| | Build | Admin | Firmware / GRUB | live-boot | Installer |
| --- | --- | --- | --- | --- | --- |
| **DINSTUX_ESP** | writes | | reads | | |
| **MBR boot code + DINSTUX_BIOS** (partition 4) | writes (grub-install) | | BIOS reads | | |
| **CONFIG**: `host.yml`, `storage.yml`, `certs/`, `keys/` | writes | edits | | | reads |
| **CONFIG**: `dark-instux/key.json`, `available-packages.txt` | writes | | | | reads |
| **CONFIG**: `dark-instux/status.json`, `preflight.json`, `report.yml`, `logs/` | | reads | | | writes |
| **CONFIG**: `dark-instux/DONE` | | deletes to reinstall | reads | | writes |
| **DINSTUX_PAY** | writes | | | reads | reads |

---

## Life cycle of a key

```mermaid
stateDiagram-v2
    [*] --> Built: dark-instux build
    Built --> Edited: admin edits host.yml (mode check)
    Edited --> Checked: boot, preflight OK, power off
    Edited --> Failed: boot, preflight problem
    Checked --> Ready: mode install
    Ready --> Installed: boot, installation OK, DONE written
    Ready --> Failed: boot, a stage fails
    Failed --> Edited: fix host.yml / storage.yml
    Installed --> Installed: boot again: UEFI returns to the firmware, BIOS asks to remove the key
    Installed --> Ready: delete dark-instux/DONE, set wipe_non_empty
```

| State | CONFIG shows | Booting the key |
| --- | --- | --- |
| Built | template `host.yml`, no `status.json` | check mode: preflight fails (the `CHANGEME` serial matches no disk), but `preflight.json` lists the machine's disks |
| Checked | `status.json` `checked`, `preflight.json` with the resolved disks | check again |
| Ready | `install.mode: install` | installs |
| Failed | `status.json` `failed` with `stage` and `error`, logs | starts over from preflight |
| Installed | `DONE`, `status.json` `done` | UEFI: returns to the firmware; BIOS: asks to remove the key |

A key installs **one** host. To install a second, identical host, build another key (or reuse this
one: edit `host.yml`, delete `DONE`).

---

## Inspecting a key

Replace `sdX` with the key's device (`lsblk -o NAME,SIZE,MODEL,TRAN`).

```sh
# The partitions, types, labels and identifiers (4 partitions; 3 on a --uefi-only key)
lsblk -o NAME,SIZE,FSTYPE,LABEL,PARTLABEL,PARTTYPENAME,PARTUUID,UUID /dev/sdX

# Legacy BIOS support: GRUB's boot code in the MBR (prints "GRUB" if present)
sudo dd if=/dev/sdX bs=440 count=1 2>/dev/null | grep -a -o GRUB

# ESP: not auto-mounted by desktops, mount it by hand
sudo mount -o ro /dev/sdX1 /mnt && find /mnt -type f | sort && cat /mnt/EFI/debian/grub.cfg
sudo umount /mnt

# CONFIG: usually auto-mounted
cat /media/$USER/CONFIG/dark-instux/key.json
dark-instux validate /media/$USER/CONFIG/host.yml

# PAYLOAD: verify the signature and every checksum
sudo mount -o ro /dev/sdX3 /mnt && dark-instux verify /mnt
jq '.distro, .release, .image_ref, (.files | length)' /mnt/dark-instux/manifest.json
sudo umount /mnt

# The live system's contents, without booting it
sudo mount -o ro /dev/sdX3 /mnt
sudo mount -o loop,ro /mnt/live/filesystem.squashfs /media/squash   # create the folder first
ls /media/squash/opt/dark-instux/lib
sudo umount /media/squash /mnt
```

On the workstation, the build cache shows exactly what was staged for the last key, without
mounting anything:

```
/var/tmp/dark-instux/<distro>-<release>/staging/
├── esp/       = partition 1
├── config/    = partition 2 (before your edits)
└── payload/   = partition 3
```
