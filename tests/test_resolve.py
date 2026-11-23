from __future__ import annotations

import pytest

from dark_instux.disks.matchers import parse_matcher
from dark_instux.disks.model import Disk
from dark_instux.disks.resolve import ensure_wipe_allowed, resolve_aliases
from dark_instux.errors import DiskResolutionError


def matchers(**specs):
    out = {}
    for alias, spec in specs.items():
        m, problems = parse_matcher(spec, alias)
        assert not problems
        out[alias.replace("_", "-")] = m
    return out


def test_resolves_each_alias_to_one_disk(disks):
    m = matchers(slot_1_disk_1={"serial": "S4EVNX0R123456"}, slot_1_disk_2={"serial": "S4EVNX0R654321"})
    resolved = resolve_aliases(m, disks)
    assert resolved["slot-1-disk-1"].path == "/dev/nvme0n1"
    assert resolved["slot-1-disk-2"].path == "/dev/nvme1n1"


def test_reports_all_problems_at_once(disks):
    m = matchers(missing={"serial": "NOPE"}, ambiguous={"model": "Samsung.*"})
    with pytest.raises(DiskResolutionError) as info:
        resolve_aliases(m, disks)
    messages = [str(p) for p in info.value.problems]
    assert any("missing" in s and "matches no disk" in s for s in messages)
    assert any("ambiguous" in s and "matches 2 disks" in s for s in messages)


def test_two_aliases_cannot_share_a_disk(disks):
    m = matchers(first={"serial": "S4EVNX0R123456"}, second={"wwn": "eui.*"})
    with pytest.raises(DiskResolutionError) as info:
        resolve_aliases(m, disks)
    assert "all match /dev/nvme0n1" in str(info.value)


def test_boot_key_is_never_a_candidate(disks):
    m = matchers(key={"serial": "USBKEY0001"})
    assert resolve_aliases(m, disks)["key"].path == "/dev/sda"  # candidate by itself...
    with pytest.raises(DiskResolutionError):
        resolve_aliases(m, disks, exclude=["/dev/sda"])  # ...unless excluded as the boot key


def test_loop_optical_and_ram_devices_are_skipped():
    weird = [
        Disk(path="/dev/loop0", kind="loop", model="X"),
        Disk(path="/dev/sr0", kind="rom", model="X"),
        Disk(path="/dev/ram0", kind="disk", model="X"),
        Disk(path="/dev/zram0", kind="disk", model="X"),
    ]
    with pytest.raises(DiskResolutionError):
        resolve_aliases(matchers(any={"model": "X"}), weird)


def test_wipe_policy():
    used = {"slot-1-disk-1": Disk(path="/dev/sdb", has_data=True)}
    with pytest.raises(DiskResolutionError, match="already holds data"):
        ensure_wipe_allowed(used, wipe_non_empty=False)
    ensure_wipe_allowed(used, wipe_non_empty=True)
    ensure_wipe_allowed({"x": Disk(path="/dev/sdc")}, wipe_non_empty=False)
