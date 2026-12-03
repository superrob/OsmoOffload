"""Linux NetworkManager WiFi backend, with nmcli faked out."""

import asyncio

import pytest

from osmooffload.net import _wifi_linux as wl

DEVICES = "lo:loopback:connected (externally):lo\nwlp2s0:wifi:connected:Home\\:Net\neth0:ethernet:connected:Wired\n"
WIFI_LIST = "no:Neighbour:40:2412 MHz:54 Mbit/s\nyes:Home\\:Net:72:5180 MHz:866 Mbit/s\n"


class FakeNmcli:
    def __init__(self, profiles=("Home:Net", "Wired")):
        self.calls: list[tuple[str, ...]] = []
        self.profiles = list(profiles)
        self.devices = DEVICES
        self.wifi_list = WIFI_LIST
        self.scan_ssids = ["Neighbour", "OsmoPocket4-1A2B"]
        self.up_rc = 0
        self.ip4 = "IP4.ADDRESS[1]:10.0.0.5/24\nIP4.ADDRESS[1]:192.168.2.23/24\n"

    async def __call__(self, *args):
        assert args[0] == "nmcli"
        a = args[1:]
        self.calls.append(a)
        if a[-2:] == ("device", "status"):
            return 0, self.devices
        if a[:3] == ("-t", "-f", "NAME"):
            return 0, "".join(p.replace(":", "\\:") + "\n" for p in self.profiles)
        if a[:4] == ("-t", "-f", "SSID", "device"):
            return 0, "".join(s + "\n" for s in self.scan_ssids)
        if "ACTIVE,SSID,SIGNAL,FREQ,RATE" in a:
            return 0, self.wifi_list
        if a[:3] == ("device", "wifi", "rescan"):
            return 0, ""
        if a[:2] == ("connection", "add"):
            self.profiles.append(a[a.index("con-name") + 1])
            return 0, "Connection successfully added."
        if a[:2] == ("connection", "modify"):
            return 0, ""
        if "up" in a:
            return self.up_rc, "" if self.up_rc == 0 else "Error: timeout"
        if a[:2] == ("connection", "down"):
            return 0, ""
        if "IP4.ADDRESS" in a:
            return 0, self.ip4
        raise AssertionError(f"unexpected nmcli call {a}")


@pytest.fixture
def nm(monkeypatch):
    fake = FakeNmcli()
    monkeypatch.setattr(wl, "_run", fake)
    monkeypatch.setattr(wl, "_last_scan", 0.0)
    monkeypatch.setattr(wl, "_scan_task", None)
    return fake


def run(coro):
    return asyncio.run(coro)


def test_split_terse_unescapes():
    assert wl._split_terse("a\\:b:c\\\\d:") == ["a:b", "c\\d", ""]


def test_status_and_current_profile(nm):
    st = run(wl.interface_status())
    assert st["name"] == "wlp2s0"
    assert st["ssid"] == "Home:Net"
    assert st["signal"] == "72%"
    assert run(wl.current_profile()) == "Home:Net"
    assert run(wl.is_associated("home:net"))
    assert not run(wl.is_associated("OsmoPocket4-1A2B"))


def test_no_wifi_device(nm):
    nm.devices = "eth0:ethernet:connected:Wired\n"
    assert run(wl.interface_status()) == {}
    assert run(wl.current_profile()) is None


def test_network_visible_requests_scan(nm):
    async def go():
        v = await wl.network_visible("osmopocket4-1a2b")
        await wl._scan_task
        return v
    assert run(go())
    assert ("device", "wifi", "rescan") in nm.calls
    assert not run(wl.network_visible("Missing"))


def test_ensure_profile_is_never_default(nm):
    run(wl.ensure_profile("OsmoPocket4-1A2B", "s3cret:pw"))
    add = next(c for c in nm.calls if c[:2] == ("connection", "add"))
    kv = dict(zip(add[6::2], add[7::2]))
    assert add[add.index("con-name") + 1] == "OsmoOffload OsmoPocket4-1A2B"
    assert kv["802-11-wireless.ssid"] == "OsmoPocket4-1A2B"
    assert kv["802-11-wireless-security.psk"] == "s3cret:pw"
    assert kv["ipv4.never-default"] == "yes"
    assert kv["ipv4.ignore-auto-dns"] == "yes"
    assert kv["ipv6.method"] == "disabled"
    assert kv["connection.autoconnect"] == "no"
    # second call updates the same profile instead of adding another
    run(wl.ensure_profile("OsmoPocket4-1A2B", "newpw"))
    assert sum(c[:2] == ("connection", "add") for c in nm.calls) == 1
    mod = next(c for c in nm.calls if c[:2] == ("connection", "modify"))
    assert mod[2:4] == ("id", "OsmoOffload OsmoPocket4-1A2B")


def test_connect_uses_our_profile_then_restores_by_name(nm):
    nm.profiles.append("OsmoOffload OsmoPocket4-1A2B")
    run(wl.connect("OsmoPocket4-1A2B", timeout=30))
    up = [c for c in nm.calls if "up" in c][-1]
    assert up == ("--wait", "30", "connection", "up", "id", "OsmoOffload OsmoPocket4-1A2B")
    run(wl.connect("Home:Net", timeout=20))
    up = [c for c in nm.calls if "up" in c][-1]
    assert up[-1] == "Home:Net"


def test_connect_errors(nm):
    nm.up_rc = 3
    with pytest.raises(TimeoutError):
        run(wl.connect("X", timeout=5))
    nm.up_rc = 4
    with pytest.raises(RuntimeError):
        run(wl.connect("X", timeout=5))


def test_disconnect_downs_active_profile(nm):
    run(wl.disconnect())
    assert ("connection", "down", "id", "Home:Net") in nm.calls


def test_wait_for_ip(nm):
    assert run(wl.wait_for_ip("192.168.2.", timeout=2)) == "192.168.2.23"
    nm.ip4 = "IP4.ADDRESS[1]:10.0.0.5/24\n"
    with pytest.raises(TimeoutError):
        run(wl.wait_for_ip("192.168.2.", timeout=0.1))


def test_missing_nmcli_is_runtime_error(monkeypatch):
    monkeypatch.setattr(wl, "_ENV", {"PATH": "/nonexistent"})
    with pytest.raises(RuntimeError, match="NetworkManager"):
        run(wl._run("nmcli", "--version"))


def test_rejoin_sync(monkeypatch):
    calls = []
    results = iter([(4, "Error"), (0, "ok")])

    def fake(*args, timeout):
        calls.append(args)
        return next(results)

    monkeypatch.setattr(wl, "_nmcli_sync", fake)
    monkeypatch.setattr(wl.time, "sleep", lambda s: None)
    assert wl.rejoin_sync("Cam", timeout=30)
    assert calls[0][-1] == "OsmoOffload Cam"


def test_dispatcher_picks_linux():
    import sys
    from osmooffload.net import wifi
    if sys.platform.startswith("linux"):
        assert wifi.connect is wl.connect
