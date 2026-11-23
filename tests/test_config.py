from __future__ import annotations

import pytest

from dark_instux.config import (
    KeyInfo,
    check_storage,
    loads_host,
    loads_storage,
    preview_mapping,
    referenced_aliases,
    substitute_devices,
    validate_config,
)
from dark_instux.errors import ConfigError

from .conftest import HOST_YML, STORAGE_YML


def messages(exc: ConfigError) -> str:
    return "\n".join(str(p) for p in exc.problems)


def test_valid_host_loads():
    host = loads_host(HOST_YML)
    assert host.identity.hostname == "web01"
    assert host.mode == "install"
    assert host.admin.password_hash.startswith("$6$")
    assert set(host.storage.disks) == {"slot-1-disk-1", "slot-1-disk-2"}
    assert host.interfaces[0].addresses == ("10.0.1.5/24",)


def test_every_problem_is_reported_at_once():
    bad = (
        HOST_YML.replace("hostname: web01", "hostname: -bad-")
        .replace('"$6$salt$hashedvalue"', "hunter2")
        .replace("mode: install", "mode: yolo")
    )
    with pytest.raises(ConfigError) as info:
        loads_host(bad)
    text = messages(info.value)
    assert "identity.hostname" in text
    assert "admin.password_hash" in text and "clear-text" in text
    assert "install.mode" in text


def test_unknown_and_missing_keys():
    with pytest.raises(ConfigError) as info:
        loads_host("schema: 1\nbogus: 1\n")
    text = messages(info.value)
    assert "bogus: unknown key" in text
    for key in ("identity", "locale", "admin", "storage"):
        assert f"{key}: is required" in text


@pytest.mark.parametrize(
    "old, new, fragment",
    [
        ("schema: 1", "schema: 2", "unsupported schema"),
        ("10.0.0.2]", "not-an-ip]", "dns.servers[0]"),
        ("10.0.1.5/24", "10.0.1.5/99", "addresses[0]"),
        ("gateway: 10.0.1.1", "gateway: nope", "gateway"),
        ("aa:bb:cc:dd:ee:ff", "xx", "match.mac"),
        ("ssh-ed25519 AAAAC3Nza ops@corp", "just-text", "admin.ssh_authorized_keys[0]"),
        ("keyboard: fr", "keyboard: 'f r'", "locale.keyboard"),
        ("slot-1-disk-1:", "'bad alias!':", "alias must match"),
        ("'^S4EVNX0R123456$'", "'('", "invalid regular expression"),
        ("wipe_non_empty: false", "wipe_non_empty: maybe", "storage.wipe_non_empty"),
    ],
)
def test_field_validation(old, new, fragment):
    assert old in HOST_YML
    with pytest.raises(ConfigError) as info:
        loads_host(HOST_YML.replace(old, new))
    assert fragment in messages(info.value)


def test_invalid_yaml():
    with pytest.raises(ConfigError, match="not valid YAML"):
        loads_host("a: [unclosed")


def test_storage_aliases_and_literal_paths():
    recipe = loads_storage(STORAGE_YML)
    assert referenced_aliases(recipe) == {"slot-1-disk-1", "slot-1-disk-2"}
    recipe["partitioning"][0]["devices"].append("/dev/loop100")  # literal paths stay allowed
    assert "/dev/loop100" not in referenced_aliases(recipe)


def test_alias_checks_work_both_ways():
    host = loads_host(HOST_YML)
    recipe = loads_storage(STORAGE_YML.replace("slot-1-disk-2", "slot-9-disk-9"))
    text = "\n".join(str(p) for p in check_storage(recipe, host))
    assert "alias 'slot-9-disk-9' is not defined" in text
    assert "slot-1-disk-2: is defined but not used" in text


def test_uefi_sanity_checks():
    host = loads_host(HOST_YML)
    no_esp = loads_storage(STORAGE_YML.replace("/boot/efi", "/boot"))
    assert any("no boot partition" in str(p) for p in check_storage(no_esp, host))
    assert any("UEFI mode: an ESP" in str(p) for p in check_storage(no_esp, host, "uefi"))
    ext4_esp = loads_storage(STORAGE_YML.replace("type: fat32", "type: ext4"))
    assert any("must be fat32" in str(p) for p in check_storage(ext4_esp, host))
    no_root = loads_storage(STORAGE_YML.replace("mount: /}", "mount: /data}"))
    assert any("mounted on /" in str(p) for p in check_storage(no_root, host))


