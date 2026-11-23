"""Disk matchers: the right-hand side of a disk alias in host.yml.

    storage:
      disks:
        slot-1-disk-1: {serial: '^S4EVNX0R123456$', transport: nvme}

All fields of one matcher are combined with AND. String fields are regular
expressions applied with ``fullmatch`` to the normalised attribute (whitespace
trimmed and collapsed, case ignored). ``by_id`` is matched against the names
under /dev/disk/by-id, and ``size`` is a capacity range.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from dark_instux.disks.model import Disk
from dark_instux.errors import Problem

STRING_FIELDS = ("serial", "wwn", "model", "vendor", "transport")
ALL_FIELDS = (*STRING_FIELDS, "by_id", "size")

_UNITS = {
    "b": 1,
    "kb": 10**3,
    "mb": 10**6,
    "gb": 10**9,
    "tb": 10**12,
    "kib": 2**10,
    "mib": 2**20,
    "gib": 2**30,
    "tib": 2**40,
}
_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([a-zA-Z]*)\s*$")


def normalize(value: str) -> str:
    """Trim, collapse whitespace and ignore case, so label and udev spellings agree."""
    return " ".join(value.split()).casefold()


def parse_size(value: Any) -> int:
    """Parse ``500GB``, ``1.5 TiB`` or a plain number of bytes."""
    if isinstance(value, bool):
        raise ValueError("size must be a number or a string like '500GB'")
    if isinstance(value, int):
        return value
    if not isinstance(value, str):
        raise ValueError("size must be a number or a string like '500GB'")
    m = _SIZE_RE.match(value)
    if not m:
        raise ValueError(f"cannot parse size {value!r}")
    number, unit = m.group(1), (m.group(2) or "b").lower()
    if unit not in _UNITS:
        raise ValueError(f"unknown size unit {m.group(2)!r}")
    return int(float(number) * _UNITS[unit])


@dataclass(frozen=True, eq=False)
class Matcher:
    """A compiled disk matcher."""

    patterns: dict[str, re.Pattern[str]] = field(default_factory=dict)
    by_id: re.Pattern[str] | None = None
    size_min: int | None = None
    size_max: int | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def matches(self, disk: Disk) -> bool:
        """Tell whether a disk satisfies every criterion of this matcher.

        Args:
            disk: The disk to test.

        Returns:
            True if all patterns match, a ``/dev/disk/by-id`` name matches (when required) and the size
            is within bounds.
        """
        for name, pattern in self.patterns.items():
            value = getattr(disk, name)
            if value is None or not pattern.fullmatch(normalize(value)):
                return False
        if self.by_id is not None and not any(self.by_id.fullmatch(n) for n in disk.by_id):
            return False
        if self.size_min is not None and disk.size_bytes < self.size_min:
            return False
        return not (self.size_max is not None and disk.size_bytes > self.size_max)


def parse_matcher(data: Any, path: str) -> tuple[Matcher | None, list[Problem]]:
    """Build a `Matcher` from its YAML mapping, collecting every problem."""
    problems: list[Problem] = []
    if not isinstance(data, Mapping) or not data:
        return None, [Problem(path, "a disk matcher must be a non-empty mapping")]

    patterns: dict[str, re.Pattern[str]] = {}
    by_id: re.Pattern[str] | None = None
    size_min = size_max = None

    for key, value in data.items():
        where = f"{path}.{key}"
        if key in STRING_FIELDS or key == "by_id":
            if not isinstance(value, str) or not value:
                problems.append(Problem(where, "must be a non-empty regular expression string"))
                continue
            try:
                compiled = re.compile(value, re.IGNORECASE)
            except re.error as exc:
                problems.append(Problem(where, f"invalid regular expression: {exc}"))
                continue
            if key == "by_id":
                by_id = compiled
            else:
                patterns[key] = compiled
        elif key == "size":
            if not isinstance(value, Mapping) or not value or set(value) - {"min", "max"}:
                problems.append(Problem(where, "must be a mapping with 'min' and/or 'max'"))
                continue
            try:
                if "min" in value:
                    size_min = parse_size(value["min"])
                if "max" in value:
                    size_max = parse_size(value["max"])
            except ValueError as exc:
                problems.append(Problem(where, str(exc)))
            if size_min is not None and size_max is not None and size_min > size_max:
                problems.append(Problem(where, "min is larger than max"))
        else:
            problems.append(Problem(where, f"unknown matcher field (allowed: {', '.join(ALL_FIELDS)})"))

    if problems:
        return None, problems
    return (
        Matcher(
            patterns=patterns,
            by_id=by_id,
            size_min=size_min,
            size_max=size_max,
            raw=dict(data),
        ),
        [],
    )


def matcher_from_scan(scanned: str) -> str:
    """Turn a scanned barcode into an anchored, escaped regular expression.

    The scanner types like a keyboard, so the text arrives verbatim; escaping
    guarantees it matches itself only, and the anchors prevent partial matches.
    """
    text = " ".join(scanned.split())
    if not text:
        raise ValueError("empty scan")
    return f"^{re.escape(text)}$"
