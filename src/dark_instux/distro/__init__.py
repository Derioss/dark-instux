"""Distribution backends."""

from __future__ import annotations

from dark_instux.distro.base import Backend, BiosDisk, BootInfo, DistroSpec, EspPartition
from dark_instux.distro.debian import Debian, Ubuntu
from dark_instux.distro.redhat import AlmaLinux, Fedora
from dark_instux.errors import DarkInstuxError

BACKENDS: dict[str, type[Backend]] = {
    "debian": Debian,
    "ubuntu": Ubuntu,
    "almalinux": AlmaLinux,
    "fedora": Fedora,
}
ALIASES = {"alma": "almalinux"}

__all__ = ["BACKENDS", "Backend", "BiosDisk", "BootInfo", "DistroSpec", "EspPartition", "get_backend"]


def get_backend(name: str) -> Backend:
    """Return the backend for a distribution name or alias.

    Args:
        name: Distribution name, case insensitive.

    Returns:
        A new backend instance.

    Raises:
        DarkInstuxError: If the distribution is unknown.
    """
    key = ALIASES.get(name.lower(), name.lower())
    if key not in BACKENDS:
        raise DarkInstuxError(f"unknown distribution {name!r} (known: {', '.join(BACKENDS)})")
    return BACKENDS[key]()
