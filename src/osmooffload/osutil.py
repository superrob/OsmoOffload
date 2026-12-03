"""Small OS-specific helpers: keep-awake, opening files, default paths,
radio checks, subprocess flags.

Windows keeps its original behaviour. Linux uses systemd-logind,
xdg-open, NetworkManager/rfkill/BlueZ and the XDG directories. Everything
here swallows errors: none of it is critical to a transfer.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

log = logging.getLogger("osmo.os")

IS_WINDOWS = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"


# ---------------------------------------------------------------- paths

def default_base_dir() -> str:
    """Where footage lands until the user picks a folder."""
    if IS_WINDOWS:
        return r"D:\DJI-Offload"
    return str(Path.home() / "Videos" / "DJI-Offload")


DEFAULT_BASE_DIR = default_base_dir()


def native_path(p: str) -> str:
    """Show a path with the platform's separators (Qt hands back / on Windows)."""
    return p.replace("/", "\\") if IS_WINDOWS else p


def user_data_dir() -> Path:
    """Per-user folder for settings, history and logs of an installed app."""
    if IS_WINDOWS:
        return Path(os.environ.get("APPDATA", Path.home())) / "OsmoOffload"
    if IS_MAC:
        return Path.home() / "Library" / "Application Support" / "OsmoOffload"
    xdg = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(xdg) / "OsmoOffload"


# ---------------------------------------------------------------- subprocess

def no_window() -> dict[str, Any]:
    """Popen/run kwargs that stop a console window flashing up on Windows."""
    if IS_WINDOWS:
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


# ---------------------------------------------------------------- open

def open_path(path: str | os.PathLike[str]) -> None:
    """Open a file or folder with the desktop's default handler. Raises on failure."""
    p = str(path)
    if IS_WINDOWS:
        os.startfile(p)  # type: ignore[attr-defined]
        return
    opener = "open" if IS_MAC else "xdg-open"
    if not shutil.which(opener):
        raise OSError(f"{opener} not found")
    subprocess.Popen(
        [opener, p],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


# ---------------------------------------------------------------- keep awake

_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001

_inhibit_lock = threading.Lock()
_inhibitor: subprocess.Popen | None = None


def keep_awake(on: bool) -> None:
    """Stop the machine sleeping while a transfer runs (on=True), or allow it again."""
    try:
        if IS_WINDOWS:
            import ctypes

            flags = _ES_CONTINUOUS | (_ES_SYSTEM_REQUIRED if on else 0)
            ctypes.windll.kernel32.SetThreadExecutionState(flags)  # type: ignore[attr-defined]
        elif IS_MAC:
            _hold_inhibitor(on, ["caffeinate", "-i", "-w", str(os.getpid())])
        else:
            # systemd-logind inhibitor lock; it lasts as long as the child runs.
            _hold_inhibitor(on, [
                "systemd-inhibit", "--what=sleep:idle", "--who=Osmo Offload",
                "--why=Transferring footage from the camera", "--mode=block",
                "sleep", "infinity",
            ])
    except Exception as e:
        log.debug("keep_awake(%s) failed: %s", on, e)


def _hold_inhibitor(on: bool, cmd: list[str]) -> None:
    global _inhibitor
    with _inhibit_lock:
        running = _inhibitor is not None and _inhibitor.poll() is None
        if on and not running:
            if not shutil.which(cmd[0]):
                log.debug("%s not found, cannot block sleep", cmd[0])
                return
            _inhibitor = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        elif not on and _inhibitor is not None:
            if running:
                _inhibitor.terminate()
                try:
                    _inhibitor.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    _inhibitor.kill()
            _inhibitor = None


if not IS_WINDOWS:
    import atexit

    atexit.register(keep_awake, False)


# ---------------------------------------------------------------- radios

_RADIO_PS = r"""
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name.StartsWith('IAsyncOperation') })[0]
function Await($t, $rt) { $nt = $asTask.MakeGenericMethod($rt).Invoke($null, @($t)); $nt.Wait(-1) | Out-Null; $nt.Result }
[Windows.Devices.Radios.Radio, Windows.System.Devices, ContentType = WindowsRuntime] | Out-Null
$null = Await ([Windows.Devices.Radios.Radio]::RequestAccessAsync()) ([Windows.Devices.Radios.RadioAccessStatus])
$radios = Await ([Windows.Devices.Radios.Radio]::GetRadiosAsync()) ([System.Collections.Generic.IReadOnlyList[Windows.Devices.Radios.Radio]])
foreach ($r in $radios) {
    if ($r.State -ne 'On') { $null = Await ($r.SetStateAsync('On')) ([Windows.Devices.Radios.RadioAccessStatus]) }
}
$radios2 = Await ([Windows.Devices.Radios.Radio]::GetRadiosAsync()) ([System.Collections.Generic.IReadOnlyList[Windows.Devices.Radios.Radio]])
($radios2 | ForEach-Object { "$($_.Kind)=$($_.State)" }) -join ';'
"""

RADIO_SETTINGS_HINT = (
    "Windows quick settings" if IS_WINDOWS
    else "your desktop's network and Bluetooth settings"
)


def radio_states() -> str:
    """Switch WiFi and Bluetooth on where allowed, and report them as
    'WiFi=On;Bluetooth=Off'. Empty string if nothing could be read."""
    try:
        if IS_WINDOWS:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", _RADIO_PS],
                capture_output=True, timeout=30, **no_window(),
            )
            return out.stdout.decode("mbcs", "replace").strip().splitlines()[-1] if out.stdout else ""
        if sys.platform.startswith("linux"):
            return _linux_radio_states()
    except Exception as e:
        log.debug("radio check failed: %s", e)
    return ""


