"""Running external commands, logged, and replaceable in tests.

Everything dark-instux does to disks, containers and chroots goes through a
`Runner`, so the unit tests can record the commands instead of running them.
"""

from __future__ import annotations

import logging
import os
import shlex
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from dark_instux.errors import DarkInstuxError

LOG = logging.getLogger("dark_instux.run")

# Environment used inside a chroot: no prompts, no service starts, C locale.
CHROOT_ENV = {
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "DEBIAN_FRONTEND": "noninteractive",
    "DEBCONF_NONINTERACTIVE_SEEN": "true",
    "HOME": "/root",
    "TERM": "dumb",
}


class CommandError(DarkInstuxError):
    """A command exited with a non-zero status."""

    def __init__(self, argv: Sequence[str], returncode: int, output: str = "") -> None:
        """Build the error message from the command and the tail of its output.

        Args:
            argv: The command that failed.
            returncode: Its exit status.
            output: Its captured output; the last 15 lines go into the message.
        """
        self.argv = list(argv)
        self.returncode = returncode
        self.output = output
        tail = "\n".join(output.strip().splitlines()[-15:])
        msg = f"command failed ({returncode}): {shlex.join(self.argv)}"
        super().__init__(f"{msg}\n{tail}" if tail else msg)


@dataclass
class Result:
    returncode: int
    stdout: str = ""


class Runner:
    """Run commands on this machine, logging the command line and its output."""

    def run(
        self,
        argv: Sequence[str],
        *,
        check: bool = True,
        capture: bool = False,
        input: str | None = None,
        env: Mapping[str, str] | None = None,
        cwd: str | Path | None = None,
    ) -> Result:
        """Run a command and log its output.

        Args:
            argv: Command and arguments; every item is converted to ``str``.
            check: Raise ``CommandError`` on a non-zero exit status.
            capture: Capture standard output separately from standard error. Otherwise both are merged
                and streamed line by line into the log.
            input: Text sent to the standard input of the command.
            env: Variables added to the current environment.
            cwd: Working directory.

        Returns:
            The exit status and the captured output. A program that cannot be started gives status 127.

        Raises:
            CommandError: If ``check`` is true and the command fails or cannot be started.
        """
        argv = [str(a) for a in argv]
        LOG.info("$ %s", shlex.join(argv))
        full_env = None
        if env is not None:
            full_env = dict(os.environ)
            full_env.update(env)
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE if capture else subprocess.STDOUT,
                text=True,
                env=full_env,
                cwd=cwd,
            )
        except OSError as exc:
            # A missing program is a failure like any other: optional helpers
            # (fuser, udevadm in a container) run with check=False must not abort.
            if check:
                raise CommandError(argv, 127, str(exc)) from exc
            LOG.info("  %s: %s", argv[0], exc.strerror or exc)
            return Result(127, "")
        if capture:
            out, err = proc.communicate(input)
            if err.strip():
                LOG.debug("%s", err.rstrip())
        else:
            # Stream output line by line into the log so a long install is visible.
            if input is not None:
                assert proc.stdin is not None
                proc.stdin.write(input)
                proc.stdin.close()
            lines: list[str] = []
            assert proc.stdout is not None
            for line in proc.stdout:
                lines.append(line)
                LOG.info("  %s", line.rstrip())
            proc.wait()
            out = "".join(lines)
        if check and proc.returncode != 0:
            raise CommandError(argv, proc.returncode, out)
        return Result(proc.returncode, out)

    def output(self, argv: Sequence[str], **kw) -> str:
        """Run and return standard output (stripped)."""
        return self.run(argv, capture=True, **kw).stdout.strip()


class ChrootRunner:
    """Run commands inside a chroot through another runner."""

    def __init__(self, base: Runner, root: str | Path) -> None:
        self.base = base
        self.root = str(root)

    def run(self, argv: Sequence[str], *, env: Mapping[str, str] | None = None, **kw) -> Result:
        """Run a command inside the chroot with a clean, minimal environment.

        Args:
            argv: Command and arguments.
            env: Variables added to ``CHROOT_ENV``.
            **kw: Passed to the underlying runner (``check``, ``capture``, ``input``...).

        Returns:
            The result of the command.
        """
        merged = dict(CHROOT_ENV)
        if env:
            merged.update(env)
        prefix = ["chroot", self.root, "/usr/bin/env", "-i"]
        prefix += [f"{k}={v}" for k, v in sorted(merged.items())]
        return self.base.run([*prefix, *argv], **kw)

    def output(self, argv: Sequence[str], **kw) -> str:
        return self.run(argv, capture=True, **kw).stdout.strip()

    def sh(self, script: str, **kw) -> Result:
        return self.run(["/bin/sh", "-ec", script], **kw)


Handler = Callable[[list[str]], "Result | str | int | None"]  # or a fixed str/int/Result


@dataclass
class FakeRunner(Runner):
    """Records commands instead of running them (for tests and dry runs).

    ``handlers`` maps a command prefix (tuple of leading words) to a callable or
    a fixed stdout; the longest matching prefix wins.
    """

    calls: list[list[str]] = field(default_factory=list)
    handlers: dict[tuple[str, ...], Handler | str | int | Result] = field(default_factory=dict)

    def run(self, argv, *, check=True, capture=False, input=None, env=None, cwd=None) -> Result:
        """Record the command and answer from the registered handlers, for tests.

        The handler with the longest argument prefix matching ``argv`` is used. It is a string (the
        output), an integer (the exit status), a ``Result`` or a callable returning one of these. An
        unmatched command succeeds with no output.

        Raises:
            CommandError: If ``check`` is true and the answer has a non-zero status.
        """
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        handler = None
        for prefix in sorted(self.handlers, key=len, reverse=True):
            if tuple(argv[: len(prefix)]) == prefix:
                handler = self.handlers[prefix]
                break
        if handler is None:
            return Result(0, "")
        value = handler(argv) if callable(handler) else handler
        if isinstance(value, Result):
            result = value
        elif isinstance(value, int):
            result = Result(value, "")
        else:
            result = Result(0, value or "")
        if check and result.returncode != 0:
            raise CommandError(argv, result.returncode, result.stdout)
        return result

    def commands(self) -> list[str]:
        """Command lines as strings, handy for assertions."""
        return [shlex.join(c) for c in self.calls]

    def chroot_commands(self) -> list[str]:
        """The commands run inside a chroot, without the chroot/env prefix."""
        out = []
        for c in self.calls:
            if c[:1] == ["chroot"]:
                i = 4
                while i < len(c) and "=" in c[i] and not c[i].startswith("/"):
                    i += 1
                out.append(shlex.join(c[i:]))
        return out
