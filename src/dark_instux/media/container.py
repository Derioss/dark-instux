"""Thin wrapper over podman (or docker) for the builder.

Every image is pulled for linux/amd64 and then used by digest, so the root
filesystem on the key and the packages resolved for it come from exactly the
same image.
"""

from __future__ import annotations

import shutil
import uuid
from collections.abc import Sequence
from pathlib import Path

from dark_instux.errors import DarkInstuxError
from dark_instux.runner import Runner

PLATFORM = "linux/amd64"


class Engine:
    def __init__(self, runner: Runner, name: str = "podman") -> None:
        """Wrap a container engine.

        Args:
            runner: Command runner.
            name: ``podman`` or ``docker``.

        Raises:
            DarkInstuxError: If the engine is not supported.
        """
        if name not in ("podman", "docker"):
            raise DarkInstuxError(f"unsupported container engine {name!r}")
        self.runner = runner
        self.name = name

    @staticmethod
    def detect(runner: Runner, preferred: str | None = None) -> Engine:
        """Find an installed container engine, podman first.

        Args:
            runner: Command runner.
            preferred: Engine to use instead of searching.

        Returns:
            The engine.

        Raises:
            DarkInstuxError: If no engine is installed.
        """
        for name in [preferred] if preferred else ["podman", "docker"]:
            if name and shutil.which(name):
                return Engine(runner, name)
        raise DarkInstuxError("no container engine found: install podman (or docker)")

    def pull(self, image: str) -> str:
        """Pull an image and return a reference pinned by digest (repo@sha256:...)."""
        self.runner.run([self.name, "pull", "--platform", PLATFORM, image])
        digests = self.runner.output([self.name, "image", "inspect", "--format", "{{json .RepoDigests}}", image])
        repo = image.rsplit(":", 1)[0] if "@" not in image else image.split("@", 1)[0]
        candidates = [d for d in _json_list(digests) if "@sha256:" in d]
        for d in candidates:
            if d.split("@", 1)[0].endswith(repo.split("/")[-1]):
                return d
        if candidates:
            return candidates[0]
        raise DarkInstuxError(f"cannot find the digest of {image}")

    def export(self, ref: str, dest: str | Path) -> None:
        """Write the root filesystem of an image to a tar file, without running it."""
        cid = self.runner.output([self.name, "create", "--platform", PLATFORM, ref, "/bin/true"]).splitlines()[-1]
        try:
            self.runner.run([self.name, "export", "-o", dest, cid])
        finally:
            self.runner.run([self.name, "rm", "-f", cid], check=False)

    def run_script(
        self,
        ref: str,
        script: str,
        args: Sequence[str] = (),
        *,
        volumes: Sequence[tuple[str | Path, str, str]] = (),
        keep_as: str | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        """Run a shell script (from standard input) in a container of the image.

        ``volumes`` are (host path, container path, options). With ``keep_as``
        the container is kept under that name (to export it afterwards).
        """
        cmd = [self.name, "run", "-i", "--platform", PLATFORM, "--network", "host"]
        cmd += ["--name", keep_as] if keep_as else ["--rm"]
        for key, value in (env or {}).items():
            cmd += ["-e", f"{key}={value}"]
        for host, ctr, opts in volumes:
            cmd += ["-v", f"{host}:{ctr}:{opts}" if opts else f"{host}:{ctr}"]
        cmd += [ref, "/bin/sh", "-s", "--", *args]
        self.runner.run(cmd, input=script)

    def export_container(self, name: str, dest: str | Path) -> None:
        """Export the filesystem of a container to a tar file, then remove the container.

        Args:
            name: Container name.
            dest: Tar file to write.
        """
        try:
            self.runner.run([self.name, "export", "-o", dest, name])
        finally:
            self.runner.run([self.name, "rm", "-f", name], check=False)

    @staticmethod
    def temp_name(prefix: str) -> str:
        return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _json_list(text: str) -> list[str]:
    """Parse a JSON list of strings; return an empty list if the text is empty or not valid JSON."""
    import json

    try:
        value = json.loads(text or "[]")
    except ValueError:
        return []
    return [v for v in value or [] if isinstance(v, str)]
