from __future__ import annotations

import pytest
import yaml

from dark_instux.config import loads_host
from dark_instux.distro import network
from dark_instux.errors import ConfigError

from .conftest import HOST_YML


def host(network_yaml: str = None, dns: bool = True):
    text = HOST_YML
    if network_yaml is not None:
        start = text.index("network:")
        end = text.index("admin:")
        text = text[:start] + network_yaml + text[end:]
    if not dns:
        text = text.replace("  servers: [10.0.0.2]\n  search: [corp.example]\n", "  servers: []\n")
    return loads_host(text)


DUAL = """network:
  interfaces:
    - match: {name: eno1}
    - match: {mac: "AA:BB:CC:DD:EE:01"}
      addresses: [10.0.1.5/24, "2001:db8::5/64"]
      gateway: 10.0.1.1
"""


def test_networkd_static_dhcp_and_dns():
    files = network.networkd_files(host(DUAL))
    dhcp = files["/etc/systemd/network/10-dark-instux-0.network"]
    static = files["/etc/systemd/network/10-dark-instux-1.network"]
    assert "Name=eno1" in dhcp and "DHCP=yes" in dhcp
    assert "MACAddress=aa:bb:cc:dd:ee:01" in static
    assert "Address=10.0.1.5/24" in static and "Address=2001:db8::5/64" in static
    assert "Gateway=10.0.1.1" in static and "DHCP" not in static
    assert files["/etc/systemd/resolved.conf.d/dark-instux.conf"] == ("[Resolve]\nDNS=10.0.0.2\nDomains=corp.example\n")


def test_networkd_defaults_to_dhcp_everywhere():
    files = network.networkd_files(host("network:\n  interfaces: []\n", dns=False))
    assert list(files) == ["/etc/systemd/network/80-dark-instux-dhcp.network"]


def test_netplan_is_valid_yaml():
    doc = yaml.safe_load(network.netplan_yaml(host(DUAL)))["network"]
    assert doc["renderer"] == "networkd"
    eth = doc["ethernets"]
    assert eth["dark-instux-0"] == {
        "match": {"name": "eno1"},
        "dhcp4": True,
        "nameservers": {"addresses": ["10.0.0.2"], "search": ["corp.example"]},
    }
    assert eth["dark-instux-1"]["routes"] == [{"to": "default", "via": "10.0.1.1"}]
    assert eth["dark-instux-1"]["match"] == {"macaddress": "aa:bb:cc:dd:ee:01"}


def test_networkmanager_keyfiles():
    files = network.networkmanager_files(host(DUAL))
    dhcp = files["/etc/NetworkManager/system-connections/dark-instux-0.nmconnection"]
    static = files["/etc/NetworkManager/system-connections/dark-instux-1.nmconnection"]
    assert "interface-name=eno1" in dhcp and "[ipv4]\nmethod=auto" in dhcp
    assert "mac-address=AA:BB:CC:DD:EE:01" in static
    assert "address1=10.0.1.5/24,10.0.1.1" in static
    assert "[ipv6]\nmethod=manual\naddress1=2001:db8::5/64\n" in static
    dns = files["/etc/NetworkManager/conf.d/90-dark-instux-dns.conf"]
    assert "searches=corp.example" in dns and "servers=10.0.0.2" in dns


def test_networkmanager_no_interfaces_writes_nothing():
    assert network.networkmanager_files(host("network:\n  interfaces: []\n", dns=False)) == {}


BONDED = """network:
  interfaces:
    - match: {mac: "AA:BB:CC:DD:EE:03"}
      vlans:
        - id: 20
          addresses: [10.0.20.5/24]
  bonds:
    - name: bond0
      mode: 802.3ad
      lacp_rate: fast
      xmit_hash_policy: layer3+4
      members: [{mac: "aa:bb:cc:dd:ee:01"}, {name: eno2}]
      vlans:
        - id: 100
          addresses: [10.0.100.5/24]
          gateway: 10.0.100.1
        - id: 200
"""


def test_bond_and_vlans_are_parsed():
    h = host(BONDED)
    (bond,) = h.bonds
    assert bond.mode == "802.3ad" and bond.miimon == 100 and bond.link_only
    assert [(v.id, v.name) for v in bond.vlans] == [(100, "bond0.100"), (200, "bond0.200")]
    assert h.interfaces[0].vlans[0].name == "vlan20" and h.interfaces[0].link_only


def test_networkd_bond_and_vlans():
    files = network.networkd_files(host(BONDED))
    d = "/etc/systemd/network/"
    assert "Kind=bond" in files[d + "06-dark-instux-bond-bond0.netdev"]
    assert "Mode=802.3ad\nMIIMonitorSec=100ms\nLACPTransmitRate=fast" in files[d + "06-dark-instux-bond-bond0.netdev"]
    bond = files[d + "06-dark-instux-bond-bond0.network"]
    assert "LinkLocalAddressing=no" in bond and "VLAN=bond0.100\nVLAN=bond0.200" in bond and "DHCP" not in bond
    member = files[d + "05-dark-instux-member-bond0.0.network"]
    assert "Type=ether\nPermanentMACAddress=aa:bb:cc:dd:ee:01" in member and "Bond=bond0" in member
    assert "Name=eno2" in files[d + "05-dark-instux-member-bond0.1.network"]
    assert "Kind=vlan\n\n[VLAN]\nId=100" in files[d + "07-dark-instux-vlan-bond0.100.netdev"]
    assert "Gateway=10.0.100.1" in files[d + "07-dark-instux-vlan-bond0.100.network"]
    assert "DHCP=yes" in files[d + "07-dark-instux-vlan-bond0.200.network"]
    parent = files[d + "10-dark-instux-0.network"]
    assert "Type=ether" in parent and "VLAN=vlan20" in parent
    assert d + "80-dark-instux-dhcp.network" not in files


