from __future__ import annotations

import yaml

from dark_instux.config import loads_host
from dark_instux.distro import network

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
