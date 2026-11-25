"""The host.yml template written to the CONFIG partition of every new key."""

from __future__ import annotations

from importlib import resources

HOST_TEMPLATE = """\
# dark-instux host configuration -- one file per machine.
#
# Edit this file, then check it from any Linux machine with:
#     dark-instux validate /path/to/CONFIG/host.yml
#
# SAFETY: install.mode is "check" until you change it. In check mode the key
# boots, resolves the disk aliases below, writes CONFIG/dark-instux/preflight.json
# and powers off WITHOUT writing to any disk. Set it to "install" when the
# preflight shows the right disks.
#
# BOOT MODE: the system is installed the way the machine boots the key, UEFI
# or legacy BIOS; preflight.json shows it as "boot_mode". storage.yml needs an
# ESP for UEFI and a bios_grub partition for BIOS (the stock profiles have both).
schema: 1
install:
  mode: check                 # check | install

identity:
  hostname: CHANGEME
  domain: example.com

locale:
  lang: en_US.UTF-8
  timezone: Etc/UTC
  keyboard: us                # xkb layout, optionally layout:variant (fr:oss)

time:
  ntp: []                     # e.g. [ntp1.example.com, 10.0.0.9]

dns:
  servers: []                 # e.g. [10.0.0.2]
  search: []

pki:
  ca_certs: []                # PEM files in this partition, e.g. [certs/corp-root.pem]

network:
  # No interface listed: every wired interface uses DHCP.
  interfaces: []
  # - match: {mac: "aa:bb:cc:dd:ee:ff"}     # or {name: eno1}
  #   addresses: [10.0.1.5/24]              # omit for DHCP
  #   gateway: 10.0.1.1
  #   vlans: [{id: 20, addresses: [10.0.20.5/24]}]
  bonds: []
  # - name: bond0
  #   members: [{mac: "aa:bb:cc:dd:ee:01"}, {name: eno2}]
  #   mode: 802.3ad                         # default active-backup
  #   lacp_rate: fast                       # 802.3ad only
  #   xmit_hash_policy: layer3+4            # balance-xor, 802.3ad, balance-tlb
  #   vlans:                                # with VLANs and no addresses: no IP on the bond
  #     - id: 100                           # interface bond0.100
  #       addresses: [10.0.100.5/24]        # omit for DHCP
  #       gateway: 10.0.100.1

admin:
  name: admin
  # A crypt hash, never a clear-text password. Generate one with:
  #     openssl passwd -6        or        mkpasswd -m sha-512
  password_hash: "!"          # "!" = password login disabled, SSH key only
  ssh_authorized_keys:
    - ssh-ed25519 AAAA-CHANGEME admin@example.com
  sudo: true
  sudo_nopasswd: true         # required when the password is disabled

packages:
  extra: []                   # must be in the key's repository (see dark-instux/available-packages.txt)

repositories:
  keep_defaults: true         # keep the distribution's own repositories after install
  post_install: []
  # - name: internal
  #   url: https://repo.example.com/debian
  #   suites: [trixie]                      # apt only; default: the release codename
  #   components: [main]                    # apt only
  #   key: keys/internal.asc                # URL or file in this partition

storage:
  recipe: storage.yml
  wipe_non_empty: false       # true: allow overwriting disks that already hold data
  disks:
    # alias: matcher. Aliases are the names used in storage.yml.
    # Use the disk serial or WWN printed on the drive label, NOT a UUID.
    #     dark-instux set-disk --write host.yml os-disk     (then scan the barcode)
    os-disk: {serial: '^CHANGEME$'}
"""


def storage_profile(name: str) -> str:
    """Text of a stock storage profile shipped with dark-instux."""
    return resources.files("dark_instux.profiles").joinpath(f"{name}.yml").read_text()


def storage_profiles() -> list[str]:
    return sorted(p.name[:-4] for p in resources.files("dark_instux.profiles").iterdir() if p.name.endswith(".yml"))
