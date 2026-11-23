from __future__ import annotations

import gzip
import hashlib
import json
import shutil
from pathlib import Path

import pytest
import yaml

from dark_instux import builder
from dark_instux import manifest as mf
from dark_instux.config import KeyInfo, loads_host
from dark_instux.config.edit import set_disk_text
from dark_instux.config.template import HOST_TEMPLATE, storage_profile, storage_profiles
from dark_instux.errors import ConfigError, DarkInstuxError
from dark_instux.media import guard
from dark_instux.media.container import Engine
from dark_instux.media.layout import KeyLayout
from dark_instux.media.live import LiveFiles, customize
from dark_instux.runner import CommandError, FakeRunner, Result

# ----------------------------------------------------------------- fake tools


def fake_ssh_keygen(argv):
    """Enough of ssh-keygen: keygen, sign (sha256 as 'signature'), verify, fingerprint."""
    if "-t" in argv:
        key = Path(argv[argv.index("-f") + 1])
        key.write_text("PRIVATE")
        key.with_name(key.name + ".pub").write_text("ssh-ed25519 AAAAfake dark-instux\n")
        return ""
    if "-l" in argv:
        return "256 SHA256:fakefingerprint dark-instux (ED25519)"
    if "sign" in argv:
        f = Path(argv[-1])
        Path(str(f) + ".sig").write_text(hashlib.sha256(f.read_bytes()).hexdigest())
        return ""
    return ""


class FakeHost(FakeRunner):
    def __init__(self, tmp: Path):
        super().__init__()
        self.tmp = tmp
        h = self.handlers
        h[("podman", "image", "inspect")] = '["docker.io/library/debian@sha256:abc"]'
        h[("podman", "create")] = "cid123"
        h[("podman", "export")] = self.export
        h[("podman", "run")] = self.container_run
        h[("gzip",)] = self.gzip
        h[("ssh-keygen",)] = fake_ssh_keygen

    def export(self, argv):
        Path(argv[argv.index("-o") + 1]).write_bytes(b"tar of the rootfs")
        return ""

    def gzip(self, argv):
        src = Path(argv[-1])
        Path(str(src) + ".gz").write_bytes(gzip.compress(src.read_bytes()))
        src.unlink()
        return ""

    def container_run(self, argv):
        out = Path(next(v.split(":")[0] for v in argv if v.endswith(":/out:Z")))
        packages = argv[argv.index("--") + 1 :]
        env = dict(a.split("=", 1) for a in argv if a.startswith("DARK_INSTUX_"))
        packages += env.get("DARK_INSTUX_BIOS_PACKAGES", "").split()
        (out / "repo").mkdir()
        (out / "repo/Packages").write_text("".join(f"Package: {p}\n\n" for p in packages))
        (out / "available-packages.txt").write_text("\n".join([*packages, "bash"]) + "\n")
        (out / "codename").write_text("trixie\n")
        return ""


