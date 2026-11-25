"""Render the distro-neutral `network` section of host.yml for each network stack.

Rules shared by every renderer:
- an interface with no address uses DHCP (IPv4) and router advertisements;
- an interface or bond that carries VLANs and has no address gets no IP at all;
- no interface and no bond at all: every wired interface uses DHCP;
- DNS servers and search domains are global, not tied to one interface.
"""

from __future__ import annotations

import ipaddress
import uuid

import yaml

from dark_instux.config.host import HostConfig, Vlan


def _gateway_version(gateway: str | None) -> int | None:
    return ipaddress.ip_address(gateway).version if gateway else None


def _uuid(conn_id: str) -> str:
    """Stable connection UUID, so VLANs can name their parent whatever its interface name."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"dark-instux:{conn_id}"))


def _vlans(host: HostConfig) -> list[tuple[str, Vlan]]:
    """Every VLAN with its parent: the interface's connection id or the bond name."""
    out = [(f"dark-instux-{i}", v) for i, iface in enumerate(host.interfaces) for v in iface.vlans]
    return out + [(b.name, v) for b in host.bonds for v in b.vlans]


# --- systemd-networkd -------------------------------------------------------------------------


def _networkd_ip(addresses: tuple[str, ...], gateway: str | None, link_only: bool) -> list[str]:
    if link_only:
        return ["LinkLocalAddressing=no", "IPv6AcceptRA=no"]
    if not addresses:
        return ["DHCP=yes"]
    return [f"Address={a}" for a in addresses] + ([f"Gateway={gateway}"] if gateway else [])


def _networkd_match(match: dict[str, str], *, member: bool = False) -> list[str]:
    # Bonds and VLANs share their members' or parent's MAC: only match the physical device.
    lines = ["[Match]"]
    if "mac" in match:
        key = "PermanentMACAddress" if member else "MACAddress"
        lines += ["Type=ether", f"{key}={match['mac'].lower()}"]
    if "name" in match:
        lines.append(f"Name={match['name']}")
    return lines


def networkd_files(host: HostConfig) -> dict[str, str]:
    """systemd-networkd .netdev and .network files plus a systemd-resolved drop-in.

    Prefixes order the files: bond members (05) before bonds (06), VLANs (07) and interfaces (10), so
    an interface matched by a name pattern never takes a bond member.
    """
    files: dict[str, str] = {}
    base = "/etc/systemd/network"
    if not host.interfaces and not host.bonds:
        files[f"{base}/80-dark-instux-dhcp.network"] = "[Match]\nType=ether\nName=en* eth*\n\n[Network]\nDHCP=yes\n"
    for i, iface in enumerate(host.interfaces):
        lines = [*_networkd_match(iface.match), "", "[Network]"]
        lines += _networkd_ip(iface.addresses, iface.gateway, iface.link_only)
        lines += [f"VLAN={v.name}" for v in iface.vlans]
        files[f"{base}/10-dark-instux-{i}.network"] = "\n".join(lines) + "\n"
    for bond in host.bonds:
        params = [f"Mode={bond.mode}", f"MIIMonitorSec={bond.miimon}ms"]
        if bond.lacp_rate:
            params.append(f"LACPTransmitRate={bond.lacp_rate}")
        if bond.xmit_hash_policy:
            params.append(f"TransmitHashPolicy={bond.xmit_hash_policy}")
        files[f"{base}/06-dark-instux-bond-{bond.name}.netdev"] = (
            f"[NetDev]\nName={bond.name}\nKind=bond\n\n[Bond]\n" + "\n".join(params) + "\n"
        )
        lines = ["[Match]", f"Name={bond.name}", "", "[Network]"]
        lines += _networkd_ip(bond.addresses, bond.gateway, bond.link_only)
        lines += [f"VLAN={v.name}" for v in bond.vlans]
        files[f"{base}/06-dark-instux-bond-{bond.name}.network"] = "\n".join(lines) + "\n"
        for j, member in enumerate(bond.members):
            lines = [*_networkd_match(member, member=True), "", "[Network]", f"Bond={bond.name}"]
            files[f"{base}/05-dark-instux-member-{bond.name}.{j}.network"] = "\n".join(lines) + "\n"
    for _, vlan in _vlans(host):
        files[f"{base}/07-dark-instux-vlan-{vlan.name}.netdev"] = (
            f"[NetDev]\nName={vlan.name}\nKind=vlan\n\n[VLAN]\nId={vlan.id}\n"
        )
        lines = ["[Match]", f"Name={vlan.name}", "", "[Network]", *_networkd_ip(vlan.addresses, vlan.gateway, False)]
        files[f"{base}/07-dark-instux-vlan-{vlan.name}.network"] = "\n".join(lines) + "\n"
    if host.dns_servers or host.dns_search:
        resolved = ["[Resolve]"]
        if host.dns_servers:
            resolved.append("DNS=" + " ".join(host.dns_servers))
        if host.dns_search:
            resolved.append("Domains=" + " ".join(host.dns_search))
        files["/etc/systemd/resolved.conf.d/dark-instux.conf"] = "\n".join(resolved) + "\n"
    return files


