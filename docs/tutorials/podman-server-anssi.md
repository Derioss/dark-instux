# Tutorial: a hardened Debian 13 Podman server (UEFI, RAID 1, ANSSI partitioning)

This tutorial builds `podman01.infra.example.org`, a Debian 13 "trixie" server that runs
containers with Podman under systemd. It uses four disks in two RAID 1 pairs and follows the
partitioning recommendation of the ANSSI hardening guide. You first test everything in QEMU,
then install the real machine with the same files.

The files used here are in [`examples/tutorials/podman-server/`](../../examples/tutorials/podman-server/):

| File | What it is |
| --- | --- |
| `host.yml` | Identity, locale, network, admin account, disk aliases |
| `storage.yml` | RAID 1 + LVM + XFS layout with the ANSSI mount options |
| `packages.txt` | Podman and its tools, auditd, AppArmor, operations tools |

## Contents

1. [What you get](#what-you-get)
2. [Design choices](#design-choices)
3. [Prepare the files](#prepare-the-files)
4. [Build the key](#build-the-key)
5. [Test in QEMU](#test-in-qemu)
6. [Check the installed system](#check-the-installed-system)
7. [Finish the hardening](#finish-the-hardening)
8. [Run containers with Podman and systemd](#run-containers-with-podman-and-systemd)
9. [Test a disk failure](#test-a-disk-failure)
10. [Install the real server](#install-the-real-server)
11. [Caveats](#caveats)

---

## What you get

| Setting | Value |
| --- | --- |
| Distribution | Debian 13 (trixie), amd64 |
| Boot | UEFI with Secure Boot (the key is built `--uefi-only`) |
| Host name | `podman01.infra.example.org` |
| Language | English (`en_US.UTF-8`): logs and messages stay searchable |
| Time zone, keyboard, NTP | `Europe/Paris`, French AZERTY, `fr.pool.ntp.org` |
| Network | systemd-networkd, static address |
| Admin account | `sysadmin`: SSH key, sudo **with** a password |
| Repositories | `deb.debian.org` (trixie, trixie-updates) and `security.debian.org` |
| Containers | Podman 5 with Quadlet (systemd units), rootless, storage on `/srv` |

The disks:

```mermaid
flowchart LR
    sa["sys-a"] & sb["sys-b"] --> md10["md10 RAID 1<br/>metadata 1.0"] & md11["md11 RAID 1"] & md12["md12 RAID 1"]
    md10 --> esp["FAT32 /boot/efi"]
    md11 --> boot["XFS /boot"]
    md12 --> vgsys["LVM vg_sys"] --> sysl["XFS: / · /usr · /opt · /home<br/>/tmp · /var · /var/tmp<br/>+ swap"]
    da["data-a"] & db["data-b"] --> md20["md20 RAID 1"] --> vgdata["LVM vg_data"] --> datal["XFS: /srv · /var/log<br/>/var/log/audit"]
```

| Mount point | Device | Size (% of the VG) | File system | Options (ANSSI R28) |
| --- | --- | --- | --- | --- |
| `/boot/efi` | `md10` | 1 GiB | FAT32 | `umask=0077,nosuid,nodev,noexec` |
| `/boot` | `md11` | 1 GiB | XFS | `nosuid,nodev,noexec` |
| `/` | `vg_sys/root` | 10 % | XFS | (defaults) |
| `/usr` | `vg_sys/usr` | 15 % | XFS | `nodev` |
| `/opt` | `vg_sys/opt` | 5 % | XFS | `nosuid,nodev` |
| `/home` | `vg_sys/home` | 5 % | XFS | `nosuid,nodev,noexec` |
| `/tmp` | `vg_sys/tmp` | 5 % | XFS | `nosuid,nodev,noexec` |
| `/var` | `vg_sys/var` | 20 % | XFS | `nosuid,nodev,noexec` |
| `/var/tmp` | `vg_sys/var_tmp` | 5 % | XFS | `nosuid,nodev,noexec` |
| swap | `vg_sys/swap` | 5 % | swap | |
| `/srv` | `vg_data/srv` | 75 % | XFS | `nosuid,nodev` |
| `/var/log` | `vg_data/var_log` | 12 % | XFS | `nosuid,nodev,noexec` |
| `/var/log/audit` | `vg_data/var_log_audit` | 3 % | XFS | `nosuid,nodev,noexec` |

About 30 % of `vg_sys` and 10 % of `vg_data` stay free. Sizes are percentages, so the same file
fits the 64 GB disks of the lab and the real disks; adjust them for your capacity.

---

## Design choices

**ANSSI partitioning.** The ANSSI guide *Recommandations de configuration d'un système
GNU/Linux* (BP-028, v2.0), recommendation **R28 "Partitionnement type"**, lists the separate
partitions of a hardened system and their mount options. The table above applies it as written,
plus a separate `/var/log/audit` (recommended by the ANSSI profiles of ComplianceAsCode, so that
a burst of logs cannot fill the audit trail). `/proc` gets `hidepid=2` after the installation
(see [Finish the hardening](#finish-the-hardening)). The guide:
[French](https://cyber.gouv.fr/sites/default/files/document/fr_np_linux_configuration-v2.0.pdf),
[English](https://cyber.gouv.fr/sites/default/files/document/linux_configuration-en-v2.pdf).

**`noexec` on `/var` and `/tmp` versus dpkg.** The guide itself warns that Debian's package
manager runs scripts from `/var`. dark-instux handles both moments:

- during the installation, it remounts these file systems `exec` until the end;
- on the installed system, it writes `/etc/apt/apt.conf.d/50dark-instux-noexec`, an apt hook that
  remounts `/var`, `/tmp` and `/var/tmp` `exec` while dpkg runs and `noexec` afterwards.
  Upgrades (manual or `unattended-upgrades`) work without any action.

**XFS everywhere it can be.** XFS for `/boot` and every logical volume. The exceptions are
forced: the ESP must be FAT32 (UEFI reads nothing else), and swap is swap. XFS grows online
(`lvextend -r`) but never shrinks, hence the free space left in each volume group.

**The ESP on RAID 1, carefully.** The firmware does not know Linux RAID. With md **metadata 1.0**
the RAID superblock sits at the end of the partition, so the firmware sees each member as an
ordinary FAT32 file system and can boot from either disk. dark-instux creates one UEFI boot entry per
member (labelled `Debian`), so the server still boots when either system disk is dead. Never let
anything write to one ESP member directly (outside Linux): md would not know and the copies
would differ; the monthly `checkarray` run of mdadm reports such mismatches.

**System disks and data disks.** `sys-a`/`sys-b` hold the operating system; `data-a`/`data-b`
hold what grows: `/srv` (containers) and the logs. A log storm or a big image pull cannot fill
`/` or `/var`.

**Containers on `/srv`, not in `/home` or `/var`.** Container storage needs `exec`. `/home` and
`/var` are `noexec`, so rootless containers live in the home of a service account placed on
`/srv` (`nosuid,nodev`, as R28 allows), and rootful storage, if you need it, is moved there too.
`nosuid` on `/srv` means set-uid programs **inside** containers (`sudo`, `su`) do not gain
privileges; well-built images do not rely on them.

**Packages.** The key is built **without** Recommends, to keep the system small (ANSSI R58:
install only what is needed). Podman's useful recommendations are listed explicitly in
`packages.txt`:

| Package | Why |
| --- | --- |
| `podman`, `crun`, `conmon` | The engine, its OCI runtime and container monitor |
| `netavark`, `aardvark-dns` | Container networks and name resolution between containers |
| `passt` | `pasta`, the default rootless network of Podman 5 |
| `uidmap` | `newuidmap`/`newgidmap`: rootless user namespaces |
| `catatonit` | Small init for `--init` and pods |
| `dbus-user-session` | The systemd user instance: rootless cgroups v2 and Quadlet user units |
| `systemd-container` | `machinectl shell user@`: a real login session for the service account |
| `buildah`, `skopeo` | Build images; inspect and copy them between registries |
| `nftables`, `iptables` | Firewall back ends used by netavark |
| `apparmor`, `apparmor-utils` | Podman confines each container with the `containers-default` profile |
| `auditd` | The audit trail, on its own volume |
| `unattended-upgrades` | Security updates |
| `smartmontools`, `nvme-cli` | Disk health |
| `bash-completion`, `curl`, `vim` | Comfort |

The dark-instux baseline already brings the kernel, the signed boot chain, OpenSSH, chrony, sudo,
mdadm, LVM and the file system tools.

**English with French settings.** `locale.lang: en_US.UTF-8` keeps messages and logs in English
(easier to search and to share with support); time zone, keyboard and NTP are French.

---

## Prepare the files

Copy the example to a working folder:

```sh
cp -r examples/tutorials/podman-server ~/podman01
cd ~/podman01
```

Edit `host.yml`:

1. Replace the password hash. sudo asks for this password:

   ```sh
   openssl passwd -6          # type the password twice, paste the result into admin.password_hash
   ```

2. Replace the SSH key with your public key (`cat ~/.ssh/id_ed25519.pub`).

3. Leave the rest as it is for the QEMU lab: the disk serials, the MAC address and the
   `10.0.2.x` addresses match the virtual machine below. Lines marked `REAL:` are the ones to
   change for the real server (see [Install the real server](#install-the-real-server)).

Check the files:

```sh
dark-instux validate host.yml
# OK: podman01.infra.example.org, 4 disk alias(es), mode check, boots: UEFI
```

`install.mode` stays `check` for now: the first boot only identifies the disks.

---

## Build the key

For the lab, build an **image file** instead of writing a USB key:

```sh
sudo dark-instux build --distro debian --release trixie \
     --storage storage.yml --host host.yml --packages-file packages.txt \
     --uefi-only --image /var/tmp/podman01-key.img
```

- `--uefi-only`: this server boots UEFI only; no BIOS GRUB on the key.
- No `--install-recommends`: only the listed packages and their dependencies.
- No `--apt-components`: `main` is enough. A real server whose network card or RAID controller
  needs firmware adds `--apt-components main,non-free-firmware` and the firmware package.

The first build downloads the Debian image and the packages; later builds reuse the cache.

---

## Test in QEMU

On the workstation you need `qemu-system-x86`, `ovmf` and `qemu-utils` (Debian/Ubuntu package
names; on Fedora: `qemu-kvm`, `edk2-ovmf`, `qemu-img`, with firmware files under
`/usr/share/edk2/ovmf/`).

### Create the four disks and the firmware variables

```sh
LAB=/var/tmp/podman01
mkdir -p $LAB
qemu-img create -f qcow2 $LAB/sys-a.qcow2 64G
qemu-img create -f qcow2 $LAB/sys-b.qcow2 64G
qemu-img create -f qcow2 $LAB/data-a.qcow2 100G
qemu-img create -f qcow2 $LAB/data-b.qcow2 100G
cp /usr/share/OVMF/OVMF_VARS_4M.ms.fd $LAB/vars.fd      # Microsoft keys enrolled: Secure Boot on
```

The qcow2 files are sparse: they use only what is written.

### The start command

Save this as `$LAB/run.sh`. The system disks are NVMe, the data disks SATA, each with the serial
that `host.yml` expects; the network card has the MAC address of `host.yml`.

```sh
#!/bin/sh
LAB=/var/tmp/podman01
exec qemu-system-x86_64 -enable-kvm -cpu host -m 4096 -smp 4 \
  -machine q35,smm=on -global driver=cfi.pflash01,property=secure,value=on \
  -drive if=pflash,format=raw,unit=0,readonly=on,file=/usr/share/OVMF/OVMF_CODE_4M.secboot.fd \
  -drive if=pflash,format=raw,unit=1,file=$LAB/vars.fd \
  -device qemu-xhci \
  -drive if=none,id=key,format=raw,file=/var/tmp/podman01-key.img \
  -device usb-storage,drive=key,removable=on,bootindex=3,id=usbkey \
  -drive if=none,id=sysa,format=qcow2,file=$LAB/sys-a.qcow2 \
  -device nvme,drive=sysa,serial=SYS0A001,bootindex=1 \
  -drive if=none,id=sysb,format=qcow2,file=$LAB/sys-b.qcow2 \
  -device nvme,drive=sysb,serial=SYS0B001,bootindex=2 \
  -device ahci,id=ahci \
  -drive if=none,id=dataa,format=qcow2,file=$LAB/data-a.qcow2 \
  -device ide-hd,drive=dataa,bus=ahci.0,serial=DATA0A01 \
  -drive if=none,id=datab,format=qcow2,file=$LAB/data-b.qcow2 \
  -device ide-hd,drive=datab,bus=ahci.1,serial=DATA0B01 \
  -nic user,model=virtio-net-pci,mac=52:54:00:00:01:10,romfile=,hostfwd=tcp::2222-:22,hostfwd=tcp::8080-:8080
```

```sh
chmod +x $LAB/run.sh
```

The boot order prefers the system disks (`bootindex=1` and `2`) and then the key (`3`). Blank
disks are skipped, so the key boots the first time; once installed, the disks boot.
`romfile=` removes the network boot ROM so OVMF does not try PXE first.

### First boot: check mode

```sh
$LAB/run.sh
```

The key boots, resolves the four aliases without writing anything, saves the result in
`dark-instux/preflight.json` on the CONFIG partition and powers off. Read it:

```sh
LOOP=$(sudo losetup --find --show --partscan /var/tmp/podman01-key.img)
sudo mount ${LOOP}p2 /mnt
sudo python3 -m json.tool /mnt/dark-instux/preflight.json | less      # "aliases": sys-a -> /dev/nvme0n1, ...
```

Each alias must point to exactly one disk and `problems` must be empty. Then switch to install
mode on the key itself:

```sh
sudo sed -i 's/^  mode: check /  mode: install /' /mnt/host.yml
grep 'mode:' /mnt/host.yml                       # mode: install
dark-instux validate /mnt/host.yml                   # also checks the packages against the key
sudo umount /mnt && sudo losetup -d $LOOP
```

### Second boot: installation

```sh
$LAB/run.sh
```

tty1 shows the installer's progress (`Alt+F2` in the QEMU window gives a root shell on the
live system if you want to watch `/proc/mdstat`). The installation partitions the four disks,
builds the arrays, installs the packages from the key, configures the system, installs GRUB on
both ESP members with one UEFI entry each, sets `BootNext` and reboots into the installed system.

Booting again with the key still attached is harmless: the key sees its `DONE` marker and hands
over to the disks.

---

## Check the installed system

From the workstation:

```sh
ssh -p 2222 sysadmin@localhost
```

**RAID** — four arrays, all `[UU]`. The arrays resync once after the installation (`resync =`
with a percentage): the system is usable meanwhile.

```sh
cat /proc/mdstat
sudo mdadm --detail /dev/md10 | grep -E 'Version|State|/dev/'      # Version : 1.0 for the ESP
```

**LVM and file systems**

```sh
sudo vgs ; sudo lvs
lsblk -o NAME,SIZE,TYPE,FSTYPE,MOUNTPOINTS
findmnt -o TARGET,SOURCE,FSTYPE,OPTIONS -t xfs,vfat
```

`findmnt` must show the options of the table above (`nosuid,nodev,noexec` on `/var`,
`/var/log`, `/home`, `/tmp`...).

**Boot entries** — one per system disk, both labelled `Debian`, both first in `BootOrder`:

```sh
sudo efibootmgr -v
sudo dmesg | grep -i 'secure boot'      # secureboot: Secure boot enabled
```

**Locale and time**

```sh
localectl                     # System Locale: LANG=en_US.UTF-8, X11 Layout: fr
timedatectl                   # Time zone: Europe/Paris
chronyc sources               # *.fr.pool.ntp.org servers
```

**Repositories**

```sh
cat /etc/apt/sources.list.d/debian.sources
sudo apt update               # deb.debian.org and security.debian.org
```

**dpkg with noexec** — the hook in action:

```sh
cat /etc/apt/apt.conf.d/50dark-instux-noexec
sudo apt install --reinstall -y bash-completion     # works; /var is noexec again afterwards:
findmnt -no OPTIONS /var
```

---

## Finish the hardening

### Hide other users' processes (`/proc` with `hidepid=2`)

R28 asks for `hidepid=2` on `/proc`. systemd-logind must still see every process, so give it a
dedicated group:

```sh
sudo groupadd --system proc
echo 'proc /proc proc defaults,hidepid=2,gid=proc 0 0' | sudo tee -a /etc/fstab
sudo mkdir -p /etc/systemd/system/systemd-logind.service.d
printf '[Service]\nSupplementaryGroups=proc\n' | sudo tee /etc/systemd/system/systemd-logind.service.d/hidepid.conf
sudo systemctl daemon-reload
sudo systemctl restart systemd-logind
sudo mount -o remount /proc
```

Check: `ps aux` as `sysadmin` (without sudo) only lists your own processes. Add monitoring
agents that must see every process to the `proc` group.

### Persistent journal

The journal (container logs included, see below) must be written under `/var/log`, which is on
the data RAID:

```sh
ls -d /var/log/journal || { sudo mkdir -p /var/log/journal && sudo systemctl restart systemd-journald; }
journalctl --disk-usage
```

### Security updates and audit

```sh
systemctl status unattended-upgrades auditd
sudo dpkg-reconfigure -plow unattended-upgrades     # answer Yes: daily security updates
```

### RAID alerts

mdadm mails `root` when an array degrades, but this system has no mail server. Install and
configure the mail relay of your organisation (for example `postfix` as a satellite system or
`dma`), then check `MAILADDR` in `/etc/mdadm/mdadm.conf` and send a test alert:

```sh
sudo mdadm --monitor --scan --oneshot --test
```

The rest of BP-028 (kernel parameters, services, access control) is beyond partitioning; apply it
with your configuration management tool.

---

## Run containers with Podman and systemd

### A service account on `/srv`

Containers run **rootless**, under an account whose home is on `/srv` (`exec` allowed, data RAID):

```sh
sudo useradd --create-home --home-dir /srv/podapps --shell /bin/bash podapps
sudo passwd --lock podapps                  # no password: reached through sudo only
grep podapps /etc/subuid /etc/subgid        # podapps:100000:65536 in both files
sudo loginctl enable-linger podapps         # its systemd user instance runs without a login
```

If `/etc/subuid` has no line for `podapps`, add one:
`sudo usermod --add-subuids 200000-265535 --add-subgids 200000-265535 podapps`.

Open a real login session as `podapps` (`sudo -u` does not create one; Podman and
`systemctl --user` need it):

```sh
sudo machinectl shell podapps@
podman info --format '{{.Store.GraphRoot}} | {{.Host.OCIRuntime.Name}} | {{.Host.NetworkBackend}} | AppArmor: {{.Host.Security.AppArmorEnabled}}'
# /srv/podapps/.local/share/containers/storage | crun | netavark | AppArmor: true
```

### A container as a systemd service (Quadlet)

Quadlet turns a small `.container` file into a systemd service. Still as `podapps`:

```sh
mkdir -p ~/.config/containers/systemd
cat > ~/.config/containers/systemd/web-demo.container <<'EOF'
[Unit]
Description=Demo web server (nginx)

[Container]
Image=docker.io/library/nginx:stable
PublishPort=8080:80
AutoUpdate=registry

[Service]
Restart=always

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user start web-demo.service
systemctl --user status web-demo.service
curl -sI http://localhost:8080 | head -1        # HTTP/1.1 200 OK
```

From the workstation, through QEMU's port forwarding: `curl -sI http://localhost:8080`.

- `WantedBy=default.target` starts the service at boot (thanks to lingering); generated
  services cannot be enabled with `systemctl enable`.
- Logs go to the journal: `journalctl --user -u web-demo` (stored in `/var/log/journal`, on the
  data RAID).
- `AutoUpdate=registry` plus `systemctl --user enable --now podman-auto-update.timer` pulls new
  image versions and restarts the service daily.
- A rootless container cannot publish ports below 1024. Use 8080/8443 behind a load balancer, or
  allow it system-wide with `net.ipv4.ip_unprivileged_port_start`.

Leave the session with `exit`.

### Rootful containers (only if you need them)

Rootful Podman stores images in `/var/lib/containers`, on `/var`, which is `noexec`: containers
would not start. Move the storage to `/srv` **before** the first rootful `podman` command:

```sh
sudo mkdir -p /srv/containers/storage
sudo tee /etc/containers/storage.conf >/dev/null <<'EOF'
[storage]
driver = "overlay"
runroot = "/run/containers/storage"
graphroot = "/srv/containers/storage"
EOF
sudo podman info --format '{{.Store.GraphRoot}}'      # /srv/containers/storage
```

Quadlet files for rootful services go in `/etc/containers/systemd/`.

---

## Test a disk failure

Shut the VM down (`sudo poweroff`), then remove a system disk: in `run.sh`, delete the two lines
of `sysa` and start it again. The firmware boots the second UEFI entry (the ESP copy on `sys-b`),
and the arrays start degraded after a short wait:

```sh
cat /proc/mdstat                   # md10, md11, md12: [_U] or [U_]
```

Put the lines back and start again. The returning disk is out of date, so md keeps it out of the
arrays: add its partitions back by hand (names from `lsblk`; here the returning disk is
`nvme0n1`):

```sh
sudo mdadm /dev/md10 --add /dev/nvme0n1p1
sudo mdadm /dev/md11 --add /dev/nvme0n1p2
sudo mdadm /dev/md12 --add /dev/nvme0n1p3
watch cat /proc/mdstat             # recovery, then [UU]
```

To replace a disk with a **new** one, copy the partition table from the surviving disk first
(`sudo apt install gdisk`, then
`sudo sgdisk /dev/nvme1n1 -R /dev/nvme0n1 && sudo sgdisk -G /dev/nvme0n1`), add the partitions
as above, then recreate its UEFI entry:

```sh
sudo efibootmgr --create --disk /dev/nvme0n1 --part 1 --label Debian --loader '\EFI\debian\shimx64.efi'
```

Test the data pair the same way with `dataa`/`datab` (array `md20`).

---

## Install the real server

1. **Disks.** Replace the serials with the real ones. Scan each drive's barcode, or let the
   check mode report them (see the main README, *Step 3: identify the disks*):

   ```sh
   dark-instux set-disk --write host.yml sys-a        # scan the barcode, Enter
   ```

   Hardware RAID controllers must present the four disks individually (HBA / JBOD / IT mode):
   this layout uses Linux software RAID.

2. **Network.** Replace the `REAL:` lines: the MAC address of the production interface, its
   address, the gateway, your DNS servers and NTP servers. Without `interfaces`, every wired
   interface uses DHCP.

3. **Reinstalling** a machine that already has data: set `storage.wipe_non_empty: true`.

4. **Build on a USB key** (8 GB or more):

   ```sh
   lsblk -d -o NAME,SIZE,MODEL,TRAN,RM          # find the key, for example /dev/sdb
   sudo dark-instux build --distro debian --release trixie \
        --storage storage.yml --host host.yml --packages-file packages.txt \
        --uefi-only --device /dev/sdb
   ```

5. **Firmware settings of the server:** UEFI mode, Secure Boot on, boot from USB allowed.

6. Boot the key once in **check** mode, read `dark-instux/preflight.json` on the key, switch to
   `install`, boot again. The server reboots on its disks at the end.

---

## Caveats

- **XFS `/boot`.** GRUB 2.12 (trixie) reads the XFS features that trixie's `mkfs.xfs` enables.
  If a future change breaks it, the installation fails loudly at the boot loader step (it never
  leaves a half-bootable system): change `/boot` to `ext4` in `storage.yml` and rebuild.
- **`/tmp`.** Debian 13 mounts a tmpfs on `/tmp` by default; the `/tmp` volume of `storage.yml`
  replaces it (an fstab entry wins). R28 prefers a tmpfs; to get it back, remove the `tmp`
  logical volume and its file system line from `storage.yml`, and add
  `tmpfs /tmp tmpfs nosuid,nodev,noexec,size=2G 0 0` to `/etc/fstab` after the installation.
- **Separate `/usr`.** Supported: Debian's initramfs mounts `/usr` before switching to the
  installed system.
- **`/boot` with `noexec`** is fine for GRUB and kernel updates (nothing is executed from it).
  R28's optional `noauto` is not used: Debian's kernel updates expect `/boot` to be mounted.
- **Percentages.** On very large disks, 10 % for `/` is generous: lower the percentages and grow
  volumes later with `sudo lvextend -r -L +10G vg_sys/var`.
