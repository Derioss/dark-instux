"""Small file helpers shared by the builder and the installer."""

from __future__ import annotations

import hashlib
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path

CHUNK = 4 * 1024 * 1024


def sha256_file(path: str | Path) -> str:
    """Compute the SHA-256 digest of a file, reading it in chunks.

    Args:
        path: File to hash.

    Returns:
        The hexadecimal digest.
    """
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def walk_files(root: str | Path) -> Iterator[Path]:
    """Every regular file under root, sorted, symlinks not followed."""
    root = Path(root)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            p = Path(dirpath) / name
            if p.is_file() and not p.is_symlink():
                yield p


def atomic_write(path: str | Path, data: str | bytes, mode: int = 0o644) -> None:
    """Write a file atomically (temp file + rename) with the given mode."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data.encode() if isinstance(data, str) else data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def dir_size(root: str | Path) -> int:
    return sum(p.stat().st_size for p in walk_files(root))


def human(n: float) -> str:
    """Format a byte count with a binary unit, for example ``1.5 GiB``.

    Args:
        n: Number of bytes.

    Returns:
        The formatted size.
    """
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TiB"


class Target:
    """Paths and file writes inside the system being installed (``/target``)."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def path(self, p: str) -> Path:
        return self.root / p.lstrip("/")

    def exists(self, p: str) -> bool:
        return self.path(p).exists() or self.path(p).is_symlink()

    def read(self, p: str) -> str:
        return self.path(p).read_text(encoding="utf-8")

    def write(self, p: str, content: str, mode: int = 0o644) -> None:
        atomic_write(self.path(p), content, mode)

    def mkdir(self, p: str, mode: int = 0o755) -> Path:
        """Create a directory (and its parents) in the target and set its mode.

        Args:
            p: Path inside the target.
            mode: Permissions to apply to the final directory.

        Returns:
            The real path of the directory.
        """
        d = self.path(p)
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, mode)
        return d

    def remove(self, p: str) -> None:
        """Remove a file or symbolic link from the target if it exists; directories are left alone."""
        q = self.path(p)
        if q.is_symlink() or q.is_file():
            q.unlink()

    def symlink(self, p: str, dest: str) -> None:
        """Create a symbolic link in the target, replacing any file or link already there.

        Args:
            p: Path of the link inside the target.
            dest: What the link points to, stored as given.
        """
        self.remove(p)
        self.path(p).parent.mkdir(parents=True, exist_ok=True)
        os.symlink(dest, self.path(p))