# --- netplan ----------------------------------------------------------------------------------


def _netplan_match(match: dict[str, str]) -> dict:
    out = {}
    if "mac" in match:
        out["macaddress"] = match["mac"].lower()
    if "name" in match:
        out["name"] = match["name"]
    return out


def _netplan_ip(
    host: HostConfig, entry: dict, addresses: tuple[str, ...], gateway: str | None, link_only: bool
) -> dict:
    if link_only:
        return entry
    if addresses:
        entry["addresses"] = list(addresses)
        if gateway:
            entry["routes"] = [{"to": "default", "via": gateway}]
    else:
        entry["dhcp4"] = True
    if host.dns_servers or host.dns_search:
        ns: dict = {}
        if host.dns_servers:
            ns["addresses"] = list(host.dns_servers)
        if host.dns_search:
            ns["search"] = list(host.dns_search)
        entry["nameservers"] = ns
    return entry


def netplan_yaml(host: HostConfig) -> str:
    """One netplan file using the networkd renderer."""
    ethernets: dict[str, dict] = {}
    if not host.interfaces and not host.bonds:
        ethernets["dark-instux-all"] = {"match": {"name": "en*"}, "dhcp4": True}
        ethernets["dark-instux-eth"] = {"match": {"name": "eth*"}, "dhcp4": True}
    for i, iface in enumerate(host.interfaces):
        entry = {"match": _netplan_match(iface.match)}
        ethernets[f"dark-instux-{i}"] = _netplan_ip(host, entry, iface.addresses, iface.gateway, iface.link_only)
    bonds: dict[str, dict] = {}
    for bond in host.bonds:
        ids = []
        for j, member in enumerate(bond.members):
            ids.append(f"dark-instux-{bond.name}-{j}")
            ethernets[ids[-1]] = {"match": _netplan_match(member)}
        params: dict = {"mode": bond.mode, "mii-monitor-interval": bond.miimon}
        if bond.lacp_rate:
            params["lacp-rate"] = bond.lacp_rate
        if bond.xmit_hash_policy:
            params["transmit-hash-policy"] = bond.xmit_hash_policy
        entry = {"interfaces": ids, "parameters": params}
        bonds[bond.name] = _netplan_ip(host, entry, bond.addresses, bond.gateway, bond.link_only)
    vlans = {
        v.name: _netplan_ip(host, {"id": v.id, "link": parent}, v.addresses, v.gateway, False)
        for parent, v in _vlans(host)
    }
    net: dict = {"version": 2, "renderer": "networkd", "ethernets": ethernets}
    if bonds:
        net["bonds"] = bonds
    if vlans:
        net["vlans"] = vlans
    return "# Written by dark-instux\n" + yaml.safe_dump({"network": net}, sort_keys=False)


# --- NetworkManager ---------------------------------------------------------------------------


