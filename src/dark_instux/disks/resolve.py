"""Resolve disk aliases to physical disks, strictly and before anything is written."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence

from dark_instux.disks.matchers import Matcher
from dark_instux.disks.model import Disk
from dark_instux.errors import DiskResolutionError, Problem


def resolve_aliases(
    aliases: Mapping[str, Matcher],
    disks: Sequence[Disk],
    *,
    exclude: Collection[str] = (),
) -> dict[str, Disk]:
    """Map every alias to exactly one disk.

    ``exclude`` holds device paths that are never candidates, in particular the
    boot key itself. Loop, md, dm, optical and RAM devices are always skipped.
    Aliases that match nothing, several disks, or the same disk as another alias
    are all reported together in one `DiskResolutionError`.
    """
    candidates = [d for d in disks if d.is_candidate_kind and d.path not in set(exclude)]
    problems: list[Problem] = []
    resolved: dict[str, Disk] = {}

    for alias, matcher in aliases.items():
        found = [d for d in candidates if matcher.matches(d)]
        where = f"storage.disks.{alias}"
        if not found:
            problems.append(Problem(where, "matches no disk"))
        elif len(found) > 1:
            names = "; ".join(d.describe() for d in found)
            problems.append(Problem(where, f"matches {len(found)} disks ({names})"))
        else:
            resolved[alias] = found[0]

    by_path: dict[str, list[str]] = {}
    for alias, disk in resolved.items():
        by_path.setdefault(disk.path, []).append(alias)
    for path, names in by_path.items():
        if len(names) > 1:
            problems.append(Problem("storage.disks", f"aliases {', '.join(sorted(names))} all match {path}"))

    if problems:
        raise DiskResolutionError(problems)
    return resolved


def ensure_wipe_allowed(resolved: Mapping[str, Disk], wipe_non_empty: bool) -> None:
    """Refuse disks that already hold partitions or file systems, unless allowed."""
    if wipe_non_empty:
        return
    problems = [
        Problem(
            f"storage.disks.{alias}",
            f"{disk.path} already holds data; set storage.wipe_non_empty: true to overwrite it",
        )
        for alias, disk in resolved.items()
        if disk.has_data
    ]
    if problems:
        raise DiskResolutionError(problems)
