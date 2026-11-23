from __future__ import annotations

import pytest

from dark_instux.media.layout import DONE_MARKER, BootArgs, KeyLayout
from dark_instux.runner import ChrootRunner, CommandError, FakeRunner, Result, Runner


def test_real_runner_captures_and_streams():
    r = Runner()
    assert r.output(["sh", "-c", "echo hi; echo err >&2"]) == "hi"
    assert r.run(["sh", "-c", "echo streamed"]).stdout == "streamed\n"
    assert r.run(["cat"], input="abc", capture=True).stdout == "abc"


def test_real_runner_errors():
    with pytest.raises(CommandError) as info:
        Runner().run(["sh", "-c", "echo boom; exit 3"])
    assert info.value.returncode == 3 and "boom" in str(info.value)
    assert Runner().run(["false"], check=False).returncode == 1
    with pytest.raises(CommandError):
        Runner().run(["/nonexistent/tool"])


def test_chroot_runner_wraps_with_clean_environment():
    fake = FakeRunner()
    ChrootRunner(fake, "/target").run(["apt-get", "update"], env={"X": "1"})
    call = fake.calls[0]
    assert call[:4] == ["chroot", "/target", "/usr/bin/env", "-i"]
    assert "DEBIAN_FRONTEND=noninteractive" in call and "X=1" in call
    assert call[-2:] == ["apt-get", "update"]
    assert fake.chroot_commands() == ["apt-get update"]


def test_fake_runner_handlers():
    fake = FakeRunner(handlers={("a",): "x", ("a", "b"): lambda argv: Result(0, "longest"), ("bad",): 2})
    assert fake.output(["a", "b", "c"]) == "longest"
    assert fake.output(["a"]) == "x"
    with pytest.raises(CommandError):
        fake.run(["bad"])
    assert fake.run(["bad"], check=False).returncode == 2


def test_layout_sfdisk_and_sizes():
    layout = KeyLayout(build_id="b1", payload_mib=1000)
    script = layout.sfdisk_script()
    assert script.startswith("label: gpt\n")
    assert f"uuid={layout.esp_partuuid}" in script and "C12A7328" in script
    assert "size=1000MiB" in script
    assert layout.image_bytes() == (3 + 512 + 128 + 1000) * 1024 * 1024
    lines = KeyLayout(build_id="b").sfdisk_script().splitlines()
    payload_line = next(line for line in lines if "DINSTUX_PAY" in line)
    assert "size=" not in payload_line  # the rest of the device
    # Partition 4 is the 1 MiB BIOS boot partition, first on the disk; 1-3 keep their numbers.
    assert "DINSTUX_BIOS" in lines[-1] and "start=1MiB, size=1MiB" in lines[-1] and "21686148" in lines[-1]
    assert "start=2MiB" in lines[2] and "DINSTUX_ESP" in lines[2]
    assert "DINSTUX_BIOS" not in KeyLayout(build_id="b", bios=False).sfdisk_script()


def test_grub_cfg_has_reinstall_guard_before_any_entry():
    layout = KeyLayout(build_id="b1")
    cfg = layout.grub_cfg()
    guard = cfg.index(DONE_MARKER)
    assert guard < cfg.index("menuentry")
    assert f"--fs-uuid --set=dark_instux_cfg {KeyLayout.fat_uuid(layout.config_volid)}" in cfg
    assert "exit" in cfg[guard : cfg.index("menuentry")]
    assert cfg.count("menuentry") == 2 and "dark_instux.mode=shell" in cfg
    # UEFI returns to the firmware; BIOS asks to remove the key, then restarts.
    efi_branch = cfg.index('if [ "$grub_platform" = "efi" ]')
    assert cfg.index("exit", efi_branch) < cfg.index("Remove the USB key") < cfg.index("reboot")


def test_boot_args_round_trip():
    layout = KeyLayout(build_id="b42")
    args = BootArgs.parse("quiet " + layout.kernel_cmdline())
    assert args == BootArgs("b42", layout.config_partuuid, layout.payload_partuuid, "install")
    assert BootArgs.parse(layout.kernel_cmdline(shell=True)).mode == "shell"
    assert BootArgs.parse("quiet splash") is None


def test_missing_program_with_check_false_is_a_failure_not_a_crash():
    result = Runner().run(["/nonexistent/fuser", "-vm", "/x"], check=False, capture=True)
    assert result.returncode == 127
    with pytest.raises(CommandError):
        Runner().run(["/nonexistent/fuser"])