def _nm_ip(addresses: tuple[str, ...], gateway: str | None, link_only: bool) -> list[str]:
    if link_only:
        return ["", "[ipv4]", "method=disabled", "", "[ipv6]", "method=disabled"]
    v4 = [a for a in addresses if ipaddress.ip_interface(a).version == 4]
    v6 = [a for a in addresses if ipaddress.ip_interface(a).version == 6]
    gw_v = _gateway_version(gateway)
    lines = ["", "[ipv4]"]
    if v4:
        lines.append("method=manual")
        for n, addr in enumerate(v4, 1):
            lines.append(f"address{n}={addr}" + (f",{gateway}" if n == 1 and gw_v == 4 else ""))
    else:
        lines.append("method=disabled" if v6 else "method=auto")
    lines += ["", "[ipv6]"]
    if v6:
        lines.append("method=manual")
        for n, addr in enumerate(v6, 1):
            lines.append(f"address{n}={addr}" + (f",{gateway}" if n == 1 and gw_v == 6 else ""))
    else:
        lines.append("method=auto")
    return lines


def _nm_connection(conn_id: str, kind: str, ifname: str | None = None) -> list[str]:
    lines = ["[connection]", f"id={conn_id}", f"uuid={_uuid(conn_id)}", f"type={kind}", "autoconnect=true"]
    return lines + ([f"interface-name={ifname}"] if ifname else [])


def networkmanager_files(host: HostConfig) -> dict[str, str]:
    """NetworkManager keyfiles (mode 0600) and a global DNS drop-in.

    With no interface or bond listed nothing is written for connections: NetworkManager
    already brings every wired interface up with DHCP.
    """
    files: dict[str, str] = {}
    base = "/etc/NetworkManager/system-connections"

    def ethernet(conn_id: str, match: dict[str, str], extra: list[str]) -> list[str]:
        lines = [*_nm_connection(conn_id, "ethernet", match.get("name")), *extra, "", "[ethernet]"]
        return lines + ([f"mac-address={match['mac'].upper()}"] if "mac" in match else [])

    for i, iface in enumerate(host.interfaces):
        lines = ethernet(f"dark-instux-{i}", iface.match, [])
        lines += _nm_ip(iface.addresses, iface.gateway, iface.link_only)
        files[f"{base}/dark-instux-{i}.nmconnection"] = "\n".join(lines) + "\n"
    for bond in host.bonds:
        conn_id = f"dark-instux-bond-{bond.name}"
        options = [f"mode={bond.mode}", f"miimon={bond.miimon}"]
        if bond.lacp_rate:
            options.append(f"lacp_rate={bond.lacp_rate}")
        if bond.xmit_hash_policy:
            options.append(f"xmit_hash_policy={bond.xmit_hash_policy}")
        lines = [*_nm_connection(conn_id, "bond", bond.name), "", "[bond]", *options]
        lines += _nm_ip(bond.addresses, bond.gateway, bond.link_only)
        files[f"{base}/{conn_id}.nmconnection"] = "\n".join(lines) + "\n"
        for j, member in enumerate(bond.members):
            # master/slave-type rather than controller/port-type: understood by every NetworkManager release.
            member_id = f"{conn_id}-{j}"
            lines = ethernet(member_id, member, [f"master={bond.name}", "slave-type=bond"])
            files[f"{base}/{member_id}.nmconnection"] = "\n".join(lines) + "\n"
    for parent, vlan in _vlans(host):
        parent_id = parent if parent.startswith("dark-instux-") else f"dark-instux-bond-{parent}"
        conn_id = f"dark-instux-vlan-{vlan.name}"
        lines = [*_nm_connection(conn_id, "vlan", vlan.name), "", "[vlan]", f"id={vlan.id}"]
        lines += [f"parent={_uuid(parent_id)}", *_nm_ip(vlan.addresses, vlan.gateway, False)]
        files[f"{base}/{conn_id}.nmconnection"] = "\n".join(lines) + "\n"
    if host.dns_servers or host.dns_search:
        conf = ["[global-dns]"]
        if host.dns_search:
            conf.append("searches=" + ",".join(host.dns_search))
        if host.dns_servers:
            conf += ["", "[global-dns-domain-*]", "servers=" + ",".join(host.dns_servers)]
        files["/etc/NetworkManager/conf.d/90-dark-instux-dns.conf"] = "\n".join(conf) + "\n"
    return files
