from __future__ import annotations

import pytest

from dark_instux.disks.matchers import matcher_from_scan, normalize, parse_matcher, parse_size
from dark_instux.disks.model import Disk


def make(data):
    matcher, problems = parse_matcher(data, "m")
    assert not problems, problems
    return matcher


def test_serial_fullmatch_and_case_insensitive(disks):
    m = make({"serial": "^s4evnx0r123456$"})
    assert [d.path for d in disks if m.matches(d)] == ["/dev/nvme0n1"]


def test_partial_serial_does_not_match(disks):
    m = make({"serial": "S4EVNX0R"})  # fullmatch: a prefix alone is not enough
    assert not any(m.matches(d) for d in disks)


def test_fields_are_anded(disks):
    m = make({"serial": "S4EVNX0R.*", "transport": "sata"})
    assert not any(m.matches(d) for d in disks)


def test_missing_attribute_never_matches(disks):
    m = make({"wwn": ".*"})
    assert [d.path for d in disks if m.matches(d)] == ["/dev/nvme0n1"]


def test_by_id_and_size(disks):
    m = make({"by_id": "nvme-Samsung.*123456", "size": {"min": "400GB", "max": "500GB"}})
    assert [d.path for d in disks if m.matches(d)] == ["/dev/nvme0n1"]


def test_size_bounds():
    small = Disk(path="/dev/sdb", size_bytes=100 * 10**9)
    assert not make({"size": {"min": "200GB"}}).matches(small)
    assert make({"size": {"max": "200GB"}}).matches(small)


def test_whitespace_is_normalised():
    d = Disk(path="/dev/sdb", model="  Samsung   SSD 970 ")
    assert make({"model": "samsung ssd 970"}).matches(d)


@pytest.mark.parametrize(
    "data, fragment",
    [
        ({}, "non-empty mapping"),
        ({"color": "red"}, "unknown matcher field"),
        ({"serial": "("}, "invalid regular expression"),
        ({"serial": ""}, "non-empty"),
        ({"size": {"min": "2TB", "max": "1GB"}}, "min is larger than max"),
        ({"size": {"min": "lots"}}, "cannot parse size"),
        ({"size": {"foo": 1}}, "min' and/or 'max"),
    ],
)
def test_invalid_matchers(data, fragment):
    matcher, problems = parse_matcher(data, "m")
    assert matcher is None
    assert any(fragment in p.message for p in problems)


def test_parse_size_units():
    assert parse_size("1KiB") == 1024
    assert parse_size("1.5 GB") == 1_500_000_000
    assert parse_size(42) == 42
    with pytest.raises(ValueError):
        parse_size("1 parsec")


def test_scan_is_escaped_and_anchored():
    pattern = matcher_from_scan(" S4EV.NX-0R+1 \n")
    assert pattern.startswith("^") and pattern.endswith("$")
    d_ok = Disk(path="/dev/sdb", serial="S4EV.NX-0R+1")
    d_other = Disk(path="/dev/sdc", serial="S4EVxNX-0R+1")  # '.' must not act as a wildcard
    m = make({"serial": pattern})
    assert m.matches(d_ok) and not m.matches(d_other)
    with pytest.raises(ValueError):
        matcher_from_scan("   ")


def test_normalize():
    assert normalize("  A  b ") == "a b"
