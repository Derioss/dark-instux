# Tutorial: a French Xfce desktop on an old legacy-BIOS laptop (Debian 13, LVM)

This tutorial gives a second life to an old laptop, a Toshiba Satellite L300 from 2008: Debian 13
"trixie" with the complete Xfce desktop and LibreOffice, entirely in French. The laptop has a
legacy BIOS (no UEFI) and one disk. You test everything in QEMU with SeaBIOS first, then install
the laptop with the same files.

The files used here are in [`examples/tutorials/xfce-laptop/`](../../examples/tutorials/xfce-laptop/):

| File | What it is |
| --- | --- |
| `host.yml` | Identity, French locale, NetworkManager, the user account, the disk |
| `storage.yml` | BIOS boot partition, `/boot`, LVM with `/`, `/home` and swap |
| `packages.txt` | Xfce, LibreOffice, Firefox, French language packs, printing, firmware |

## Contents

1. [What you get](#what-you-get)
2. [Before you start: will Debian 13 run on this laptop?](#before-you-start-will-debian-13-run-on-this-laptop)
3. [Design choices](#design-choices)
4. [Prepare the files](#prepare-the-files)
5. [Build the key](#build-the-key)
6. [Test in QEMU (SeaBIOS)](#test-in-qemu-seabios)
7. [Check the installed system](#check-the-installed-system)
8. [Install the real laptop](#install-the-real-laptop)
9. [Troubleshooting old hardware](#troubleshooting-old-hardware)

---

## What you get

| Setting | Value |
| --- | --- |
| Distribution | Debian 13 (trixie), amd64 |
| Boot | Legacy BIOS: GRUB in the disk's MBR boot code |
| Host name | `toshiba-l300.home.arpa` (`home.arpa` is the name reserved for home networks, RFC 8375) |
| Language | French (`fr_FR.UTF-8`) everywhere: desktop, LibreOffice, Firefox, messages |
| Time zone, keyboard, NTP | `Europe/Paris`, French AZERTY, `fr.pool.ntp.org` |
| Network | NetworkManager: wired DHCP at once, Wi-Fi from the panel applet |
| User | `marie`: graphical login with her password, sudo with the same password |
| Desktop | Xfce 4.20 with LightDM, LibreOffice, Firefox ESR, PipeWire sound, CUPS printing |
| Repositories | `deb.debian.org` and `security.debian.org`, components `main contrib non-free-firmware` |

The disk:

```mermaid
flowchart LR
    subgraph DISK["os-disk (GPT)"]
        bios["p1 · 1 MiB<br/>BIOS boot<br/>(GRUB core)"]
        boot["p2 · 1 GiB<br/>ext4 /boot"]
        pv["p3 · rest<br/>LVM PV"]
    end
    pv --> vg["vg_laptop"]
    vg --> root["root · 30 %<br/>ext4 /"]
    vg --> home["home · 55 %<br/>ext4 /home"]
    vg --> swap["swap · 5 %"]
    vg --> free["10 % free"]
```

| Mount point | Device | Size | File system |
| --- | --- | --- | --- |
| (none) | `p1` | 1 MiB | BIOS boot partition |
| `/boot` | `p2` | 1 GiB | ext4 |
| `/` | `vg_laptop/root` | 30 % of the VG | ext4, `errors=remount-ro` |
| `/home` | `vg_laptop/home` | 55 % | ext4 |
| swap | `vg_laptop/swap` | 5 % | swap |

On a 160 GB disk: about 48 GB for the system, 87 GB for documents, 8 GB of swap and 16 GB left
free.

---

## Before you start: will Debian 13 run on this laptop?

**A 64-bit processor is required.** Debian 13 no longer provides 32-bit PC (i386) installation
images or kernels, and dark-instux installs amd64 only. Most Satellite L300 models have a 64-bit
processor (Core 2 Duo, Pentium Dual-Core, Celeron 900 series...). To be sure, run this from any
Linux live system on the laptop:

```sh
grep -qw lm /proc/cpuinfo && echo "64-bit: OK" || echo "32-bit only: Debian 13 will not run"
```

**Memory.** Xfce itself is light, but Firefox and LibreOffice want memory: 2 GB is the practical
minimum, 4 GB (the maximum of most L300) is comfortable. A cheap SSD instead of the original hard
disk makes the biggest difference of all.

**Disk.** At least 40 GB (`storage.yml` asks for 30 GiB of LVM).

---

## Design choices

**Legacy BIOS on a GPT disk.** dark-instux partitions disks with GPT. On a BIOS machine, GRUB
writes its first stage into the disk's MBR boot code (the BIOS only ever reads that sector) and
its core into the 1 MiB **BIOS boot partition**: this is GRUB's standard layout on BIOS
machines. The BIOS still "boots the MBR". Because the laptop boots the key in legacy mode, the
installer installs the BIOS GRUB (`grub-pc`), configures `grub-pc/install_devices` so that
future GRUB updates rewrite the right disk, and asks you to remove the key at the end (a BIOS has
no boot entries to set). No ESP is needed: this layout cannot boot in UEFI mode, and
`dark-instux validate` says so (`boots: legacy BIOS`).

Some old BIOSes refuse to boot a disk whose partition table has no "active" entry, which is the
case of GPT's protective MBR. If the laptop does not list the key, rebuild it with
`--pmbr-boot-flag`; the installer then marks the installed disk the same way.

**LVM, the usual desktop way.** A separate `/boot` outside LVM (simple for GRUB), then `/`,
`/home` and swap as logical volumes, with free space kept back. Reinstalling the system later
keeps `/home`; growing `/` or `/home` is one command (`lvextend -r`).

**ext4, not XFS.** A desktop may need to shrink `/home` some day to give space to `/`; ext4
shrinks (offline), XFS never does. `errors=remount-ro` on `/` is Debian's default: an old disk
that starts failing stops writing instead of corrupting the file system.

**Swap.** 5 % of the volume group, about the laptop's RAM on a typical 120-250 GB disk. It
helps a 2-4 GB machine survive a big LibreOffice document with many browser tabs.

**Packages.** A desktop expects the packages its tasks recommend (fonts, themes, applets,
codecs), so the key is built with `--install-recommends`. The list:

| Packages | Why |
| --- | --- |
| `task-desktop`, `task-xfce-desktop`, `xfce4-goodies` | The full Xfce desktop with LightDM and the Xfce extras (panel plugins, screenshooter, task manager...) |
| `task-french`, `task-french-desktop` | French language support: translations, dictionaries, fonts |
| `network-manager`, `network-manager-gnome` | NetworkManager and its panel applet, for Wi-Fi |
| `pipewire-audio` | Sound |
| `libreoffice`, `libreoffice-gtk3` | The complete office suite, integrated with GTK themes |
| `libreoffice-l10n-fr`, `libreoffice-help-fr` | LibreOffice menus and help in French |
| `hunspell-fr`, `hyphen-fr`, `mythes-fr` | French spelling, hyphenation, thesaurus |
| `firefox-esr`, `firefox-esr-l10n-fr` | Firefox in French |
| `cups`, `system-config-printer` | Printing |
| `unattended-upgrades` | Security updates installed automatically |
| `firmware-realtek`, `firmware-atheros`, `firmware-iwlwifi`, `firmware-amd-graphics`, `firmware-misc-nonfree` | Firmware for the network and graphics chips the L300 range shipped with |
| `intel-microcode`, `amd64-microcode` | Processor fixes |

The firmware and microcode are in Debian's `non-free-firmware` component, hence
`--apt-components main,contrib,non-free-firmware`. The installed system keeps the same
components in `/etc/apt/sources.list.d/debian.sources`, so their updates arrive too.

**NetworkManager** (`network.backend: networkmanager`) instead of Debian's server default
(systemd-networkd): a laptop moves between networks and the user picks Wi-Fi from the panel.
With no interface listed, wired connections use DHCP.

**One account.** dark-instux creates one administrator: here it is the laptop's user, `marie`,
with a password (to log in) and sudo (asks for the same password). No SSH key, no SSH login
needed.

---

## Prepare the files

```sh
cp -r examples/tutorials/xfce-laptop ~/toshiba-l300
cd ~/toshiba-l300
openssl passwd -6        # Marie's password, twice; paste the result into admin.password_hash
dark-instux validate host.yml
# OK: toshiba-l300.home.arpa, 1 disk alias(es), mode check, boots: legacy BIOS
```

Change `admin.name` if the user is not Marie (lowercase letters, digits, `-`).

---

## Build the key

For the lab, an image file:

```sh
sudo dark-instux build --distro debian --release trixie \
     --storage storage.yml --host host.yml --packages-file packages.txt \
     --install-recommends --apt-components main,contrib,non-free-firmware \
     --image /var/tmp/l300-key.img
```

The workstation needs BIOS GRUB to write the key's BIOS boot code: `grub-pc-bin` on
Debian/Ubuntu, `grub2-pc-modules` and `grub2-tools` on Fedora. The build stops early with this hint if it is
missing.

The payload is large (a full desktop with LibreOffice and its recommendations: a few GB). The
build sizes the image to fit; a real key needs 16 GB to be comfortable.

---

## Test in QEMU (SeaBIOS)

QEMU without firmware files boots **SeaBIOS**, a legacy BIOS: exactly the laptop's situation.

```sh
LAB=/var/tmp/l300
mkdir -p $LAB
qemu-img create -f qcow2 $LAB/disk.qcow2 60G
```

Save as `$LAB/run.sh`: a SATA disk with the serial of `host.yml`, the key on USB, a sound card,
a USB tablet for a mouse that follows the cursor, and the QEMU monitor on the terminal.

```sh
#!/bin/sh
LAB=/var/tmp/l300
exec qemu-system-x86_64 -enable-kvm -cpu host -m 2048 -smp 2 -machine q35 \
  -vga std -display gtk -device qemu-xhci -device usb-tablet \
  -drive if=none,id=key,format=raw,file=/var/tmp/l300-key.img \
  -device usb-storage,drive=key,removable=on,bootindex=1,id=usbkey \
  -device ahci,id=ahci \
  -drive if=none,id=d0,format=qcow2,file=$LAB/disk.qcow2 \
  -device ide-hd,drive=d0,bus=ahci.0,serial=L300DISK01,bootindex=2 \
  -audiodev pa,id=snd -device intel-hda -device hda-duplex,audiodev=snd \
  -nic user,model=e1000 \
  -monitor stdio
```

```sh
chmod +x $LAB/run.sh
```

(`-m 2048` mimics the laptop; use `-audiodev pipewire` or remove the two audio options if your
workstation has no PulseAudio/PipeWire server.)

### First boot: check mode

```sh
$LAB/run.sh
```

The key boots in BIOS mode, identifies the disk without writing, saves
`dark-instux/preflight.json` and powers off. Read it and switch to install mode:

```sh
LOOP=$(sudo losetup --find --show --partscan /var/tmp/l300-key.img)
sudo mount ${LOOP}p2 /mnt
sudo python3 -m json.tool /mnt/dark-instux/preflight.json | grep -E '"boot_mode"|"path"|"problems"'
#   "boot_mode": "bios",   os-disk -> /dev/sda,   "problems": []
sudo sed -i 's/^  mode: check /  mode: install /' /mnt/host.yml
dark-instux validate /mnt/host.yml
sudo umount /mnt && sudo losetup -d $LOOP
```

### Second boot: installation

```sh
$LAB/run.sh
```

The installation takes longer than a server's (thousands of desktop packages, from the key, with
no download). At the end, tty1 says:

```
 dark-instux: INSTALLATION COMPLETE (toshiba-l300.home.arpa)

     Remove the USB key now.
     The machine restarts by itself as soon as the key is removed.
```

"Pull out" the virtual key at the `(qemu)` prompt of the terminal:

```
(qemu) device_del usbkey
```

The machine restarts on its disk: the GRUB menu, then the LightDM login screen in French.

---

## Check the installed system

Log in as `marie` on the graphical screen. The desktop, the menus and LibreOffice are in
French; the keyboard is AZERTY. Then open a terminal (`Ctrl+Alt+T`):

```sh
localectl                          # LANG=fr_FR.UTF-8, disposition X11 : fr
timedatectl                        # Europe/Paris
lsblk -o NAME,SIZE,TYPE,FSTYPE,MOUNTPOINTS
sudo vgs ; sudo lvs                # vg_laptop: root, home, swap; VFree about 10 %
swapon --show
nmcli device                       # the wired card "connecté"
cat /etc/apt/sources.list.d/debian.sources     # Components: main contrib non-free-firmware
sudo apt update
systemctl is-enabled unattended-upgrades
```

Also try: LibreOffice Writer (*Outils > Langue* shows French spelling), sound (the volume applet
plays a test sound with PipeWire), and *Paramètres d'impression* in the settings menu to add a printer.

GRUB in the MBR, BIOS-style:

```sh
sudo debconf-show grub-pc | grep install_devices      # /dev/disk/by-id/ata-..._L300DISK01
```

---

## Install the real laptop

1. **The disk matcher.** Old laptop disks report their serial number in most cases, but the
   sticker is often hidden under the battery or the disk cover. The simplest is to let check
   mode tell you: boot the key once **unchanged**, then read the disk list in
   `dark-instux/preflight.json` on the key, and write the matcher. Because the laptop has a single
   internal disk, matching on the transport is also safe (the USB key is never a candidate):

   ```yaml
   storage:
     disks:
       os-disk: {transport: sata}          # the only SATA disk of the laptop
   ```

   Check mode then confirms it matched exactly one disk. If `preflight.json` shows another
   `transport` (for example when the BIOS has the SATA controller in IDE "compatibility" mode),
   match on `model` instead.

2. **Old data.** The laptop's disk still holds its old system: set
   `storage.wipe_non_empty: true`, or the installer refuses to erase it.

3. **Build on a USB key** (16 GB recommended):

   ```sh
   lsblk -d -o NAME,SIZE,MODEL,TRAN,RM                # find the key, for example /dev/sdb
   sudo dark-instux build --distro debian --release trixie \
        --storage storage.yml --host host.yml --packages-file packages.txt \
        --install-recommends --apt-components main,contrib,non-free-firmware \
        --device /dev/sdb
   ```

4. **Boot from the key.** On Toshiba laptops, press **F12** at power on for the boot menu and
   choose the USB device (or *F2* for the BIOS setup and its boot order). Use a USB port
   directly on the laptop, not a hub.

5. Check mode first, then `mode: install` (edit `host.yml` on the key's CONFIG partition from
   any computer: it is a FAT32 partition), boot again. When the screen says so, **remove the key**:
   the laptop restarts on its disk.

---

## Troubleshooting old hardware

| Symptom | Fix |
| --- | --- |
| The key is not in the F12 menu | Try another USB port; enable USB boot in the BIOS setup; rebuild the key with `--pmbr-boot-flag` (the installed disk then gets the same treatment) |
| The BIOS says "No bootable device" with the key in | Was the key built with `--uefi-only`? It has no BIOS boot code then: rebuild without it |
| After removing the key: "Missing operating system" or a blinking cursor | The BIOS ignores GPT disks without an active entry. Rebuild the key with `--pmbr-boot-flag` and reinstall: the installer marks the disk active too |
| No Wi-Fi network in the applet | `lspci -nn \| grep -i net` gives the Wi-Fi chip; `sudo dmesg \| grep -i firmware` shows a missing firmware. Some Realtek chips of that time have no driver in current kernels: a small USB Wi-Fi adapter is the simple fix |
| Wi-Fi off and will not turn on | Laptops of that time often have a hardware Wi-Fi switch on an edge: slide it on, then check `rfkill list` |
| Very slow | Add memory (up to 4 GB), replace the hard disk with an SSD, use fewer Firefox tabs |
