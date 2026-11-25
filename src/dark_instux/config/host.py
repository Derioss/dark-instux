"""host.yml: models and a loader that reports every problem at once."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from dark_instux.disks.matchers import Matcher, parse_matcher
from dark_instux.errors import ConfigError, Problem

SCHEMA_VERSION = 1
ALIAS_RE = re.compile(r"^[a-zA-Z0-9_-]+$")  # same rule as py_part_recipe handles

_LABEL = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
_HOSTNAME_RE = re.compile(rf"^{_LABEL}$", re.IGNORECASE)
_DOMAIN_RE = re.compile(rf"^{_LABEL}(\.{_LABEL})*$", re.IGNORECASE)
_LANG_RE = re.compile(r"^[a-z]{2,3}(_[A-Z]{2})?(\.[A-Za-z0-9-]+)?(@[a-z]+)?$")
_TZ_RE = re.compile(r"^[A-Za-z0-9_+\-/]+$")
_KEYBOARD_RE = re.compile(r"^[A-Za-z0-9_,:+()-]+$")
_MAC_RE = re.compile(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$", re.IGNORECASE)
_HASH_RE = re.compile(r"^(\$(1|2[abxy]|5|6|y|gy)\$\S+|!|\*)$")
_SSH_KEY_RE = re.compile(
    r"^(ssh-(ed25519|rsa|dss)|ecdsa-sha2-nistp(256|384|521)"
    r"|sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com)\s+\S+(\s.*)?$"
)
_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
_REPO_NAME_RE = re.compile(r"^[a-zA-Z0-9_.-]+$")
NETWORK_BACKENDS = ("auto", "networkd", "networkmanager")
BOND_MODES = ("balance-rr", "active-backup", "balance-xor", "broadcast", "802.3ad", "balance-tlb", "balance-alb")
LACP_RATES = ("slow", "fast")
XMIT_HASH_POLICIES = ("layer2", "layer2+3", "layer3+4", "encap2+3", "encap3+4")
_HASH_MODES = ("balance-xor", "802.3ad", "balance-tlb")
_IFNAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,15}$")
_VLAN_NAME_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,15}$")
_URL_RE = re.compile(r"^(https?|file)://\S+$")
_WORD_RE = re.compile(r"^[a-zA-Z0-9_./+-]+$")


@dataclass(frozen=True)
class Identity:
    hostname: str
    domain: str | None = None


@dataclass(frozen=True)
class Locale:
    lang: str
    timezone: str
    keyboard: str


@dataclass(frozen=True)
class Vlan:
    """An 802.1Q VLAN on top of an interface or a bond. No address means DHCP."""

    id: int
    name: str
    addresses: tuple[str, ...] = ()
    gateway: str | None = None


@dataclass(frozen=True)
class NetworkInterface:
    """A physical interface. No address means DHCP, or no IP at all if it carries VLANs."""

    match: dict[str, str]
    addresses: tuple[str, ...] = ()
    gateway: str | None = None
    vlans: tuple[Vlan, ...] = ()

    @property
    def link_only(self) -> bool:
        return bool(self.vlans) and not self.addresses


@dataclass(frozen=True)
class Bond:
    """A bonding interface over ``members`` (each a ``{mac}``/``{name}`` match).

    No address means DHCP, or no IP at all if it carries VLANs.
    """

    name: str
    members: tuple[dict[str, str], ...]
    mode: str = "active-backup"
    miimon: int = 100
    lacp_rate: str | None = None
    xmit_hash_policy: str | None = None
    addresses: tuple[str, ...] = ()
    gateway: str | None = None
    vlans: tuple[Vlan, ...] = ()

    @property
    def link_only(self) -> bool:
        return bool(self.vlans) and not self.addresses


@dataclass(frozen=True)
class Admin:
    name: str
    password_hash: str
    ssh_authorized_keys: tuple[str, ...] = ()
    sudo: bool = True
    sudo_nopasswd: bool = False

    @property
    def password_locked(self) -> bool:
        return self.password_hash in ("!", "*")


@dataclass(frozen=True)
class Repository:
    """A package repository written on the installed system.

    apt uses ``suites``, ``components`` and ``key`` (signed-by); dnf uses
    ``url`` as baseurl and ``key`` as gpgkey. ``key`` is either an http(s)/file
    URL or a file name relative to the CONFIG partition (for example
    ``keys/internal.asc``).
    """

    name: str
    url: str
    suites: tuple[str, ...] = ()
    components: tuple[str, ...] = ("main",)
    key: str | None = None


@dataclass(frozen=True)
class Storage:
    recipe: str
    disks: dict[str, Matcher]
    wipe_non_empty: bool = False


@dataclass(frozen=True)
class HostConfig:
    identity: Identity
    locale: Locale
    admin: Admin
    storage: Storage
    mode: str = "install"
    ntp: tuple[str, ...] = ()
    dns_servers: tuple[str, ...] = ()
    dns_search: tuple[str, ...] = ()
    ca_certs: tuple[str, ...] = ()
    interfaces: tuple[NetworkInterface, ...] = ()
    bonds: tuple[Bond, ...] = ()
    network_backend: str = "auto"  # auto | networkd | networkmanager
    extra_packages: tuple[str, ...] = ()
    post_install_repos: tuple[Repository, ...] = ()
    keep_default_repos: bool = True
    raw: dict[str, Any] = field(default_factory=dict, compare=False)

    @property
    def fqdn(self) -> str:
        d = self.identity.domain
        return f"{self.identity.hostname}.{d}" if d else self.identity.hostname


class _Reader:
    """Small helpers that record problems instead of raising on the first one."""

    def __init__(self) -> None:
        self.problems: list[Problem] = []

    def add(self, path: str, message: str) -> None:
        self.problems.append(Problem(path, message))

    def mapping(
        self,
        data: Any,
        path: str,
        *,
        required: tuple[str, ...] = (),
        optional: tuple[str, ...] = (),
    ) -> dict[str, Any] | None:
        """Check that ``data`` is a mapping with only known keys and all required ones.

        Args:
            data: Value read from the YAML file.
            path: Dotted path of ``data`` in the file, used in problem messages.
            required: Keys that must be present.
            optional: Keys that may be present.

        Returns:
            A copy of the mapping, or ``None`` if ``data`` is not a mapping. Problems are recorded
            with ``add``, not raised.
        """
        if not isinstance(data, Mapping):
            self.add(path, "must be a mapping")
            return None
        for key in data:
            if key not in required and key not in optional:
                self.add(f"{path}.{key}" if path else str(key), "unknown key")
        for key in required:
            if key not in data:
                self.add(f"{path}.{key}" if path else key, "is required")
        return dict(data)

    def string(
        self,
        data: Mapping[str, Any],
        key: str,
        path: str,
        pattern: re.Pattern[str] | None = None,
        what: str = "",
    ) -> str | None:
        """Read an optional non-empty string, optionally checked against a pattern.

        Args:
            data: Mapping holding the key.
            key: Key to read.
            path: Dotted path of ``data``, used in problem messages.
            pattern: If given, the string must match it.
            what: Name of the expected value, used in the problem message.

        Returns:
            The string, or ``None`` if the key is absent or invalid (a problem is recorded).
        """
        if key not in data:
            return None
        value = data[key]
        where = f"{path}.{key}"
        if not isinstance(value, str) or not value.strip():
            self.add(where, "must be a non-empty string")
            return None
        if pattern is not None and not pattern.match(value):
            self.add(where, f"is not a valid {what or 'value'}: {value!r}")
            return None
        return value

    def string_list(
        self,
        data: Mapping[str, Any],
        key: str,
        path: str,
        check: Any = None,
        what: str = "",
    ) -> tuple[str, ...]:
        """Read an optional list of non-empty strings, optionally checking each item.

        Args:
            data: Mapping holding the key.
            key: Key to read.
            path: Dotted path of ``data``, used in problem messages.
            check: Optional predicate each item must satisfy.
            what: Name of the expected value, used in the problem message.

        Returns:
            The valid items; invalid ones are skipped and a problem is recorded for each.
        """
        if key not in data or data[key] is None:
            return ()
        value = data[key]
        where = f"{path}.{key}"
        if not isinstance(value, list):
            self.add(where, "must be a list")
            return ()
        out: list[str] = []
        for i, item in enumerate(value):
            if not isinstance(item, str) or not item.strip():
                self.add(f"{where}[{i}]", "must be a non-empty string")
            elif check is not None and not check(item):
                self.add(f"{where}[{i}]", f"is not a valid {what or 'value'}: {item!r}")
            else:
                out.append(item)
        return tuple(out)

    def boolean(self, data: Mapping[str, Any], key: str, path: str, default: bool) -> bool:
        """Read an optional boolean.

        Args:
            data: Mapping holding the key.
            key: Key to read.
            path: Dotted path of ``data``, used in problem messages.
            default: Value used if the key is absent or not a boolean (a problem is recorded in the latter case).

        Returns:
            The value read, or ``default``.
        """
        if key not in data:
            return default
        if not isinstance(data[key], bool):
            self.add(f"{path}.{key}", "must be true or false")
            return default
        return data[key]


def _is_ip(text: str) -> bool:
    """Tell whether the text is an IPv4 or IPv6 address."""
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


def _is_interface(text: str) -> bool:
    """Tell whether the text is an address with a prefix length, such as ``192.0.2.10/24``."""
    try:
        ipaddress.ip_interface(text)
    except ValueError:
        return False
    return True


def _is_hostname_or_ip(text: str) -> bool:
    return _is_ip(text) or bool(_DOMAIN_RE.match(text))


def _list(r: _Reader, data: Mapping[str, Any], key: str, path: str) -> list[Any]:
    value = data.get(key)
    if value is None:
        return []
    if not isinstance(value, list):
        r.add(f"{path}.{key}", "must be a list")
        return []
    return value


def _read_match(r: _Reader, data: Any, where: str) -> dict[str, str] | None:
    """Read a ``{mac}``/``{name}`` interface match; ``None`` if invalid (problems are recorded)."""
    match = r.mapping(data, where, optional=("mac", "name"))
    if match is None:
        return None
    ok = True
    if not match:
        r.add(where, "needs 'mac' or 'name'")
        ok = False
    if "mac" in match and not (isinstance(match["mac"], str) and _MAC_RE.match(match["mac"])):
        r.add(f"{where}.mac", f"is not a valid MAC address: {match['mac']!r}")
        ok = False
    if "name" in match and not (isinstance(match["name"], str) and match["name"].strip()):
        r.add(f"{where}.name", "must be a non-empty string")
        ok = False
    return {k: str(v) for k, v in match.items()} if ok else None


def _read_ip(r: _Reader, m: Mapping[str, Any], where: str) -> tuple[tuple[str, ...], str | None]:
    """Read the ``addresses`` and ``gateway`` of an interface, bond or VLAN."""
    addresses = r.string_list(m, "addresses", where, _is_interface, "address with prefix")
    gateway = r.string(m, "gateway", where)
    if gateway is not None and not _is_ip(gateway):
        r.add(f"{where}.gateway", f"is not a valid IP address: {gateway!r}")
        gateway = None
    return addresses, gateway


def _read_vlans(r: _Reader, m: Mapping[str, Any], where: str, parent: str | None) -> tuple[Vlan, ...]:
    """Read the ``vlans`` of an interface or bond.

    A VLAN is named ``<parent>.<id>`` when the parent has a fixed name, else ``vlan<id>``.
    """
    vlans: list[Vlan] = []
    seen: set[int] = set()
    for j, item in enumerate(_list(r, m, "vlans", where)):
        at = f"{where}.vlans[{j}]"
        v = r.mapping(item, at, required=("id",), optional=("name", "addresses", "gateway"))
        if v is None:
            continue
        vid = v.get("id")
        if isinstance(vid, bool) or not isinstance(vid, int) or not 1 <= vid <= 4094:
            r.add(f"{at}.id", f"must be an integer from 1 to 4094: {vid!r}")
            continue
        if vid in seen:
            r.add(f"{at}.id", f"VLAN {vid} is listed twice")
            continue
        seen.add(vid)
        default = f"{parent}.{vid}" if parent else f"vlan{vid}"
        name = r.string(v, "name", at, _VLAN_NAME_RE, "interface name (15 characters at most)")
        if name is None and "name" not in v and not _VLAN_NAME_RE.match(default):
            r.add(f"{at}.name", f"is required: the default {default!r} is longer than 15 characters")
            continue
        addresses, gateway = _read_ip(r, v, at)
        vlans.append(Vlan(vid, name or default, addresses, gateway))
    return tuple(vlans)


def _read_network(r: _Reader, n: Mapping[str, Any]) -> tuple[list[NetworkInterface], list[Bond]]:
    """Read ``network.interfaces`` and ``network.bonds``."""
    interfaces: list[NetworkInterface] = []
    for i, item in enumerate(_list(r, n, "interfaces", "network")):
        where = f"network.interfaces[{i}]"
        m = r.mapping(item, where, required=("match",), optional=("addresses", "gateway", "vlans"))
        if m is None:
            continue
        match = _read_match(r, m.get("match"), f"{where}.match")
        addresses, gateway = _read_ip(r, m, where)
        name = (match or {}).get("name", "")
        vlans = _read_vlans(r, m, where, name if _IFNAME_RE.match(name) else None)
        if match:
            interfaces.append(NetworkInterface(match, addresses, gateway, vlans))

    bonds: list[Bond] = []
    for i, item in enumerate(_list(r, n, "bonds", "network")):
        where = f"network.bonds[{i}]"
        b = r.mapping(
            item,
            where,
            required=("name", "members"),
            optional=("mode", "miimon", "lacp_rate", "xmit_hash_policy", "addresses", "gateway", "vlans"),
        )
        if b is None:
            continue
        name = r.string(b, "name", where, _IFNAME_RE, "interface name (15 characters at most)")
        members = []
        for j, raw in enumerate(_list(r, b, "members", where)):
            member = _read_match(r, raw, f"{where}.members[{j}]")
            if member is not None:
                members.append(member)
        if "members" in b and not b["members"]:
            r.add(f"{where}.members", "needs at least one interface")
        mode = b.get("mode", "active-backup")
        if mode not in BOND_MODES:
            r.add(f"{where}.mode", f"must be one of {', '.join(BOND_MODES)}")
            mode = "active-backup"
        miimon = b.get("miimon", 100)
        if isinstance(miimon, bool) or not isinstance(miimon, int) or miimon < 0:
            r.add(f"{where}.miimon", "must be a number of milliseconds (0 or more)")
            miimon = 100
        lacp_rate = b.get("lacp_rate")
        if lacp_rate is not None:
            if mode != "802.3ad":
                r.add(f"{where}.lacp_rate", "only applies to mode 802.3ad")
            elif lacp_rate not in LACP_RATES:
                r.add(f"{where}.lacp_rate", f"must be one of {', '.join(LACP_RATES)}")
        policy = b.get("xmit_hash_policy")
        if policy is not None:
            if mode not in _HASH_MODES:
                r.add(f"{where}.xmit_hash_policy", f"only applies to modes {', '.join(_HASH_MODES)}")
            elif policy not in XMIT_HASH_POLICIES:
                r.add(f"{where}.xmit_hash_policy", f"must be one of {', '.join(XMIT_HASH_POLICIES)}")
        addresses, gateway = _read_ip(r, b, where)
        vlans = _read_vlans(r, b, where, name)
        if name and members:
            bonds.append(Bond(name, tuple(members), mode, miimon, lacp_rate, policy, addresses, gateway, vlans))

    # Names must be unique, and an interface belongs to one bond at most and is not configured on its own.
    names: dict[str, str] = {}

    def claim(name: str, where: str) -> None:
        if name in names:
            r.add(where, f"interface name {name!r} is already used by {names[name]}")
        else:
            names[name] = where

    for i, iface in enumerate(interfaces):
        for j, vlan in enumerate(iface.vlans):
            claim(vlan.name, f"network.interfaces[{i}].vlans[{j}]")
    for i, bond in enumerate(bonds):
        claim(bond.name, f"network.bonds[{i}]")
        for j, vlan in enumerate(bond.vlans):
            claim(vlan.name, f"network.bonds[{i}].vlans[{j}]")
    for i, iface in enumerate(interfaces):
        if iface.match.get("name") in names:
            r.add(f"network.interfaces[{i}].match.name", f"{iface.match['name']!r} is a bond or VLAN name")
    used = {tuple(sorted(f.match.items())): f"network.interfaces[{i}]" for i, f in enumerate(interfaces)}
    for i, bond in enumerate(bonds):
        for j, member in enumerate(bond.members):
            key = tuple(sorted(member.items()))
            if key in used:
                r.add(f"network.bonds[{i}].members[{j}]", f"{member} is already used by {used[key]}")
            else:
                used[key] = f"network.bonds[{i}]"
    return interfaces, bonds


def loads_host(text: str) -> HostConfig:
    """Parse and validate host.yml text; raise `ConfigError` listing every problem."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError([Problem("", f"not valid YAML: {exc}")]) from exc

    r = _Reader()
    top = r.mapping(
        data,
        "",
        required=("schema", "identity", "locale", "admin", "storage"),
        optional=("install", "time", "dns", "pki", "network", "packages", "repositories"),
    )
    if top is None:
        raise ConfigError(r.problems)

    if top.get("schema") != SCHEMA_VERSION and "schema" in top:
        r.add("schema", f"unsupported schema version {top['schema']!r}; expected {SCHEMA_VERSION}")

    # install
    mode = "install"
    if "install" in top:
        inst = r.mapping(top["install"], "install", optional=("mode",))
        if inst is not None and "mode" in inst:
            if inst["mode"] in {"install", "check"}:
                mode = inst["mode"]
            else:
                r.add("install.mode", "must be 'install' or 'check'")

    # identity
    identity = None
    ident = r.mapping(top.get("identity"), "identity", required=("hostname",), optional=("domain",))
    if ident is not None:
        hostname = r.string(ident, "hostname", "identity", _HOSTNAME_RE, "hostname")
        domain = r.string(ident, "domain", "identity", _DOMAIN_RE, "domain name")
        if hostname:
            identity = Identity(hostname, domain)

    # locale
    locale = None
    loc = r.mapping(top.get("locale"), "locale", required=("lang", "timezone", "keyboard"))
    if loc is not None:
        lang = r.string(loc, "lang", "locale", _LANG_RE, "locale such as en_US.UTF-8")
        tz = r.string(loc, "timezone", "locale", _TZ_RE, "timezone such as Europe/Paris")
        kb = r.string(loc, "keyboard", "locale", _KEYBOARD_RE, "keyboard layout")
        if lang and tz and kb:
            locale = Locale(lang, tz, kb)

    # time, dns, pki
    ntp: tuple[str, ...] = ()
    if "time" in top:
        t = r.mapping(top["time"], "time", optional=("ntp",))
        if t is not None:
            ntp = r.string_list(t, "ntp", "time", _is_hostname_or_ip, "host name or address")
    dns_servers: tuple[str, ...] = ()
    dns_search: tuple[str, ...] = ()
    if "dns" in top:
        d = r.mapping(top["dns"], "dns", optional=("servers", "search"))
        if d is not None:
            dns_servers = r.string_list(d, "servers", "dns", _is_ip, "IP address")
            dns_search = r.string_list(d, "search", "dns", _DOMAIN_RE.match, "domain name")
    ca_certs: tuple[str, ...] = ()
    if "pki" in top:
        p = r.mapping(top["pki"], "pki", optional=("ca_certs",))
        if p is not None:
            ca_certs = r.string_list(p, "ca_certs", "pki")

    # network
    interfaces: list[NetworkInterface] = []
    bonds: list[Bond] = []
    network_backend = "auto"
    if "network" in top:
        n = r.mapping(top["network"], "network", optional=("interfaces", "bonds", "backend"))
        if n is not None and "backend" in n:
            if n["backend"] in NETWORK_BACKENDS:
                network_backend = n["backend"]
            else:
                r.add("network.backend", f"must be one of {', '.join(NETWORK_BACKENDS)}")
        interfaces, bonds = _read_network(r, n or {})

    # admin
    admin = None
    a = r.mapping(
        top.get("admin"),
        "admin",
        required=("name", "password_hash"),
        optional=("ssh_authorized_keys", "sudo", "sudo_nopasswd"),
    )
    if a is not None:
        name = r.string(a, "name", "admin", _USER_RE, "user name")
        pw = r.string(
            a,
            "password_hash",
            "admin",
            _HASH_RE,
            "crypt hash or '!' (clear-text passwords are rejected)",
        )
        keys = r.string_list(a, "ssh_authorized_keys", "admin", _SSH_KEY_RE.match, "SSH public key")
        sudo = r.boolean(a, "sudo", "admin", True)
        nopasswd = r.boolean(a, "sudo_nopasswd", "admin", False)
        if pw in ("!", "*"):
            if not keys:
                r.add("admin", "password login is disabled and no SSH key is given: nobody can log in")
            if sudo and not nopasswd:
                r.add("admin", "password is disabled, so sudo needs sudo_nopasswd: true")
        if name and pw:
            admin = Admin(name, pw, keys, sudo, nopasswd)

    # packages, repositories
    extra: tuple[str, ...] = ()
    if "packages" in top:
        pk = r.mapping(top["packages"], "packages", optional=("extra",))
        if pk is not None:
            extra = r.string_list(pk, "extra", "packages")
    repos: list[Repository] = []
    keep_defaults = True
    if "repositories" in top:
        rp = r.mapping(top["repositories"], "repositories", optional=("post_install", "keep_defaults"))
        if rp is not None:
            keep_defaults = r.boolean(rp, "keep_defaults", "repositories", True)
        items = (rp or {}).get("post_install") or []
        if not isinstance(items, list):
            r.add("repositories.post_install", "must be a list")
            items = []
        for i, item in enumerate(items):
            where = f"repositories.post_install[{i}]"
            m = r.mapping(item, where, required=("name", "url"), optional=("suites", "components", "key"))
            if m is None:
                continue
            rname = r.string(m, "name", where, _REPO_NAME_RE, "repository name")
            url = r.string(m, "url", where, _URL_RE, "http(s) or file URL")
            suites = r.string_list(m, "suites", where, _WORD_RE.match, "suite")
            components = r.string_list(m, "components", where, _WORD_RE.match, "component")
            key = r.string(m, "key", where)
            if key is not None and not _URL_RE.match(key) and (key.startswith("/") or ".." in key):
                r.add(f"{where}.key", "must be a URL or a path relative to the CONFIG partition")
            if rname and url:
                repos.append(Repository(rname, url, suites, components or ("main",), key))

    # storage
    storage = None
    s = r.mapping(top.get("storage"), "storage", required=("recipe", "disks"), optional=("wipe_non_empty",))
    if s is not None:
        recipe = r.string(s, "recipe", "storage")
        wipe = r.boolean(s, "wipe_non_empty", "storage", False)
        matchers: dict[str, Matcher] = {}
        raw_disks = s.get("disks")
        if "disks" in s:
            if not isinstance(raw_disks, Mapping) or not raw_disks:
                r.add("storage.disks", "must be a non-empty mapping of alias to matcher")
            else:
                for alias, spec in raw_disks.items():
                    where = f"storage.disks.{alias}"
                    if not isinstance(alias, str) or not ALIAS_RE.match(alias):
                        r.add(where, "alias must match [a-zA-Z0-9_-]+")
                        continue
                    matcher, problems = parse_matcher(spec, where)
                    r.problems.extend(problems)
                    if matcher is not None:
                        matchers[alias] = matcher
        if recipe and not r.problems:
            storage = Storage(recipe, matchers, wipe)

    if mode == "install" and "CHANGEME" in text:
        r.add(
            "install.mode",
            "the file still contains CHANGEME placeholders; edit them before installing",
        )

    if r.problems or not (identity and locale and admin and storage):
        raise ConfigError(r.problems)

    return HostConfig(
        identity=identity,
        locale=locale,
        admin=admin,
        storage=storage,
        mode=mode,
        ntp=ntp,
        dns_servers=dns_servers,
        dns_search=dns_search,
        ca_certs=ca_certs,
        interfaces=tuple(interfaces),
        bonds=tuple(bonds),
        network_backend=network_backend,
        extra_packages=extra,
        post_install_repos=tuple(repos),
        keep_default_repos=keep_defaults,
        raw=top,
    )


def load_host(path: str | Path) -> HostConfig:
    """Load host.yml from a file."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError([Problem("", f"cannot read {path}: {exc.strerror or exc}")]) from exc
    return loads_host(text)
