"""Error types shared by every dark-instux module.

Validation reports every problem at once (like py_part_recipe does), so errors
carry a list of problems instead of a single message.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True)
class Problem:
    """One validation finding: where it is and what is wrong."""

    path: str
    message: str

    def __str__(self) -> str:
        return f"{self.path}: {self.message}" if self.path else self.message


class DarkInstuxError(Exception):
    """Base class for all expected dark-instux failures."""


class ProblemsError(DarkInstuxError):
    """An error that carries one or more `Problem` entries."""

    def __init__(self, problems: Iterable[Problem]) -> None:
        self.problems: list[Problem] = list(problems)
        super().__init__("\n".join(str(p) for p in self.problems))


class ConfigError(ProblemsError):
    """host.yml or storage.yml is invalid."""


class DiskResolutionError(ProblemsError):
    """Disk aliases could not be resolved to exactly one disk each."""
