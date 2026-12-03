"""Platform helpers: paths, removable-volume discovery on Linux, keep-awake."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from osmooffload import osutil
from osmooffload.core import usb_ingest


def test_native_path_matches_platform():
    if osutil.IS_WINDOWS:
        assert osutil.native_path("D:/DJI-Offload/x") == r"D:\DJI-Offload\x"
    else:
        assert osutil.native_path("/home/me/Videos/x") == "/home/me/Videos/x"


def test_default_base_dir_is_absolute_for_platform():
    if osutil.IS_WINDOWS:
        assert osutil.DEFAULT_BASE_DIR == r"D:\DJI-Offload"
    else:
        assert Path(osutil.DEFAULT_BASE_DIR).is_absolute()
        assert "\\" not in osutil.DEFAULT_BASE_DIR


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="XDG layout")
def test_user_data_dir_follows_xdg(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert osutil.user_data_dir() == tmp_path / "OsmoOffload"
    monkeypatch.delenv("XDG_CONFIG_HOME")
    assert osutil.user_data_dir() == Path.home() / ".config" / "OsmoOffload"


def test_no_window_flags():
    flags = osutil.no_window()
    assert bool(flags) == osutil.IS_WINDOWS


def test_unescape_mount_octal():
    assert usb_ingest._unescape_mount(r"/media/me/DJI\040POCKET") == "/media/me/DJI POCKET"
    assert usb_ingest._unescape_mount(r"/a\134b") == "/a\\b"
    assert usb_ingest._unescape_mount("/plain") == "/plain"


def test_unescape_udev_label():
    assert usb_ingest._unescape_udev(r"OSMO\x20POCKET") == "OSMO POCKET"


def test_linux_candidate_roots(tmp_path, monkeypatch):
    mounts = tmp_path / "mounts"
    mounts.write_text(
        "/dev/nvme0n1p2 / ext4 rw 0 0\n"
        "/dev/nvme0n1p1 /boot/efi vfat rw 0 0\n"
        "/dev/sdb1 /media/me/DJI\\040CARD exfat rw 0 0\n"
        "/dev/sdc1 /run/media/me/SD vfat rw 0 0\n"
        "/dev/sdd1 /srv/usbdisk vfat rw 0 0\n"
        "tmpfs /run tmpfs rw 0 0\n"
    )
    # /srv/usbdisk is not automounted, so only the USB check can accept it
    monkeypatch.setattr(usb_ingest, "_linux_is_removable", lambda dev: dev == "/dev/sdd1")
    roots = usb_ingest._linux_candidate_roots(str(mounts))
    assert roots == ["/media/me/DJI CARD", "/run/media/me/SD", "/srv/usbdisk"]


def test_find_dji_volumes_uses_roots(tmp_path, monkeypatch):
    card = tmp_path / "card"
    (card / "DCIM" / "DJI_001").mkdir(parents=True)
    (card / "MISC").mkdir()
    (card / "DCIM" / "DJI_001" / "DJI_20260101120000_0001_D.MP4").write_bytes(b"x" * 10)
    other = tmp_path / "stick"
    (other / "DCIM").mkdir(parents=True)
    monkeypatch.setattr(usb_ingest, "_removable_roots", lambda: [str(card), str(other)])
    vols = usb_ingest.find_dji_volumes()
    assert len(vols) == 1
    assert vols[0].root == card
    assert [f.name for f in vols[0].files] == ["DJI_20260101120000_0001_D.MP4"]


@pytest.mark.skipif(osutil.IS_WINDOWS, reason="Windows uses SetThreadExecutionState")
def test_keep_awake_holds_one_inhibitor(monkeypatch):
    started = []

    class FakeProc:
        def __init__(self, cmd, **kw):
            started.append(cmd)
            self.alive = True

        def poll(self):
            return None if self.alive else 0

        def terminate(self):
            self.alive = False

        def wait(self, timeout=None):
            return 0

        def kill(self):
            self.alive = False

    monkeypatch.setattr(osutil.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(osutil.subprocess, "Popen", FakeProc)
    osutil.keep_awake(True)
    osutil.keep_awake(True)  # already held: no second process
    assert len(started) == 1
    proc = osutil._inhibitor
    osutil.keep_awake(False)
    assert osutil._inhibitor is None and not proc.alive
    osutil.keep_awake(False)  # releasing twice is harmless


def test_keep_awake_without_tool_is_silent(monkeypatch):
    monkeypatch.setattr(osutil.shutil, "which", lambda name: None)
    osutil.keep_awake(True)
    osutil.keep_awake(False)
