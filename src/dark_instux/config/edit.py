"""Edit one disk alias in host.yml in place, keeping comments and layout.

PyYAML cannot write a file back without losing its comments, so this edits
lines: it replaces the alias line under ``storage.disks`` (or appends one) and
checks the result still parses to the expected matcher before saving.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from dark_instux.config.host import ALIAS_RE
from dark_instux.errors import DarkInstuxError
from dark_instux.util import atomic_write


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _significant(line: str) -> bool:
    s = line.strip()
    return bool(s) and not s.startswith("#")


def set_disk_text(text: str, alias: str, field: str, pattern: str) -> str:
    """Set the matcher of one disk alias in the text of a ``host.yml``, keeping comments and layout.

    Only the single ``alias: {field: 'pattern'}`` line is replaced or inserted, in the block-style
    ``storage.disks`` mapping. The result is parsed back to make sure it says what was asked.

    Args:
        text: Current content of ``host.yml``.
        alias: Disk alias, for example ``slot-1-disk-1``.
        field: Matcher field to use (``serial``, ``wwn``...).
        pattern: Regular expression for that field.

    Returns:
        The new content of ``host.yml``.

    Raises:
        DarkInstuxError: If the alias is invalid, the file has no editable ``storage.disks`` mapping,
            or the edit cannot be verified.
    """
    if not ALIAS_RE.match(alias):
        raise DarkInstuxError(f"invalid alias {alias!r}")
    lines = text.splitlines()
    try:
        storage = next(i for i, ln in enumerate(lines) if re.match(r"^storage:\s*(#.*)?$", ln))
    except StopIteration:
        raise DarkInstuxError("host.yml has no top-level 'storage:' section") from None
    disks = None
    for i in range(storage + 1, len(lines)):
        if _significant(lines[i]) and _indent(lines[i]) == 0:
            break
        if re.match(r"^\s+disks:\s*(#.*)?$", lines[i]):
            disks = i
            break
    if disks is None:
        raise DarkInstuxError("host.yml has no block-style 'storage.disks:' mapping to edit")
    base = _indent(lines[disks])
    end = disks + 1
    child = None
    while end < len(lines):
        ln = lines[end]
        if _significant(ln):
            if _indent(ln) <= base:
                break
            child = child or _indent(ln)
        end += 1
    child = child or base + 2
    quoted = pattern.replace("'", "''")
    new_line = f"{' ' * child}{alias}: {{{field}: '{quoted}'}}"
    for i in range(disks + 1, end):
        if _indent(lines[i]) == child and re.match(rf"^\s*{re.escape(alias)}\s*:", lines[i]):
            lines[i] = new_line
            break
    else:
        insert = end
        while insert > disks + 1 and not _significant(lines[insert - 1]):
            insert -= 1
        lines.insert(insert, new_line)
    result = "\n".join(lines) + ("\n" if text.endswith("\n") else "")
    parsed = yaml.safe_load(result)
    got = (((parsed or {}).get("storage") or {}).get("disks") or {}).get(alias)
    if got != {field: pattern}:
        raise DarkInstuxError("could not edit host.yml safely; add the line by hand: " + new_line.strip())
    return result


def set_disk_in_file(path: str | Path, alias: str, field: str, pattern: str) -> None:
    path = Path(path)
    atomic_write(path, set_disk_text(path.read_text(), alias, field, pattern))
