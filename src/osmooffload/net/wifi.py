"""WiFi control for joining the camera's WPA2 AP and restoring afterwards.

The implementation is picked per platform at import time; callers only use
the functions re-exported here:

    network_visible, ensure_profile, connect, disconnect, interface_status,
    current_profile, is_associated, rejoin_sync, wait_for_ip

Windows drives netsh/wlanapi/ipconfig (``_wifi_windows``). Linux drives
NetworkManager through nmcli (``_wifi_linux``) and keeps the camera link off
the default route so the PC keeps its internet.
"""

from __future__ import annotations

import sys

if sys.platform.startswith("linux"):
    from ._wifi_linux import (  # noqa: F401
        connect,
        current_profile,
        disconnect,
        ensure_profile,
        interface_status,
        is_associated,
        network_visible,
        rejoin_sync,
        wait_for_ip,
    )
else:
    from ._wifi_windows import (  # noqa: F401
        connect,
        current_profile,
        disconnect,
        ensure_profile,
        interface_status,
        is_associated,
        network_visible,
        rejoin_sync,
        wait_for_ip,
    )

__all__ = [
    "connect",
    "current_profile",
    "disconnect",
    "ensure_profile",
    "interface_status",
    "is_associated",
    "network_visible",
    "rejoin_sync",
    "wait_for_ip",
]
