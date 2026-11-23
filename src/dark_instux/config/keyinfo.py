"""What the CONFIG partition says about the key it is on (written by the builder).

CONFIG/dark-instux/key.json and CONFIG/dark-instux/available-packages.txt let
``dark-instux validate`` check host.yml against the key's distribution and
repository on any workstation, without mounting the ext4 PAYLOAD partition.
"""

from __future__ import annotations

import contextlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

KEY_DIR = "dark-instux"
KEY_JSON = f"{KEY_DIR}/key.json"
PACKAGES_TXT = f"{KEY_DIR}/available-packages.txt"


@dataclass(frozen=True)
class KeyInfo:
    build_id: str
    distro: str
    family: str
    release: str
    codename: str = ""
    created: str = ""
    dark_instux_version: str = ""
    signing_fingerprint: str = ""
    packages: frozenset[str] = field(default_factory=frozenset, compare=False)

    def to_json(self) -> str:
        """Serialize the key information, without the package list which has its own file."""
        data = asdict(self)
        data.pop("packages")
        return json.dumps(data, indent=2, sort_keys=True) + "\n"

    def write(self, config_root: str | Path) -> None:
        """Write the key information and its package list into the CONFIG partition.

        Args:
            config_root: Root of the CONFIG partition.
        """
        root = Path(config_root)
        (root / KEY_DIR).mkdir(parents=True, exist_ok=True)
        (root / KEY_JSON).write_text(self.to_json())
        (root / PACKAGES_TXT).write_text("".join(f"{p}\n" for p in sorted(self.packages)))

    @classmethod
    def read(cls, config_root: str | Path) -> KeyInfo | None:
        """Read the key information from the CONFIG partition.

        Args:
            config_root: Root of the CONFIG partition.

        Returns:
            The key information, or ``None`` if it is missing or unreadable. Unknown fields are ignored.
        """
        root = Path(config_root)
        try:
            data = json.loads((root / KEY_JSON).read_text())
        except (OSError, ValueError):
            return None
        packages: frozenset[str] = frozenset()
        with contextlib.suppress(OSError):
            packages = frozenset((root / PACKAGES_TXT).read_text().split())
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__ and k != "packages"}
        return cls(packages=packages, **known)
