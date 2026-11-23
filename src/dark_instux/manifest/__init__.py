"""The key's manifest: what was built, from what, and the checksum of every payload file.

The manifest is signed with an ed25519 SSH key (``ssh-keygen -Y sign``), so
neither the builder nor the installer needs GnuPG. By default the builder
creates a new signing key per build and prints its fingerprint; pass a
persistent key with ``--signing-key`` to recognise your own keys later.

Because the public key travels on the key itself, the signature proves the
payload was not corrupted or mixed up, not that nobody rebuilt the key; compare
the fingerprint printed by the build with the one the installer logs.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

from dark_instux.errors import Problem, ProblemsError
from dark_instux.runner import Runner
from dark_instux.util import sha256_file, walk_files

SCHEMA = 1
NAMESPACE = "dark-instux"
MANIFEST = "dark-instux/manifest.json"
SIGNATURE = "dark-instux/manifest.json.sig"
ALLOWED_SIGNERS = "dark-instux/allowed_signers"
# Payload paths covered by checksums (relative to the PAYLOAD partition).
COVERED = ("rootfs.tar.gz", "repo", "live")


class ManifestError(ProblemsError):
    """The manifest is missing, unsigned, or does not match the payload."""


@dataclass
class Manifest:
    build_id: str
    created: str
    dark_instux_version: str
    distro: str
    family: str
    release: str
    codename: str
    image: str
    image_ref: str
    packages_baseline: list[str] = field(default_factory=list)
    packages_requested: list[str] = field(default_factory=list)
    packages_uefi: list[str] = field(default_factory=list)  # boot loader, installed when booted in UEFI mode
    packages_bios: list[str] = field(default_factory=list)  # boot loader for legacy BIOS (empty: UEFI-only key)
    install_recommends: bool = False  # Recommends (apt) / weak dependencies (dnf) were resolved and are installed
    apt_components: list[str] = field(default_factory=list)  # archive components, when not the image's default
    pmbr_boot_flag: bool = False  # BIOS installs: mark the target disks' protective MBR active, like the key
    storage_source: str = ""
    storage_sha256: str = ""
    partitions: dict[str, str] = field(default_factory=dict)
    files: dict[str, str] = field(default_factory=dict)
    schema: int = SCHEMA

    @property
    def boot_modes(self) -> list[str]:
        return ["uefi", "bios"] if self.packages_bios else ["uefi"]

    def install_packages(self, mode: str = "uefi") -> list[str]:
        boot = self.packages_bios if mode == "bios" else self.packages_uefi
        return list(dict.fromkeys([*self.packages_baseline, *boot, *self.packages_requested]))

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2, sort_keys=True) + "\n"

    @classmethod
    def from_json(cls, text: str) -> Manifest:
        """Parse a manifest.

        Args:
            text: JSON text of the manifest.

        Returns:
            The manifest; unknown fields are ignored.

        Raises:
            ManifestError: If the schema version is not supported.
        """
        data = json.loads(text)
        if data.get("schema") != SCHEMA:
            raise ManifestError([Problem("manifest", f"unsupported schema {data.get('schema')!r}")])
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})

    @classmethod
    def load(cls, payload_root: str | Path) -> Manifest:
        """Read the manifest of a PAYLOAD partition.

        Args:
            payload_root: Root of the PAYLOAD partition.

        Returns:
            The manifest.

        Raises:
            ManifestError: If the file cannot be read or parsed.
        """
        path = Path(payload_root) / MANIFEST
        try:
            return cls.from_json(path.read_text())
        except OSError as exc:
            raise ManifestError([Problem("manifest", f"cannot read {path}: {exc}")]) from exc
        except (ValueError, TypeError) as exc:
            raise ManifestError([Problem("manifest", f"invalid manifest: {exc}")]) from exc


def checksum_payload(payload_root: str | Path) -> dict[str, str]:
    """sha256 of every covered file, keyed by its path relative to the payload root."""
    root = Path(payload_root)
    out: dict[str, str] = {}
    for entry in COVERED:
        p = root / entry
        files = [p] if p.is_file() else list(walk_files(p)) if p.is_dir() else []
        for f in files:
            out[f.relative_to(root).as_posix()] = sha256_file(f)
    return out


def verify_payload(manifest: Manifest, payload_root: str | Path) -> list[Problem]:
    """Every file listed must exist with the same checksum; nothing may be missing."""
    root = Path(payload_root)
    problems = []
    if not manifest.files:
        problems.append(Problem("manifest", "lists no files"))
    for rel, digest in sorted(manifest.files.items()):
        p = root / rel
        if not p.is_file():
            problems.append(Problem(rel, "missing"))
        elif sha256_file(p) != digest:
            problems.append(Problem(rel, "checksum mismatch (corrupted or modified)"))
    return problems


# ----- signing


def generate_signing_key(directory: str | Path, runner: Runner) -> Path:
    """Return the manifest signing key of a directory, creating an ed25519 key pair if there is none.

    Args:
        directory: Directory holding the key.
        runner: Command runner, used for ``ssh-keygen``.

    Returns:
        The path of the private key.
    """
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    key = directory / "dark-instux-signing-key"
    if not key.exists():
        runner.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "dark-instux", "-f", key])
    return key


def fingerprint(public_key: str | Path, runner: Runner) -> str:
    out = runner.output(["ssh-keygen", "-l", "-f", public_key])
    return out.split()[1] if len(out.split()) > 1 else out


def sign(payload_root: str | Path, key: str | Path, runner: Runner) -> str:
    """Sign the manifest; write the signature and allowed_signers; return the fingerprint."""
    root = Path(payload_root)
    key = Path(key)
    pub = key.with_name(key.name + ".pub")
    sig = root / SIGNATURE
    sig.unlink(missing_ok=True)
    runner.run(["ssh-keygen", "-Y", "sign", "-q", "-f", key, "-n", NAMESPACE, root / MANIFEST])
    (root / ALLOWED_SIGNERS).write_text(f'{NAMESPACE} namespaces="{NAMESPACE}" {pub.read_text().strip()}\n')
    return fingerprint(pub, runner)


def verify_signature(payload_root: str | Path, runner: Runner) -> list[Problem]:
    """Verify the SSH signature of the manifest with the signer file of the payload.

    Args:
        payload_root: Root of the PAYLOAD partition.
        runner: Command runner, used for ``ssh-keygen``.

    Returns:
        A list of problems: a missing file, or a signature that does not verify. Empty if valid.
    """
    root = Path(payload_root)
    for rel in (MANIFEST, SIGNATURE, ALLOWED_SIGNERS):
        if not (root / rel).is_file():
            return [Problem(rel, "missing")]
    result = runner.run(
        [
            "ssh-keygen",
            "-Y",
            "verify",
            "-f",
            root / ALLOWED_SIGNERS,
            "-I",
            NAMESPACE,
            "-n",
            NAMESPACE,
            "-s",
            root / SIGNATURE,
        ],
        input=(root / MANIFEST).read_text(),
        check=False,
        capture=True,
    )
    if result.returncode != 0:
        return [Problem(SIGNATURE, "the manifest signature does not verify")]
    return []


def verify(payload_root: str | Path, runner: Runner) -> Manifest:
    """Check signature and checksums; raise `ManifestError` with every problem."""
    problems = verify_signature(payload_root, runner)
    if problems:
        raise ManifestError(problems)
    manifest = Manifest.load(payload_root)
    problems = verify_payload(manifest, payload_root)
    if problems:
        raise ManifestError(problems)
    return manifest