@pytest.fixture
def build_env(tmp_path, monkeypatch):
    runner = FakeHost(tmp_path)
    monkeypatch.setattr(builder.os, "geteuid", lambda: 0)
    monkeypatch.setattr(builder.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(Engine, "detect", staticmethod(lambda r, preferred=None: Engine(r, "podman")))
    monkeypatch.setattr(builder, "find_bios_grub_install", lambda: "/usr/sbin/grub-install")
    live_dir = tmp_path / "live"
    live_dir.mkdir()
    files = {}
    for name in ("vmlinuz", "initrd.img", "filesystem.squashfs", "shimx64.efi", "grubx64.efi"):
        (live_dir / name).write_bytes(name.encode())
        files[name] = live_dir / name
    live = LiveFiles(
        files["vmlinuz"],
        files["initrd.img"],
        files["filesystem.squashfs"],
        files["shimx64.efi"],
        files["grubx64.efi"],
        None,
    )
    calls = {"live": 0}

    def fake_live(engine, r, workdir, spec):
        calls["live"] += 1
        return live

    monkeypatch.setattr(builder, "build_live", fake_live)
    written = {}

    class FakeBlock:
        def __init__(self, target, r, image_bytes=None):
            written["image_bytes"] = image_bytes

        def __enter__(self):
            return "/dev/loop9"

        def __exit__(self, *a):
            return False

    def fake_write(dev, layout, staging, r, grub_install=None, pmbr_boot_flag=False):
        written.update(dev=dev, layout=layout, staging=staging, grub_install=grub_install, pmbr=pmbr_boot_flag)
        shutil.copytree(staging, tmp_path / "written", dirs_exist_ok=True)

    monkeypatch.setattr(builder, "block_device", FakeBlock)
    monkeypatch.setattr(builder, "write_key", fake_write)
    return runner, written, calls


def test_build_stages_a_verifiable_key(tmp_path, build_env):
    runner, written, _ = build_env
    opts = builder.BuildOptions(
        distro="debian",
        storage="single-lvm",
        image=tmp_path / "key.img",
        packages=["htop", "vim"],
        workdir=tmp_path / "work",
    )
    result = builder.build(opts, runner)
    key = tmp_path / "written"
    payload, config, esp = key / "payload", key / "config", key / "esp"

    m = mf.Manifest.load(payload)
    assert m.distro == "debian" and m.release == "trixie" and m.codename == "trixie"
    assert m.image_ref == "docker.io/library/debian@sha256:abc"
    assert m.packages_requested == ["htop", "vim"] and "linux-image-amd64" in m.packages_baseline
    assert set(m.files) == {"rootfs.tar.gz", "repo/Packages", "live/filesystem.squashfs"}
    assert mf.verify_payload(m, payload) == []
    assert (payload / mf.SIGNATURE).is_file() and "ssh-ed25519" in (payload / mf.ALLOWED_SIGNERS).read_text()
    assert result.fingerprint == "SHA256:fakefingerprint"

    info = KeyInfo.read(config)
    assert info.build_id == m.build_id and "htop" in info.packages and info.family == "debian"
    assert (config / "host.yml").read_text() == HOST_TEMPLATE
    assert (config / "storage.yml").read_text() == storage_profile("single-lvm")
    assert m.storage_source == "profile:single-lvm"
    # The template is valid as long as it stays in check mode: an unedited key can
    # be booted once just to collect the machine's disk inventory (preflight.json).
    assert result.problems_in_host == []

    layout = written["layout"]
    assert m.partitions == {
        "esp": layout.esp_partuuid,
        "config": layout.config_partuuid,
        "payload": layout.payload_partuuid,
    }
    cfg = (esp / "EFI/debian/grub.cfg").read_text()
    assert cfg == (esp / "EFI/BOOT/grub.cfg").read_text() and layout.payload_partuuid in cfg
    assert (esp / "EFI/BOOT/BOOTX64.EFI").read_bytes() == b"shimx64.efi"
    assert written["image_bytes"] == layout.image_bytes()
    # Legacy BIOS: both boot loader sets on the key, BIOS GRUB installed on the key itself.
    assert m.packages_uefi == ["grub-efi-amd64", "grub-efi-amd64-signed", "shim-signed"]
    assert m.packages_bios == ["grub-pc"] and m.boot_modes == ["uefi", "bios"]
    assert "grub-pc" in info.packages and "grub-efi-amd64" not in m.packages_baseline
    assert layout.bios and written["grub_install"] == "/usr/sbin/grub-install"
    assert (esp / "boot/grub2/grub.cfg").read_text() == cfg


def test_build_reuses_cached_stages(tmp_path, build_env):
    runner, _, calls = build_env
    opts = builder.BuildOptions(
        distro="debian", storage="single-ext4", image=tmp_path / "k.img", workdir=tmp_path / "work"
    )
    builder.build(opts, runner)
    runner.calls.clear()
    builder.build(opts, runner)
    assert not any(c[:2] == ["podman", "run"] for c in runner.calls)  # repository cached
    assert not any(c[:2] == ["podman", "export"] for c in runner.calls)  # rootfs cached
    opts.packages = ["htop"]
    builder.build(opts, runner)
    assert any(c[:2] == ["podman", "run"] for c in runner.calls)  # new package list: resolved again


def test_build_refuses_missing_packages(tmp_path, build_env, monkeypatch):
    runner, _, _ = build_env

    def resolve_without_packages(argv):
        FakeHost.container_run(runner, argv)
        out = Path(next(v.split(":")[0] for v in argv if v.endswith(":/out:Z")))
        (out / "available-packages.txt").write_text("bash\n")
        return ""

    runner.handlers[("podman", "run")] = resolve_without_packages
    opts = builder.BuildOptions(
        distro="debian", storage="single-ext4", image=tmp_path / "k.img", workdir=tmp_path / "work"
    )
    with pytest.raises(DarkInstuxError, match="the repository lacks"):
        builder.build(opts, runner)


def test_build_preflight(monkeypatch, tmp_path):
    monkeypatch.setattr(builder.os, "geteuid", lambda: 1000)
    with pytest.raises(DarkInstuxError, match="needs root"):
        builder.build(builder.BuildOptions(distro="debian", storage="single-ext4", image=tmp_path / "x"))


def test_package_helpers(tmp_path):
    f = tmp_path / "pkgs.txt"
    f.write_text("# tools\nhtop vim\n\nnginx  # web\n")
    assert builder.read_package_list(f) == ["htop", "vim", "nginx"]
    builder.check_packages(["libc6", "g++", "python3.12"])
    with pytest.raises(DarkInstuxError, match="invalid package"):
        builder.check_packages(["ok", "rm -rf"])
    with pytest.raises(DarkInstuxError, match="no such file or stock profile"):
        builder.load_storage_text("nope")


def test_device_guard():
    def lsblk(rm, tran, mounts=None, size=32_000_000_000, kind="disk"):
        dev = {
            "path": "/dev/sdz",
            "type": kind,
            "size": size,
            "model": "Key",
            "tran": tran,
            "rm": rm,
            "mountpoints": [None],
            "children": [{"path": "/dev/sdz1", "mountpoints": mounts or [None]}],
        }
        return FakeRunner(handlers={("lsblk",): json.dumps({"blockdevices": [dev]})})

    assert guard.check_device("/dev/sdz", lsblk(True, "usb")).describe().startswith("/dev/sdz, Key")
    with pytest.raises(guard.DeviceRefused, match="not a removable"):
        guard.check_device("/dev/sdz", lsblk(False, "nvme"))
    guard.check_device("/dev/sdz", lsblk(False, "nvme"), allow_fixed=True)
    with pytest.raises(guard.DeviceRefused, match="holds the running system"):
        guard.check_device("/dev/sdz", lsblk(True, "usb", ["/"]))
    with pytest.raises(guard.DeviceRefused, match="too small"):
        guard.check_device("/dev/sdz", lsblk(True, "usb"), needed_bytes=64_000_000_000)
    with pytest.raises(guard.DeviceRefused, match="not a whole disk"):
        guard.check_device("/dev/sdz", lsblk(True, "usb", kind="part"))


def test_manifest_signature_round_trip(tmp_path):
    runner = FakeRunner(handlers={("ssh-keygen",): fake_ssh_keygen})
    payload = tmp_path / "p"
    (payload / "dark-instux").mkdir(parents=True)
    (payload / "repo").mkdir()
    (payload / "repo/x").write_text("x")
    m = mf.Manifest("b", "now", "0.1", "debian", "debian", "trixie", "trixie", "i", "i@sha256:1")
    m.files = mf.checksum_payload(payload)
    (payload / mf.MANIFEST).write_text(m.to_json())
    key = mf.generate_signing_key(tmp_path / "keys", runner)
    mf.sign(payload, key, runner)
    verify = [c for c in runner.calls if "verify" in c]
    assert not verify
    assert mf.verify(payload, runner).build_id == "b"
    call = runner.calls[-1]
    assert call[:3] == ["ssh-keygen", "-Y", "verify"] and "-n" in call
    runner.handlers[("ssh-keygen", "-Y", "verify")] = 255
    with pytest.raises(mf.ManifestError, match="does not verify"):
        mf.verify(payload, runner)


def test_live_customize(tmp_path):
    customize(tmp_path)
    unit = tmp_path / "etc/systemd/system/multi-user.target.wants/dark-instux-install.service"
    assert unit.is_symlink()
    assert (tmp_path / "usr/local/sbin/dark-instux").stat().st_mode & 0o111
    assert (tmp_path / "etc/systemd/system/getty@tty1.service").readlink() == Path("/dev/null")
    # The installer checks /proc/cmdline itself; the systemd condition proved unreliable.
    assert "Condition" not in (tmp_path / "etc/systemd/system/dark-instux-install.service").read_text()
    assert "NAutoVTs=0" in (tmp_path / "etc/systemd/logind.conf.d/dark-instux.conf").read_text()


# ----------------------------------------------------------------- config extras


def test_template_is_safe_by_default():
    host = loads_host(HOST_TEMPLATE)
    assert host.mode == "check" and host.admin.password_locked and host.admin.sudo_nopasswd
    with pytest.raises(ConfigError, match="CHANGEME placeholders"):
        loads_host(HOST_TEMPLATE.replace("mode: check ", "mode: install"))


def test_locked_password_rules():
    base = HOST_TEMPLATE.replace("CHANGEME", "x")
    with pytest.raises(ConfigError, match="sudo needs sudo_nopasswd"):
        loads_host(base.replace("sudo_nopasswd: true", "sudo_nopasswd: false"))
    no_keys = base.replace(
        "ssh_authorized_keys:\n    - ssh-ed25519 AAAA-x admin@example.com\n", "ssh_authorized_keys: []\n"
    )
    with pytest.raises(ConfigError, match="nobody can log in"):
        loads_host(no_keys)


def test_stock_profiles_have_esp_and_root():
    for name in storage_profiles():
        recipe = yaml.safe_load(storage_profile(name))
        mounts = {fs.get("mount"): fs["type"] for fs in recipe["file_systems"]}
        assert mounts["/boot/efi"] == "fat32" and "/" in mounts, name


def test_stock_profiles_pass_py_part_recipe_when_available():
    loader = pytest.importorskip("py_part_recipe.recipe_loader")
    from dark_instux.config import substitute_devices

    for name in storage_profiles():
        recipe = yaml.safe_load(storage_profile(name))
        mapping = {"os-disk": "/dev/sda", "disk-a": "/dev/sda", "disk-b": "/dev/sdb"}
        loader.loads_recipe(yaml.safe_dump(substitute_devices(recipe, mapping)))


def test_validate_against_key_info(config_dir):
    from dark_instux.config import validate_config

    KeyInfo("b", "debian", "debian", "trixie", packages=frozenset({"bash"})).write(config_dir)
    with pytest.raises(ConfigError) as info:
        validate_config(config_dir / "host.yml")
    assert "'htop' is not in this key's repository" in str(info.value)
    text = (config_dir / "host.yml").read_text().replace("extra: [htop]", "extra: []")
    text = text.replace(
        'url: "https://repo.corp.example/el9"}', 'url: "https://r.example/d", key: "https://r.example/k.asc"}'
    )
    (config_dir / "host.yml").write_text(text)
    with pytest.raises(ConfigError, match="apt needs the key as a file"):
        validate_config(config_dir / "host.yml")


# ----------------------------------------------------------------- set-disk --write


HOST_SNIPPET = """\
schema: 1
storage:
  recipe: storage.yml   # the recipe
  disks:
    # first bay
    slot-1-disk-1: {serial: '^OLD$'}
    slot-1-disk-2: {serial: '^KEEP$'}

admin:
  name: ops
"""


def test_set_disk_replaces_and_keeps_comments():
    out = set_disk_text(HOST_SNIPPET, "slot-1-disk-1", "serial", "^NEW\\.1$")
    assert "    # first bay\n    slot-1-disk-1: {serial: '^NEW\\.1$'}\n" in out
    assert "^KEEP$" in out and "# the recipe" in out and "^OLD$" not in out
    assert yaml.safe_load(out)["storage"]["disks"]["slot-1-disk-1"] == {"serial": "^NEW\\.1$"}


def test_set_disk_appends_new_alias_inside_the_block():
    out = set_disk_text(HOST_SNIPPET, "slot-2-disk-1", "wwn", "^0x5000$")
    data = yaml.safe_load(out)
    assert data["storage"]["disks"]["slot-2-disk-1"] == {"wwn": "^0x5000$"}
    assert data["admin"] == {"name": "ops"}
    assert out.index("slot-2-disk-1") < out.index("admin:")


def test_set_disk_on_the_template_and_quotes():
    out = set_disk_text(HOST_TEMPLATE, "os-disk", "serial", "^IT'S$")
    assert loads_host(out).storage.disks["os-disk"].raw == {"serial": "^IT'S$"}


def test_set_disk_errors():
    with pytest.raises(DarkInstuxError, match="no top-level 'storage:'"):
        set_disk_text("schema: 1\n", "a", "serial", "^x$")
    with pytest.raises(DarkInstuxError, match="invalid alias"):
        set_disk_text(HOST_SNIPPET, "bad alias", "serial", "^x$")
    with pytest.raises(DarkInstuxError, match="block-style"):
        set_disk_text("storage:\n  disks: {a: {serial: x}}\n", "a", "serial", "^x$")


def test_layout_defaults_are_unique():
    a, b = KeyLayout(build_id="1"), KeyLayout(build_id="2")
    assert a.payload_partuuid != b.payload_partuuid and a.config_volid != b.config_volid


def test_container_engine_commands(tmp_path):
    fake = FakeRunner(
        handlers={
            ("podman", "image", "inspect"): '["quay.io/x/other@sha256:1", "docker.io/library/debian@sha256:2"]',
            ("podman", "create"): Result(0, "warning line\nabc123\n"),
        }
    )
    e = Engine(fake, "podman")
    assert e.pull("docker.io/library/debian:trixie") == "docker.io/library/debian@sha256:2"
    e.export("ref@sha256:2", tmp_path / "r.tar")
    assert fake.commands()[-2] == f"podman export -o {tmp_path / 'r.tar'} abc123"
    assert fake.commands()[-1] == "podman rm -f abc123"
    e.run_script("ref", "echo hi", ["a b"], volumes=[(tmp_path, "/out", "Z")])
    assert fake.calls[-1][-5:] == ["ref", "/bin/sh", "-s", "--", "a b"]
    assert f"{tmp_path}:/out:Z" in fake.calls[-1] and "--rm" in fake.calls[-1]


def test_live_fingerprint_tracks_inputs():
    from dark_instux.media.live import live_fingerprint

    assert live_fingerprint("a") == live_fingerprint("a")
    assert live_fingerprint("a") != live_fingerprint("git+https://example/ppr@v2")


def test_unmount_retries_while_busy(monkeypatch):
    from dark_instux.media import writer

    monkeypatch.setattr(writer.time, "sleep", lambda s: None)
    results = iter([32, 32, 0])
    fake = FakeRunner(handlers={("umount",): lambda a: Result(next(results)), ("fuser",): "/mnt: 1234 tracker"})
    writer.unmount(fake, "/mnt/x")
    assert [c[0] for c in fake.calls].count("umount") == 3
    assert any(c[0] == "fuser" for c in fake.calls)

    fake = FakeRunner(handlers={("umount",): 32})
    with pytest.raises(DarkInstuxError, match="another program keeps it busy"):
        writer.unmount(fake, "/mnt/x", attempts=3)


def test_mounted_cleans_up_its_directory(monkeypatch, tmp_path):
    from dark_instux.media import writer

    monkeypatch.setattr(writer.tempfile, "mkdtemp", lambda prefix: str(tmp_path / "m"))
    (tmp_path / "m").mkdir()
    fake = FakeRunner()
    with writer.mounted("/dev/loop0p2", fake) as mnt:
        assert mnt == tmp_path / "m"
    assert not (tmp_path / "m").exists()
    (tmp_path / "m").mkdir()
    with pytest.raises(CommandError), writer.mounted("/dev/x", FakeRunner(handlers={("mount",): 32})):
        pass
    assert not (tmp_path / "m").exists()  # removed even when mount fails


def test_key_partitions_hidden_from_desktop_during_write(tmp_path):
    from dark_instux.media import writer

    layout = KeyLayout(build_id="b9")
    fake = FakeRunner()
    rules_dir = tmp_path / "udev/rules.d"
    (tmp_path / "udev").mkdir()
    with writer.hidden_from_desktop(layout, fake, rules_dir):
        text = (rules_dir / "90-dark-instux-b9.rules").read_text()
        assert text.count('UDISKS_IGNORE}="1"') == 3 and layout.config_partuuid in text
    assert not (rules_dir / "90-dark-instux-b9.rules").exists()
    assert fake.commands() == ["udevadm control --reload-rules"] * 2


def test_image_left_attached_is_released_not_refused(tmp_path):
    from dark_instux.media import writer

    img = tmp_path / "key.img"
    img.write_bytes(b"old")
    state = {"attached": True, "mounted": True}

    def losetup(argv):
        if "--associated" in argv:
            return "/dev/loop0\n" if state["attached"] else ""
        if "--detach" in argv:
            state["attached"] = False
        return "/dev/loop7\n" if "--find" in argv else ""

    def umount(argv):
        state["mounted"] = False
        return ""

    fake = FakeRunner(
        handlers={
            ("losetup",): losetup,
            ("lsblk",): lambda a: "/dev/loop0\n/dev/loop0p3\n" if "/dev/loop0" in a else "/dev/loop7\n",
            ("findmnt",): lambda a: "/dev/loop0p3 /media/me/DINSTUX_PAY\n" if state["mounted"] else "",
            ("umount",): umount,
        }
    )
    with writer.block_device(img, fake, image_bytes=10) as dev:
        assert dev == "/dev/loop7"
    cmds = fake.commands()
    assert "umount /media/me/DINSTUX_PAY" in cmds and "losetup --detach /dev/loop0" in cmds
    assert img.stat().st_size == 10


def test_image_that_cannot_be_released_is_refused(tmp_path):
    from dark_instux.media import writer

    img = tmp_path / "key.img"
    img.write_bytes(b"old")
    fake = FakeRunner(handlers={("losetup", "--noheadings"): "/dev/loop0\n"})
    with pytest.raises(DarkInstuxError, match="cannot be released"), writer.block_device(img, fake, image_bytes=10):
        pass
    assert img.read_bytes() == b"old"  # never truncated while still attached


def test_release_foreign_mounts(monkeypatch):
    from dark_instux.media import writer

    monkeypatch.setattr(writer.time, "sleep", lambda s: None)
    table = "/dev/sdz1 /run/media/me/DINSTUX_ESP\n/dev/sdz2 /media/me/My\\x20Key\n/dev/sdz2 /tmp/dark-instux-mnt-1\n/dev/sda1 /\n"
    fake = FakeRunner(handlers={("findmnt",): table})
    writer.release_foreign_mounts(fake, ["/dev/sdz", "/dev/sdz1", "/dev/sdz2"], keep=["/tmp/dark-instux-mnt-1"])
    umounts = [c for c in fake.commands() if c.startswith("umount")]
    assert umounts == ["umount /run/media/me/DINSTUX_ESP", "umount '/media/me/My Key'"]
    with pytest.raises(DarkInstuxError, match="refusing to touch"):
        writer.release_foreign_mounts(FakeRunner(handlers={("findmnt",): table}), ["/dev/sda1"])


def test_device_guard_accepts_desktop_automounts():
    dev = {
        "path": "/dev/sdz",
        "type": "disk",
        "size": 32_000_000_000,
        "model": "Key",
        "tran": "usb",
        "rm": True,
        "mountpoints": [None],
        "children": [{"path": "/dev/sdz1", "mountpoints": ["/media/me/CONFIG"]}],
    }
    guard.check_device("/dev/sdz", FakeRunner(handlers={("lsblk",): json.dumps({"blockdevices": [dev]})}))
    dev["children"][0]["mountpoints"] = ["/srv/data"]
    with pytest.raises(guard.DeviceRefused, match="mounted on: /srv/data"):
        guard.check_device("/dev/sdz", FakeRunner(handlers={("lsblk",): json.dumps({"blockdevices": [dev]})}))


def test_leftover_dark_instux_mount_is_released_and_removed(tmp_path, monkeypatch):
    from dark_instux.media import writer

    left = tmp_path / "dark-instux-mnt-kel53h6r"
    left.mkdir()
    fake = FakeRunner(handlers={("findmnt",): f"/dev/loop0p2 {left}\n"})
    writer.release_foreign_mounts(fake, ["/dev/loop0", "/dev/loop0p2"])
    assert f"umount {left}" in fake.commands() and not left.exists()


def test_uefi_only_build(tmp_path, build_env):
    runner, written, _ = build_env
    opts = builder.BuildOptions(
        distro="fedora", storage="single-ext4", image=tmp_path / "k.img", workdir=tmp_path / "work", uefi_only=True
    )
    builder.build(opts, runner)
    m = mf.Manifest.load(tmp_path / "written/payload")
    assert m.packages_bios == [] and m.boot_modes == ["uefi"] and m.packages_uefi == ["grub2-efi-x64", "shim-x64"]
    assert not written["layout"].bios and written["grub_install"] is None
    run = next(c for c in runner.calls if c[:2] == ["podman", "run"])
    assert "DARK_INSTUX_BIOS_PACKAGES=" in run


def test_bios_key_needs_grub_for_bios_on_the_workstation(tmp_path, build_env, monkeypatch):
    runner, _, _ = build_env
    monkeypatch.setattr(builder, "find_bios_grub_install", lambda: None)
    opts = builder.BuildOptions(
        distro="debian", storage="single-ext4", image=tmp_path / "k.img", workdir=tmp_path / "w"
    )
    with pytest.raises(DarkInstuxError, match="grub-pc-bin.*--uefi-only"):
        builder.build(opts, runner)


def test_find_bios_grub_install(tmp_path, monkeypatch):
    from dark_instux.media import writer

    assert writer.find_bios_grub_install(tmp_path) is None  # no i386-pc modules
    (tmp_path / "boot.img").write_bytes(b"x")
    monkeypatch.setattr(writer.shutil, "which", lambda n: "/usr/sbin/grub2-install" if n == "grub2-install" else None)
    assert writer.find_bios_grub_install(tmp_path) == "/usr/sbin/grub2-install"


def test_write_key_installs_bios_grub_before_the_read_back(monkeypatch, tmp_path):
    from dark_instux.media import writer

    layout = KeyLayout(build_id="b", payload_mib=100)
    parts = {"esp": "/dev/loop0p1", "config": "/dev/loop0p2", "payload": "/dev/loop0p3"}
    monkeypatch.setattr(writer, "find_partitions", lambda *a, **k: parts)
    monkeypatch.setattr(writer, "copy_tree", lambda *a: None)
    monkeypatch.setattr(writer.mf, "verify_payload", lambda *a: [])
    monkeypatch.setattr(writer.mf, "verify_signature", lambda *a: [])
    monkeypatch.setattr(writer.mf.Manifest, "load", classmethod(lambda cls, p: None))
    monkeypatch.setattr(writer, "UDEV_RULES_DIR", tmp_path / "none/rules.d")
    fake = FakeRunner()
    writer.write_key("/dev/loop0", layout, tmp_path, fake, grub_install="/usr/sbin/grub-install")
    cmds = fake.commands()
    grub = next(i for i, c in enumerate(cmds) if c.startswith("/usr/sbin/grub-install"))
    assert "--target=i386-pc" in cmds[grub] and cmds[grub].endswith("/dev/loop0")
    last_mount = max(i for i, c in enumerate(cmds) if c.startswith("mount -o ro"))
    assert grub < last_mount
    with pytest.raises(DarkInstuxError, match="needs grub-install"):
        writer.write_key("/dev/loop0", layout, tmp_path, FakeRunner())


def test_pmbr_boot_flag(tmp_path):
    from dark_instux.media import writer

    disk = tmp_path / "disk.img"
    mbr = bytearray(1024)
    mbr[446 + 4] = 0xEE  # protective MBR entry
    mbr[510:512] = b"\x55\xaa"
    disk.write_bytes(bytes(mbr))
    writer.set_pmbr_boot_flag(disk)
    data = disk.read_bytes()
    assert data[446] == 0x80 and data[446 + 4] == 0xEE and data[510:512] == b"\x55\xaa"
    assert data[:446] == bytes(446)  # boot code untouched
    plain = tmp_path / "plain.img"
    plain.write_bytes(bytes(1024))
    with pytest.raises(DarkInstuxError, match="no GPT protective MBR"):
        writer.set_pmbr_boot_flag(plain)


def test_config_readme_states_the_boot_modes():
    both = builder._config_readme("Debian", "trixie", "b", "SHA256:x", True)
    assert "boots: UEFI (Secure Boot on or off) and legacy BIOS" in both and "remove the key" in both
    assert "boots: UEFI only" in builder._config_readme("Debian", "trixie", "b", "SHA256:x", False)


def test_build_with_recommends_and_components(tmp_path, build_env):
    runner, _, _ = build_env
    opts = builder.BuildOptions(
        distro="debian",
        storage="single-ext4",
        image=tmp_path / "k.img",
        workdir=tmp_path / "work",
        install_recommends=True,
        apt_components=["main", "contrib", "non-free-firmware"],
    )
    builder.build(opts, runner)
    run = next(c for c in runner.calls if c[:2] == ["podman", "run"])
    assert "DARK_INSTUX_RECOMMENDS=true" in run and "DARK_INSTUX_APT_COMPONENTS=main contrib non-free-firmware" in run
    m = mf.Manifest.load(tmp_path / "written/payload")
    assert m.install_recommends and m.apt_components == ["main", "contrib", "non-free-firmware"]


def test_apt_components_are_checked(tmp_path, build_env):
    runner, _, _ = build_env
    bad = builder.BuildOptions(
        distro="debian", storage="single-ext4", image=tmp_path / "k.img", apt_components=["main;rm"]
    )
    with pytest.raises(DarkInstuxError, match="invalid archive component"):
        builder.build(bad, runner)
    rh = builder.BuildOptions(distro="fedora", storage="single-ext4", image=tmp_path / "k.img", apt_components=["main"])
    with pytest.raises(DarkInstuxError, match="only applies to Debian"):
        builder.build(rh, runner)
