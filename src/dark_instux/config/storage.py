"""storage.yml: a py_part_recipe recipe whose disks are named by aliases.

Each entry of ``partitioning[*].devices`` is either a literal ``/dev/...`` path
or an alias defined under ``storage.disks`` in host.yml. The installer resolves
aliases to real devices, substitutes the paths, and only then hands the recipe
to py_part_recipe, which therefore needs no change.
"""

from __future__ import annotations

import copy
from collections.abc import Iterable, Mapping
from typing import Any

import yaml

from dark_instux.config.host import ALIAS_RE, HostConfig
from dark_instux.errors import ConfigError, Problem

ESP_MOUNT = "/boot/efi"


def loads_storage(text: str) -> dict[str, Any]:
    """Parse storage.yml into a plain dict (no semantic checks yet)."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError([Problem("", f"not valid YAML: {exc}")]) from exc
    if not isinstance(data, dict):
        raise ConfigError([Problem("", "a storage recipe must be a mapping")])
    return data


def _device_lists(recipe: Mapping[str, Any]) -> Iterable[tuple[str, list[Any]]]:
    """Yield the ``devices`` list of each partitioning group of a recipe.

    Args:
        recipe: The parsed ``storage.yml``.

    Yields:
        A ``(path, devices)`` pair per group, the path being for example ``partitioning[0].devices``.
    """
    groups = recipe.get("partitioning")
    if not isinstance(groups, list):
        return
    for i, group in enumerate(groups):
        devices = group.get("devices") if isinstance(group, Mapping) else None
        if isinstance(devices, list):
            yield f"partitioning[{i}].devices", devices


def referenced_aliases(recipe: Mapping[str, Any]) -> set[str]:
    """Aliases used by the recipe (every device that is not a literal /dev path)."""
    return {
        d for _, devices in _device_lists(recipe) for d in devices if isinstance(d, str) and not d.startswith("/dev/")
    }


def check_storage(recipe: Mapping[str, Any], host: HostConfig, mode: str | None = None) -> list[Problem]:
    """Cross-check storage.yml against host.yml; return every problem found.

    ``mode`` is how the target booted the key ("uefi" or "bios"), known only at
    install time. Without it (a workstation) the layout must suit at least one mode.
    """
    problems: list[Problem] = []

    groups = recipe.get("partitioning")
    if not isinstance(groups, list) or not groups:
        problems.append(Problem("partitioning", "must be a non-empty list"))
    else:
        for i, group in enumerate(groups):
            devices = group.get("devices") if isinstance(group, Mapping) else None
            if not isinstance(devices, list) or not devices:
                problems.append(Problem(f"partitioning[{i}].devices", "must be a non-empty list"))

    defined = set(host.storage.disks)
    used: set[str] = set()
    for where, devices in _device_lists(recipe):
        for d in devices:
            if not isinstance(d, str):
                problems.append(Problem(where, f"device must be a string, got {d!r}"))
            elif d.startswith("/dev/"):
                continue
            elif not ALIAS_RE.match(d):
                problems.append(Problem(where, f"{d!r} is neither a /dev path nor a valid alias"))
            elif d not in defined:
                problems.append(Problem(where, f"alias {d!r} is not defined in host.yml storage.disks"))
            else:
                used.add(d)
    for alias in sorted(defined - used):
        problems.append(Problem(f"storage.disks.{alias}", "is defined but not used by storage.yml"))

    file_systems = recipe.get("file_systems")
    fs_list = [f for f in file_systems if isinstance(f, Mapping)] if isinstance(file_systems, list) else []
    if not any(f.get("mount") == "/" for f in fs_list):
        problems.append(Problem("file_systems", "no file system is mounted on /"))

    # UEFI needs a FAT32 ESP on /boot/efi; legacy BIOS needs a bios_grub partition.
    esp = [f for f in fs_list if f.get("mount") == ESP_MOUNT]
    esp_ok = bool(esp) and any(str(f.get("type", "")).lower() in {"fat32", "vfat"} for f in esp)
    if esp and not esp_ok:
        problems.append(Problem("file_systems", f"the file system on {ESP_MOUNT} must be fat32"))
    bios_ok = has_bios_grub(recipe)
    if mode == "uefi" and not esp:
        problems.append(Problem("file_systems", f"this machine boots in UEFI mode: an ESP on {ESP_MOUNT} is needed"))
    elif mode == "bios" and not bios_ok:
        problems.append(
            Problem(
                "partitioning",
                "this machine boots in legacy BIOS mode: a 1 MiB partition with flags [bios_grub] is needed",
            )
        )
    elif mode is None and not esp and not bios_ok:
        problems.append(
            Problem(
                "file_systems",
                f"no boot partition: add an ESP on {ESP_MOUNT} (UEFI) and/or a bios_grub partition (BIOS)",
            )
        )
    return problems


def has_bios_grub(recipe: Mapping[str, Any]) -> bool:
    """Whether the layout has a BIOS boot partition (GPT type bios_grub)."""
    for group in recipe.get("partitioning") or []:
        if not isinstance(group, Mapping):
            continue
        for part in (group.get("recipe") or {}).get("partitions") or []:
            if isinstance(part, Mapping) and "bios_grub" in (part.get("flags") or []):
                return True
    return False


def boot_modes(recipe: Mapping[str, Any]) -> list[str]:
    """The boot modes a layout supports."""
    fs = [f for f in recipe.get("file_systems") or [] if isinstance(f, Mapping)]
    modes = []
    if any(f.get("mount") == ESP_MOUNT for f in fs):
        modes.append("uefi")
    if has_bios_grub(recipe):
        modes.append("bios")
    return modes


def substitute_devices(recipe: Mapping[str, Any], mapping: Mapping[str, str]) -> dict[str, Any]:
    """Return a copy of the recipe with every alias replaced by its device path.

    Literal ``/dev/...`` entries are kept as they are; an alias missing from
    ``mapping`` raises `ConfigError` rather than being passed on to the partitioner.
    """
    result = copy.deepcopy(dict(recipe))
    problems: list[Problem] = []
    for i, group in enumerate(result.get("partitioning") or []):
        devices = group.get("devices") if isinstance(group, dict) else None
        if not isinstance(devices, list):
            continue
        new: list[Any] = []
        for d in devices:
            if isinstance(d, str) and not d.startswith("/dev/"):
                if d in mapping:
                    new.append(mapping[d])
                else:
                    problems.append(Problem(f"partitioning[{i}].devices", f"unresolved alias {d!r}"))
                    new.append(d)
            else:
                new.append(d)
        group["devices"] = new
    if problems:
        raise ConfigError(problems)
    return result


def preview_mapping(aliases: Iterable[str]) -> dict[str, str]:
    """Stand-in device paths so a recipe can be validated without any disks present."""
    return {alias: f"/dev/sd{chr(ord('a') + i)}" for i, alias in enumerate(sorted(aliases))}