def _run(cmd: list[str], timeout: float = 10) -> str | None:
    """stdout of a command, or None if it is missing or failed."""
    if not shutil.which(cmd[0]):
        return None
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout if out.returncode == 0 else None


def _rfkill(kind: str) -> tuple[bool, bool] | None:
    """(soft_blocked, hard_blocked) for the first rfkill switch of a type
    ('wlan' or 'bluetooth'), or None if there is none."""
    base = Path("/sys/class/rfkill")
    try:
        for dev in sorted(base.iterdir()):
            if (dev / "type").read_text().strip() == kind:
                soft = (dev / "soft").read_text().strip() == "1"
                hard = (dev / "hard").read_text().strip() == "1"
                return soft, hard
    except OSError:
        pass
    return None


def _linux_radio_states() -> str:
    # Switch on. Each step may lack permission or the tool; carry on regardless.
    _run(["nmcli", "radio", "wifi", "on"])
    _run(["rfkill", "unblock", "bluetooth"])
    _run(["bluetoothctl", "power", "on"])

    parts = []

    wifi = None
    nm = _run(["nmcli", "-t", "-f", "WIFI", "radio"])
    if nm is not None and nm.strip():
        wifi = nm.strip().splitlines()[-1] == "enabled"
    rf = _rfkill("wlan")
    if rf and rf[1]:
        parts.append("WiFi=Off (hardware switch)")
    elif wifi is not None:
        parts.append(f"WiFi={'On' if wifi else 'Off'}")
    elif rf is not None:
        parts.append(f"WiFi={'Off' if rf[0] else 'On'}")

    rf = _rfkill("bluetooth")
    show = _run(["bluetoothctl", "show"])
    if rf and rf[1]:
        parts.append("Bluetooth=Off (hardware switch)")
    elif show is not None and "Powered:" in show:
        powered = "Powered: yes" in show
        parts.append(f"Bluetooth={'On' if powered else 'Off'}")
    elif rf is not None:
        parts.append(f"Bluetooth={'Off' if rf[0] else 'On'}")
    elif show is not None or shutil.which("bluetoothctl"):
        parts.append("Bluetooth=No adapter found")

    return ";".join(parts)
