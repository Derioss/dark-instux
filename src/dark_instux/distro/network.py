"""Render the distro-neutral `network` section of host.yml for each network stack.

Rules shared by every renderer:
- an interface with no address uses DHCP (IPv4) and router advertisements;
- no interface at all: every wired interface uses DHCP;
- DNS servers and search domains are global, not tied to one interface.
"""

from __future__ import annotations

import ipaddress

import yaml

from dark_instux.config.host import HostConfig, NetworkInterface


def _split(iface: NetworkInterface) -> tuple[list[str], list[str]]:
    """Split the addresses of an interface into IPv4 and IPv6 lists."""
    v4 = [a for a in iface.addresses if ipaddress.ip_interface(a).version == 4]
    v6 = [a for a in iface.addresses if ipaddress.ip_interface(a).version == 6]
    return v4, v6


def _gateway_version(gateway: str | None) -> int | None:
    return ipaddress.ip_address(gateway).version if gateway else None


def networkd_files(host: HostConfig) -> dict[str, str]:
    """systemd-networkd .network files plus a systemd-resolved drop-in."""
    files: dict[str, str] = {}
    if not host.interfaces:
        files["/etc/systemd/network/80-dark-instux-dhcp.network"] = (
            "[Match]\nType=ether\nName=en* eth*\n\n[Network]\nDHCP=yes\n"
        )
    for i, iface in enumerate(host.interfaces):
        lines = ["[Match]"]
        if "mac" in iface.match:
            lines.append(f"MACAddress={iface.match['mac'].lower()}")
        if "name" in iface.match:
            lines.append(f"Name={iface.match['name']}")
        lines += ["", "[Network]"]
        if iface.addresses:
            lines += [f"Address={a}" for a in iface.addresses]
            if iface.gateway:
                lines.append(f"Gateway={iface.gateway}")
        else:
            lines.append("DHCP=yes")
        files[f"/etc/systemd/network/10-dark-instux-{i}.network"] = "\n".join(lines) + "\n"
    if host.dns_servers or host.dns_search:
        resolved = ["[Resolve]"]
        if host.dns_servers:
            resolved.append("DNS=" + " ".join(host.dns_servers))
        if host.dns_search:
            resolved.append("Domains=" + " ".join(host.dns_search))
        files["/etc/systemd/resolved.conf.d/dark-instux.conf"] = "\n".join(resolved) + "\n"
    return files


def netplan_yaml(host: HostConfig) -> str:
    """One netplan file using the networkd renderer."""
    ethernets: dict[str, dict] = {}
    if not host.interfaces:
        ethernets["dark-instux-all"] = {"match": {"name": "en*"}, "dhcp4": True}
        ethernets["dark-instux-eth"] = {"match": {"name": "eth*"}, "dhcp4": True}
    for i, iface in enumerate(host.interfaces):
        entry: dict = {"match": {}}
        if "mac" in iface.match:
            entry["match"]["macaddress"] = iface.match["mac"].lower()
        if "name" in iface.match:
            entry["match"]["name"] = iface.match["name"]
        if iface.addresses:
            entry["addresses"] = list(iface.addresses)
            if iface.gateway:
                entry["routes"] = [{"to": "default", "via": iface.gateway}]
        else:
            entry["dhcp4"] = True
        if host.dns_servers or host.dns_search:
            ns: dict = {}
            if host.dns_servers:
                ns["addresses"] = list(host.dns_servers)
            if host.dns_search:
                ns["search"] = list(host.dns_search)
            entry["nameservers"] = ns
        ethernets[f"dark-instux-{i}"] = entry
    doc = {"network": {"version": 2, "renderer": "networkd", "ethernets": ethernets}}
    return "# Written by dark-instux\n" + yaml.safe_dump(doc, sort_keys=False)


def networkmanager_files(host: HostConfig) -> dict[str, str]:
    """NetworkManager keyfiles (mode 0600) and a global DNS drop-in.

    With no interface listed nothing is written for connections: NetworkManager
    already brings every wired interface up with DHCP.
    """
    files: dict[str, str] = {}
    for i, iface in enumerate(host.interfaces):
        v4, v6 = _split(iface)
        gw_v = _gateway_version(iface.gateway)
        lines = ["[connection]", f"id=dark-instux-{i}", "type=ethernet", "autoconnect=true"]
        if "name" in iface.match:
            lines.append(f"interface-name={iface.match['name']}")
        lines += ["", "[ethernet]"]
        if "mac" in iface.match:
            lines.append(f"mac-address={iface.match['mac'].upper()}")
        lines += ["", "[ipv4]"]
        if v4:
            lines.append("method=manual")
            for n, addr in enumerate(v4, 1):
                gw = f",{iface.gateway}" if n == 1 and gw_v == 4 else ""
                lines.append(f"address{n}={addr}{gw}")
        elif v6:
            lines.append("method=disabled")
        else:
            lines.append("method=auto")
        lines += ["", "[ipv6]"]
        if v6:
            lines.append("method=manual")
            for n, addr in enumerate(v6, 1):
                gw = f",{iface.gateway}" if n == 1 and gw_v == 6 else ""
                lines.append(f"address{n}={addr}{gw}")
        else:
            lines.append("method=auto")
        files[f"/etc/NetworkManager/system-connections/dark-instux-{i}.nmconnection"] = "\n".join(lines) + "\n"
    if host.dns_servers or host.dns_search:
        conf = ["[global-dns]"]
        if host.dns_search:
            conf.append("searches=" + ",".join(host.dns_search))
        if host.dns_servers:
            conf += ["", "[global-dns-domain-*]", "servers=" + ",".join(host.dns_servers)]
        files["/etc/NetworkManager/conf.d/90-dark-instux-dns.conf"] = "\n".join(conf) + "\n"
    return files