def test_substitution_replaces_only_aliases():
    recipe = loads_storage(STORAGE_YML)
    recipe["partitioning"][0]["devices"].append("/dev/loop100")
    out = substitute_devices(recipe, {"slot-1-disk-1": "/dev/nvme0n1", "slot-1-disk-2": "/dev/nvme1n1"})
    assert out["partitioning"][0]["devices"] == ["/dev/nvme0n1", "/dev/nvme1n1", "/dev/loop100"]
    assert recipe["partitioning"][0]["devices"][0] == "slot-1-disk-1"  # input untouched


def test_substitution_refuses_unresolved_alias():
    with pytest.raises(ConfigError, match="unresolved alias 'slot-1-disk-2'"):
        substitute_devices(loads_storage(STORAGE_YML), {"slot-1-disk-1": "/dev/sda"})


def test_preview_mapping_is_stable():
    assert preview_mapping(["b", "a"]) == {"a": "/dev/sda", "b": "/dev/sdb"}


def test_validate_config_end_to_end(config_dir):
    host, recipe = validate_config(config_dir / "host.yml")
    assert host.identity.hostname == "web01"
    assert recipe["file_systems"][0]["mount"] == "/boot/efi"


def test_validate_config_missing_recipe(config_dir):
    (config_dir / "storage.yml").unlink()
    with pytest.raises(ConfigError, match="cannot read .*storage.yml"):
        validate_config(config_dir / "host.yml")


def test_boot_modes_of_a_layout():
    from dark_instux.config import boot_modes

    host = loads_host(HOST_YML)
    uefi_only = loads_storage(STORAGE_YML)
    assert boot_modes(uefi_only) == ["uefi"]
    assert any("legacy BIOS mode" in str(p) for p in check_storage(uefi_only, host, "bios"))
    bios_line = "        - {min_size: 1 MiB, max_size: 1 MiB, weight: 100, p_type: normal, flags: [bios_grub], handle: p_bios}\n"
    both = loads_storage(STORAGE_YML.replace("      partitions:\n", "      partitions:\n" + bios_line))
    assert boot_modes(both) == ["uefi", "bios"]
    assert check_storage(both, host, "bios") == [] and check_storage(both, host, "uefi") == []
    bios_only = loads_storage(
        STORAGE_YML.replace("      partitions:\n", "      partitions:\n" + bios_line).replace(
            "mount: /boot/efi", "mount: /boot"
        )
    )
    assert check_storage(bios_only, host) == [] and check_storage(bios_only, host, "bios") == []


def test_network_backend_field():
    from dark_instux.config import check_against_key

    host = loads_host(HOST_YML.replace("network:\n", "network:\n  backend: networkmanager\n"))
    assert host.network_backend == "networkmanager"
    assert loads_host(HOST_YML).network_backend == "auto"
    with pytest.raises(ConfigError, match="network.backend"):
        loads_host(HOST_YML.replace("network:\n", "network:\n  backend: wicked\n"))
    nd = loads_host(HOST_YML.replace("network:\n", "network:\n  backend: networkd\n"))
    rh = KeyInfo("b", "fedora", "redhat", "45", packages=frozenset({"x"}))
    assert any("NetworkManager" in str(p) for p in check_against_key(nd, rh))
    deb = KeyInfo("b", "debian", "debian", "trixie", packages=frozenset({"network-manager", "htop"}))
    assert check_against_key(host, deb) == []


@pytest.mark.parametrize("example", ["podman-server", "xfce-laptop"])
def test_tutorial_examples_validate(example):
    from pathlib import Path

    from dark_instux.config import validate_config

    host = Path(__file__).parent.parent / "examples" / "tutorials" / example / "host.yml"
    validate_config(host)  # check mode: the CHANGEME secrets are allowed until install mode
