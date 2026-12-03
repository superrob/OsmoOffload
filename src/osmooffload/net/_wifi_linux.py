"""Linux WiFi control via NetworkManager (nmcli): join the camera's WPA2 AP.

Same interface as the Windows backend (see ``wifi.py``). The camera AP has no
internet, so the NetworkManager profile we create for it is pinned off the
default route and off DNS (``ipv4.never-default``, ``ipv4.ignore-auto-dns``,
IPv6 disabled). A PC on Ethernet, or with a second WiFi card, keeps its
internet while the camera is joined. A PC whose only WiFi card carries its
internet still drops off that network while joined, same as on Windows.

The profile is named ``OsmoOffload <ssid>`` so it never overwrites a profile
the user made, is not autoconnected, and is only visible to the current user.
All calls are async (subprocess) so the BLE keepalive keeps beating while we
associate, except ``rejoin_sync`` which is for worker threads.
"""

from __future__ import annotations

import asyncio
import getpass
import logging
import os
import re
import subprocess
import time

log = logging.getLogger("osmo.wifi")

PROFILE_PREFIX = "OsmoOffload "

# nmcli exit code for "timeout expired" (see nmcli(1), EXIT STATUS)
_NMCLI_TIMEOUT = 3

_NMCLI_MISSING = (
    "NetworkManager's nmcli was not found. OsmoOffload needs NetworkManager "
    "to join the camera's WiFi on Linux."
)

_ENV = {**os.environ, "LC_ALL": "C"}  # stable, English nmcli messages


def _profile_name(ssid: str) -> str:
    return PROFILE_PREFIX + ssid


def _profile_settings(ssid: str, password: str) -> list[str]:
    """Properties for the camera profile. never-default is the important one:
    without it the camera's DHCP gateway (which has no internet) could take
    over the default route."""
    try:
        user = getpass.getuser()
    except Exception:
        user = ""
    settings = [
        "connection.autoconnect", "no",
        "802-11-wireless.ssid", ssid,
        "802-11-wireless.mode", "infrastructure",
        # Use the real adapter MAC, as Windows does by default
        "802-11-wireless.cloned-mac-address", "permanent",
        "802-11-wireless-security.key-mgmt", "wpa-psk",
        "802-11-wireless-security.psk", password,
        "ipv4.method", "auto",
        "ipv4.never-default", "yes",
        "ipv4.ignore-auto-routes", "yes",
        "ipv4.ignore-auto-dns", "yes",
        "ipv4.may-fail", "no",
        "ipv6.method", "disabled",
    ]
    if user:
        settings += ["connection.permissions", f"user:{user}"]
    return settings


def _split_terse(line: str) -> list[str]:
    """Split one line of ``nmcli -t`` output. nmcli escapes ':' and '\\' in
    values with a backslash."""
    fields: list[str] = []
    cur: list[str] = []
    i = 0
    while i < len(line):
        c = line[i]
        if c == "\\" and i + 1 < len(line):
            cur.append(line[i + 1])
            i += 2
            continue
        if c == ":":
            fields.append("".join(cur))
            cur = []
        else:
            cur.append(c)
        i += 1
    fields.append("".join(cur))
    return fields


async def _run(*args: str) -> tuple[int, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            env=_ENV,
        )
    except FileNotFoundError:
        raise RuntimeError(_NMCLI_MISSING) from None
    out, _ = await proc.communicate()
    return proc.returncode or 0, out.decode("utf-8", errors="replace")


async def _nmcli(*args: str) -> tuple[int, str]:
    rc, text = await _run("nmcli", *args)
    shown = " ".join("***" if i and args[i - 1].endswith(".psk") else a
                     for i, a in enumerate(args))
    log.debug("nmcli %s -> rc=%s %s", shown, rc, text.strip()[:400])
    return rc, text


async def _wifi_device(iface: str | None = None) -> dict[str, str] | None:
    """The WiFi device to use: ``iface`` if given, else the first connected
    one, else the first one NetworkManager manages."""
    _, text = await _nmcli("-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device", "status")
    devices = []
    for line in text.splitlines():
        f = _split_terse(line)
        if len(f) >= 4 and f[1] == "wifi":
            devices.append({"name": f[0], "state": f[2], "profile": f[3]})
    if iface is not None:
        return next((d for d in devices if d["name"] == iface), None)
    connected = [d for d in devices if d["state"].startswith("connected")]
    usable = [d for d in devices if d["state"] != "unmanaged"]
    return (connected or usable or [None])[0]


async def _profile_exists(name: str) -> bool:
    _, text = await _nmcli("-t", "-f", "NAME", "connection", "show")
    return any(_split_terse(line)[0] == name for line in text.splitlines())


async def _resolve_profile(name: str) -> str:
    """``connect`` gets either a camera SSID (after ``ensure_profile``) or a
    profile name from ``current_profile`` (restoring the previous network)."""
    ours = _profile_name(name)
    return ours if await _profile_exists(ours) else name


