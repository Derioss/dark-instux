from __future__ import annotations

from pathlib import Path

import pytest

from dark_instux.disks.model import Disk

CA_PEM = (Path(__file__).parent / "corp-root.pem").read_text()

HOST_YML = """\
schema: 1
install:
  mode: install
identity:
  hostname: web01
  domain: corp.example
locale:
  lang: en_US.UTF-8
  timezone: Europe/Paris
  keyboard: fr
time:
  ntp: [ntp1.corp.example, 10.0.0.9]
dns:
  servers: [10.0.0.2]
  search: [corp.example]
pki:
  ca_certs: [certs/corp-root.pem]
network:
  interfaces:
    - match: {mac: "aa:bb:cc:dd:ee:ff"}
      addresses: [10.0.1.5/24]
      gateway: 10.0.1.1
admin:
  name: ops
  password_hash: "$6$salt$hashedvalue"
  ssh_authorized_keys: ["ssh-ed25519 AAAAC3Nza ops@corp"]
  sudo: true
packages:
  extra: [htop]
repositories:
  post_install:
    - {name: internal, url: "https://repo.corp.example/el9"}
storage:
  recipe: storage.yml
  wipe_non_empty: false
  disks:
    slot-1-disk-1: {serial: '^S4EVNX0R123456$'}
    slot-1-disk-2: {serial: '^S4EVNX0R654321$'}
"""

STORAGE_YML = """\
partitioning:
  - devices: [slot-1-disk-1, slot-1-disk-2]
    recipe:
      partitions:
        - {min_size: 512 MiB, max_size: 512 MiB, weight: 100, p_type: normal, flags: [raid, esp], handle: p_esp}
        - {min_size: 10 GiB, max_size: 64 TiB, weight: 1000, p_type: normal, flags: [raid], handle: p_root}
volumes:
  - {handle: v_esp, type: raid, params: {partitions_handle: p_esp, level: 1, dev_indices: [0, 1], meta_data: "1.0", raid_dev_name: /dev/md10}}
  - {handle: v_root, type: raid, params: {partitions_handle: p_root, level: 1, dev_indices: [0, 1], raid_dev_name: /dev/md11}}
file_systems:
  - {type: fat32, volume_handle: v_esp, mount: /boot/efi}
  - {type: ext4, volume_handle: v_root, mount: /}
"""


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    (tmp_path / "host.yml").write_text(HOST_YML)
    (tmp_path / "storage.yml").write_text(STORAGE_YML)
    (tmp_path / "certs").mkdir()
    (tmp_path / "certs/corp-root.pem").write_text(CA_PEM)
    return tmp_path


@pytest.fixture
def disks() -> list[Disk]:
    return [
        Disk(
            path="/dev/nvme0n1",
            size_bytes=480_103_981_056,
            serial="S4EVNX0R123456",
            wwn="eui.0025385b71b0c0a1",
            model="Samsung SSD 970 EVO Plus 500GB",
            transport="nvme",
            by_id=("nvme-Samsung_SSD_970_EVO_Plus_500GB_S4EVNX0R123456",),
        ),
        Disk(
            path="/dev/nvme1n1",
            size_bytes=480_103_981_056,
            serial="S4EVNX0R654321",
            model="Samsung SSD 970 EVO Plus 500GB",
            transport="nvme",
        ),
        Disk(
            path="/dev/sda",
            size_bytes=32_000_000_000,
            serial="USBKEY0001",
            transport="usb",
            removable=True,
        ),
        Disk(path="/dev/loop0", kind="loop", size_bytes=100_000_000),
        Disk(path="/dev/sr0", kind="rom", size_bytes=1_000_000_000),
    ]
