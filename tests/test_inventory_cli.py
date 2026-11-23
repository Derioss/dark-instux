from __future__ import annotations

import json

import pytest
import yaml

from dark_instux.cli import EXIT_INVALID, EXIT_OK, EXIT_USAGE, main
from dark_instux.disks.inventory import parse_lsblk
from dark_instux.disks.matchers import parse_matcher
from dark_instux.disks.model import Disk
from dark_instux.errors import DarkInstuxError

LSBLK = json.dumps(
    {
        "blockdevices": [
            {
                "name": "nvme0n1",
                "path": "/dev/nvme0n1",
                "type": "disk",
                "size": 480103981056,
                "model": "Samsung SSD 970 EVO Plus 500GB       ",
                "vendor": None,
                "serial": "S4EVNX0R123456 ",
                "wwn": "eui.0025385b71b0c0a1",
                "tran": "nvme",
                "rm": False,
                "fstype": None,
                "pttype": "gpt",
                "children": [{"name": "nvme0n1p1", "type": "part"}],
            },
            {
                "name": "sda",
                "path": "/dev/sda",
                "type": "disk",
                "size": "32000000000",
                "model": "Flash Drive",
                "vendor": "Generic ",
                "serial": "USBKEY0001",
                "wwn": None,
                "tran": "usb",
                "rm": "1",
                "fstype": None,
                "pttype": None,
            },
            {"name": "loop0", "path": "/dev/loop0", "type": "loop", "size": 1000, "rm": "0"},
        ]
    }
)


def test_parse_lsblk_handles_old_and_new_formats():
    by_id = {"/dev/nvme0n1": ["nvme-b", "nvme-a"]}
    nvme, usb, loop = parse_lsblk(LSBLK, by_id)
    assert nvme.serial == "S4EVNX0R123456" and nvme.model.startswith("Samsung")
    assert nvme.has_data and nvme.by_id == ("nvme-a", "nvme-b") and not nvme.removable
    assert usb.size_bytes == 32_000_000_000 and usb.removable and not usb.has_data
    assert usb.vendor == "Generic" and usb.wwn is None
    assert loop.kind == "loop" and not loop.is_candidate_kind


def test_parse_lsblk_rejects_garbage():
    with pytest.raises(DarkInstuxError):
        parse_lsblk("not json")


def test_cli_validate_ok(config_dir, capsys):
    assert main(["validate", str(config_dir / "host.yml")]) == EXIT_OK
    assert "OK: web01.corp.example, 2 disk alias(es)" in capsys.readouterr().out


def test_cli_validate_reports_problems(config_dir, capsys):
    path = config_dir / "host.yml"
    path.write_text(path.read_text().replace("hostname: web01", "hostname: '-'"))
    assert main(["validate", str(path)]) == EXIT_INVALID
    assert "identity.hostname" in capsys.readouterr().err


def test_cli_set_disk_output_round_trips_into_a_matcher(capsys):
    assert main(["set-disk", "slot-1-disk-1", "--scan", "S4EV.NX's 0R"]) == EXIT_OK
    out = capsys.readouterr().out
    assert out.startswith("slot-1-disk-1: {serial: '^")  # the quoted form shown in the docs
    spec = yaml.safe_load(out)["slot-1-disk-1"]
    matcher, problems = parse_matcher(spec, "slot-1-disk-1")
    assert not problems
    assert matcher.matches(Disk(path="/dev/sdb", serial="S4EV.NX's 0R"))
    assert not matcher.matches(Disk(path="/dev/sdc", serial="S4EVxNX's 0R"))


def test_cli_set_disk_empty_scan(capsys):
    assert main(["set-disk", "a", "--scan", "  "]) == EXIT_USAGE


def test_cli_usage_errors(capsys):
    assert main(["build"]) == EXIT_USAGE  # --distro, --storage and a target are required
    assert main(["nonsense"]) == EXIT_USAGE
    assert main(["--version"]) == EXIT_OK


def test_cli_validate_missing_file_is_a_clean_error(tmp_path, capsys):
    assert main(["validate", str(tmp_path / "nope.yml")]) == EXIT_INVALID
    assert "cannot read" in capsys.readouterr().err


def test_shipped_examples_validate():
    from pathlib import Path

    example = Path(__file__).parent.parent / "examples" / "host.yml"
    assert main(["validate", str(example)]) == EXIT_OK