async def interface_status(iface: str | None = None) -> dict[str, str]:
    dev = await _wifi_device(iface)
    if dev is None:
        return {}
    st = dict(dev)
    if dev["state"].startswith("connected"):
        _, text = await _nmcli(
            "-t", "-f", "ACTIVE,SSID,SIGNAL,FREQ,RATE",
            "device", "wifi", "list", "ifname", dev["name"], "--rescan", "no",
        )
        for line in text.splitlines():
            f = _split_terse(line)
            if len(f) >= 5 and f[0] == "yes":
                st.update({
                    "ssid": f[1], "signal": f"{f[2]}%", "band": f[3],
                    "receive rate (mbps)": f[4], "transmit rate (mbps)": f[4],
                })
                break
    return st


async def current_profile(iface: str | None = None) -> str | None:
    st = await interface_status(iface)
    if st.get("state", "").lower().startswith("connected"):
        return st.get("profile") or None
    return None


async def is_associated(ssid: str, iface: str | None = None) -> bool:
    st = await interface_status(iface)
    return (
        st.get("state", "").lower().startswith("connected")
        and st.get("ssid", "").lower() == ssid.lower()
    )


_SCAN_MIN_INTERVAL_S = 3.0
_last_scan = 0.0
_scan_task: asyncio.Task | None = None


async def network_visible(ssid: str) -> bool:
    """`device wifi list --rescan no` only reads NetworkManager's cached
    results, so also ask for a fresh scan in the background (like WlanScan on
    Windows). NetworkManager rate-limits scans itself; failures are ignored."""
    global _last_scan, _scan_task
    if time.monotonic() - _last_scan >= _SCAN_MIN_INTERVAL_S and (
        _scan_task is None or _scan_task.done()
    ):
        _last_scan = time.monotonic()
        _scan_task = asyncio.create_task(_nmcli("device", "wifi", "rescan"))
    _, text = await _nmcli("-t", "-f", "SSID", "device", "wifi", "list", "--rescan", "no")
    return any(_split_terse(line)[0].lower() == ssid.lower() for line in text.splitlines())


async def ensure_profile(ssid: str, password: str) -> None:
    name = _profile_name(ssid)
    settings = _profile_settings(ssid, password)
    if await _profile_exists(name):
        rc, out = await _nmcli("connection", "modify", "id", name, *settings)
        what = "modify"
    else:
        rc, out = await _nmcli(
            "connection", "add", "type", "wifi", "con-name", name, *settings,
        )
        what = "add"
    if rc != 0:
        raise RuntimeError(f"nmcli connection {what} failed: {out.strip()}")


async def connect(ssid: str, timeout: float = 25.0, iface: str | None = None) -> dict[str, str]:
    """Activate the camera profile (or a profile name to restore). nmcli waits
    for full activation, DHCP included, up to ``timeout``."""
    name = await _resolve_profile(ssid)
    args = ["--wait", str(max(1, round(timeout))), "connection", "up", "id", name]
    if iface:
        args += ["ifname", iface]
    rc, out = await _nmcli(*args)
    if rc == _NMCLI_TIMEOUT:
        raise TimeoutError(f"association with {ssid} did not complete in {timeout:.0f}s")
    if rc != 0:
        raise RuntimeError(f"nmcli connection up failed: {out.strip()}")
    st = await interface_status(iface)
    log.info(
        "associated: ssid=%s band=%s signal=%s rate=%s",
        st.get("ssid"), st.get("band"), st.get("signal"), st.get("receive rate (mbps)"),
    )
    return st


async def disconnect(iface: str | None = None) -> None:
    """Take down the active WiFi profile. ``nmcli device disconnect`` is not
    used because it stops the device from autoconnecting the user's own
    network afterwards."""
    dev = await _wifi_device(iface)
    if dev and dev["state"].startswith("connected") and dev["profile"]:
        await _nmcli("connection", "down", "id", dev["profile"])


def _nmcli_sync(*args: str, timeout: float) -> tuple[int, str]:
    try:
        p = subprocess.run(
            ["nmcli", *args], capture_output=True, timeout=timeout, check=False, env=_ENV,
        )
    except FileNotFoundError:
        raise RuntimeError(_NMCLI_MISSING) from None
    return p.returncode, (p.stdout + p.stderr).decode("utf-8", "replace")


def rejoin_sync(ssid: str, timeout: float = 30.0) -> bool:
    """Blocking WiFi rejoin for worker threads (mid-transfer AP blip recovery).
    The profile already exists from the initial join."""
    name = _profile_name(ssid)
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        if left <= 1:
            return False
        wait = min(15, int(left))
        try:
            rc, out = _nmcli_sync(
                "--wait", str(wait), "connection", "up", "id", name, timeout=wait + 5,
            )
        except Exception as e:
            log.debug("rejoin connect failed: %s", e)
            return False
        if rc == 0:
            log.info("rejoined %s after AP blip", ssid)
            return True
        log.debug("rejoin attempt failed: rc=%s %s", rc, out.strip()[:200])
        time.sleep(1.5)


async def wait_for_ip(prefix: str = "192.168.2.", timeout: float = 20.0) -> str:
    """Wait for a DHCP address in the camera's subnet on any interface."""
    pattern = re.compile(rf"IP4\.ADDRESS\[\d+\]:({re.escape(prefix)}\d+)/")
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        _, text = await _nmcli("-t", "-f", "IP4.ADDRESS", "device", "show")
        m = pattern.search(text)
        if m:
            return m.group(1)
        await asyncio.sleep(0.8)
    raise TimeoutError(f"no {prefix}x address within {timeout:.0f}s")
