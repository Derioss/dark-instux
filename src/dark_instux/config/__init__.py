"""Configuration files: host.yml and storage.yml."""

from __future__ import annotations

from pathlib import Path

from dark_instux.config.host import HostConfig, load_host, loads_host
from dark_instux.config.keyinfo import KeyInfo
from dark_instux.config.storage import (
    boot_modes,
    check_storage,
    loads_storage,
    preview_mapping,
    referenced_aliases,
    substitute_devices,
)
from dark_instux.errors import ConfigError, Problem

__all__ = [
    "HostConfig",
    "KeyInfo",
    "boot_modes",
    "check_files",
    "check_storage",
    "load_host",
    "loads_host",
    "loads_storage",
    "preview_mapping",
    "referenced_aliases",
    "substitute_devices",
    "validate_config",
]


def validate_config(
    host_path: str | Path, key: KeyInfo | None = None, mode: str | None = None
) -> tuple[HostConfig, dict]:
    """Validate host.yml and the storage recipe it points to; raise `ConfigError` on any problem.

    Paths in host.yml (recipe, CA certificates, repository keys) are relative to
    the directory of host.yml, which on a key is the CONFIG partition. When that
    directory holds the builder's key.json, packages and repositories are also
    checked against the key; ``key`` overrides what is found there. When
    py_part_recipe is installed, the substituted recipe also goes through its
    own validator, which reads no disks.
    """
    host_path = Path(host_path)
    host = load_host(host_path)
    root = host_path.parent

    recipe_path = root / host.storage.recipe
    try:
        recipe_text = recipe_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError([Problem("storage.recipe", f"cannot read {recipe_path}: {exc.strerror or exc}")]) from exc
    recipe = loads_storage(recipe_text)

    problems = check_storage(recipe, host, mode)
    if not problems:
        problems = _validate_with_py_part_recipe(recipe, host)
    problems += check_files(host, root)
    if key is None:
        key = KeyInfo.read(root)
    if key is not None:
        problems += check_against_key(host, key)
    if problems:
        raise ConfigError(problems)
    return host, recipe


def check_files(host: HostConfig, root: Path) -> list[Problem]:
    """Files that host.yml names must exist in the CONFIG directory."""
    problems = []
    for i, cert in enumerate(host.ca_certs):
        p = root / cert
        if cert.startswith("/") or ".." in Path(cert).parts:
            problems.append(Problem(f"pki.ca_certs[{i}]", "must be a path relative to CONFIG"))
        elif not p.is_file():
            problems.append(Problem(f"pki.ca_certs[{i}]", f"file not found: {p}"))
        elif "-----BEGIN CERTIFICATE-----" not in p.read_text(errors="replace"):
            problems.append(Problem(f"pki.ca_certs[{i}]", "is not a PEM certificate"))
    for i, repo in enumerate(host.post_install_repos):
        if repo.key and "://" not in repo.key and not (root / repo.key).is_file():
            problems.append(Problem(f"repositories.post_install[{i}].key", f"file not found: {root / repo.key}"))
    return problems


def check_against_key(host: HostConfig, key: KeyInfo) -> list[Problem]:
    """Check a validated ``host.yml`` against what the key was built with.

    Looks for settings the key cannot honour: a network backend unsupported by the distribution
    family, a package or a repository key missing from the key's offline repository.

    Args:
        host: The parsed host configuration.
        key: Information about the key (distribution, family, available packages).

    Returns:
        The problems found; empty if the configuration fits the key.
    """
    problems = []
    if key.family == "redhat" and host.network_backend == "networkd":
        problems.append(
            Problem("network.backend", "AlmaLinux and Fedora use NetworkManager; networkd is not supported")
        )
    if (
        key.family == "debian"
        and host.network_backend == "networkmanager"
        and key.packages
        and "network-manager" not in key.packages
    ):
        problems.append(
            Problem(
                "network.backend", "network-manager is not in this key's repository; rebuild with -p network-manager"
            )
        )
    if key.family == "debian":
        for i, repo in enumerate(host.post_install_repos):
            if repo.key and "://" in repo.key:
                problems.append(
                    Problem(
                        f"repositories.post_install[{i}].key",
                        "apt needs the key as a file in the CONFIG partition, not a URL",
                    )
                )
    if key.packages:
        for i, pkg in enumerate(host.extra_packages):
            if pkg not in key.packages:
                problems.append(
                    Problem(
                        f"packages.extra[{i}]",
                        f"{pkg!r} is not in this key's repository; rebuild the key with it",
                    )
                )
    return problems


def _validate_with_py_part_recipe(recipe: dict, host: HostConfig) -> list[Problem]:
    """Validate the storage recipe with py-part-recipe, when it is installed.

    Args:
        recipe: The parsed ``storage.yml``.
        host: The host configuration, whose disk aliases are replaced by sample devices.

    Returns:
        One problem per error reported by py-part-recipe; empty if valid or if the library is missing.
    """
    try:
        import yaml
        from py_part_recipe.recipe_loader import loads_recipe  # type: ignore[import-not-found]
    except ImportError:
        return []  # optional on a workstation; the live environment always has it
    preview = substitute_devices(recipe, preview_mapping(host.storage.disks))
    try:
        loads_recipe(yaml.safe_dump(preview))
    except Exception as exc:  # RecipeError lists every problem
        errors = getattr(exc, "errors", None) or [str(exc)]
        return [Problem("storage.yml", str(e)) for e in errors]
    return []