def test_netplan_bond_and_vlans():
    doc = yaml.safe_load(network.netplan_yaml(host(BONDED)))["network"]
    assert doc["bonds"]["bond0"] == {
        "interfaces": ["dark-instux-bond0-0", "dark-instux-bond0-1"],
        "parameters": {
            "mode": "802.3ad",
            "mii-monitor-interval": 100,
            "lacp-rate": "fast",
            "transmit-hash-policy": "layer3+4",
        },
    }
    assert doc["ethernets"]["dark-instux-bond0-0"] == {"match": {"macaddress": "aa:bb:cc:dd:ee:01"}}
    assert doc["ethernets"]["dark-instux-0"] == {"match": {"macaddress": "aa:bb:cc:dd:ee:03"}}
    assert doc["vlans"]["bond0.100"]["link"] == "bond0"
    assert doc["vlans"]["bond0.100"]["routes"] == [{"to": "default", "via": "10.0.100.1"}]
    assert doc["vlans"]["vlan20"]["link"] == "dark-instux-0"
    assert doc["vlans"]["bond0.200"]["dhcp4"] is True


def test_networkmanager_bond_and_vlans():
    files = network.networkmanager_files(host(BONDED))
    d = "/etc/NetworkManager/system-connections/"
    bond = files[d + "dark-instux-bond-bond0.nmconnection"]
    assert "type=bond\nautoconnect=true\ninterface-name=bond0" in bond
    assert "[bond]\nmode=802.3ad\nmiimon=100\nlacp_rate=fast\nxmit_hash_policy=layer3+4" in bond
    assert "[ipv4]\nmethod=disabled" in bond and "[ipv6]\nmethod=disabled" in bond
    member = files[d + "dark-instux-bond-bond0-0.nmconnection"]
    assert "master=bond0\nslave-type=bond" in member and "mac-address=AA:BB:CC:DD:EE:01" in member
    assert "[ipv4]" not in member
    parent_uuid = next(
        line.split("=", 1)[1]
        for line in files[d + "dark-instux-0.nmconnection"].splitlines()
        if line.startswith("uuid=")
    )
    vlan20 = files[d + "dark-instux-vlan-vlan20.nmconnection"]
    assert f"[vlan]\nid=20\nparent={parent_uuid}" in vlan20
    assert "address1=10.0.100.5/24,10.0.100.1" in files[d + "dark-instux-vlan-bond0.100.nmconnection"]


@pytest.mark.parametrize(
    "bonds, error",
    [
        ("- {name: bond0, members: []}", "needs at least one interface"),
        ("- {name: bond0, members: [{name: eno1}], mode: lacp}", "mode: must be one of"),
        ("- {name: bond0, members: [{name: eno1}], lacp_rate: fast}", "only applies to mode 802.3ad"),
        ("- {name: bond0, members: [{name: eno1}], xmit_hash_policy: layer3+4}", "only applies to modes"),
        ("- {name: bond0, members: [{name: eno1}], vlans: [{id: 5000}]}", "from 1 to 4094"),
        ("- {name: bond0, members: [{name: eno1}], vlans: [{id: 5}, {id: 5}]}", "VLAN 5 is listed twice"),
        ("- {name: a-very-long-bond-name, members: [{name: eno1}]}", "interface name"),
        ("- {name: bond0123456, members: [{name: eno1}], vlans: [{id: 1000}]}", "longer than 15"),
        ('- {name: bond0, members: [{mac: "aa:bb:cc:dd:ee:ff"}]}', "already used by network.interfaces[0]"),
        ("- {name: b0, members: [{name: x}]}\n    - {name: b0, members: [{name: y}]}", "'b0' is already used"),
        (
            "- {name: b0, members: [{name: x}]}\n    - {name: b1, members: [{name: x}]}",
            "already used by network.bonds[0]",
        ),
    ],
)
def test_bond_validation(bonds, error):
    net = 'network:\n  interfaces:\n    - match: {mac: "aa:bb:cc:dd:ee:ff"}\n  bonds:\n    ' + bonds + "\n"
    with pytest.raises(ConfigError) as info:
        host(net)
    assert error in "\n".join(str(p) for p in info.value.problems)


def test_duplicate_default_vlan_names_are_rejected():
    net = """network:
  interfaces:
    - match: {mac: "aa:bb:cc:dd:ee:01"}
      vlans: [{id: 7}]
    - match: {mac: "aa:bb:cc:dd:ee:02"}
      vlans: [{id: 7}]
"""
    with pytest.raises(ConfigError, match="'vlan7' is already used"):
        host(net)
