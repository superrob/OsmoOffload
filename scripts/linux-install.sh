#!/usr/bin/env bash
# Installs the Osmo Offload AppImage for the current user (no root needed).
#
#   scripts/linux-install.sh OsmoOffload-1.2.0-x86_64.AppImage [--autostart]
#   scripts/linux-install.sh --autostart      # turn on start-on-login for an installed copy
#   scripts/linux-install.sh --no-autostart   # turn it off
#   scripts/linux-install.sh --uninstall
#
# Puts the AppImage at ~/.local/bin/OsmoOffload.AppImage, adds an app menu entry
# and icon, and with --autostart a ~/.config/autostart entry (the Linux
# equivalent of the Windows installer's "Start with Windows" option).
set -euo pipefail

bin_dir="${XDG_BIN_HOME:-$HOME/.local/bin}"
data_dir="${XDG_DATA_HOME:-$HOME/.local/share}"
config_dir="${XDG_CONFIG_HOME:-$HOME/.config}"
target="$bin_dir/OsmoOffload.AppImage"
menu_entry="$data_dir/applications/osmooffload.desktop"
icon="$data_dir/icons/hicolor/64x64/apps/osmooffload.png"
autostart_entry="$config_dir/autostart/osmooffload.desktop"

appimage="" autostart="" uninstall=0
for arg in "$@"; do
    case "$arg" in
        --autostart) autostart=1 ;;
        --no-autostart) autostart=0 ;;
        --uninstall) uninstall=1 ;;
        -h|--help) sed -n '2,11p' "$0"; exit 0 ;;
        -*) echo "unknown option: $arg" >&2; exit 2 ;;
        *) appimage="$arg" ;;
    esac
done

desktop_entry() {  # $1 = extra lines
    cat <<EOF
[Desktop Entry]
Type=Application
Name=Osmo Offload
GenericName=Camera Offload
Comment=Wireless media offload from DJI Osmo cameras
Exec="$target"
Icon=osmooffload
Terminal=false
Categories=Utility;Photography;AudioVideo;
Keywords=DJI;Osmo;camera;offload;
StartupWMClass=OsmoOffload
$1
EOF
}

refresh_menu() {
    command -v update-desktop-database >/dev/null && update-desktop-database -q "$data_dir/applications" || true
    command -v gtk-update-icon-cache >/dev/null && gtk-update-icon-cache -q -t "$data_dir/icons/hicolor" || true
}

if [ "$uninstall" = 1 ]; then
    rm -f "$target" "$menu_entry" "$icon" "$autostart_entry"
    refresh_menu
    echo "Removed Osmo Offload. Your settings and transfer history were kept."
    exit 0
fi

if [ -n "$appimage" ]; then
    [ -f "$appimage" ] || { echo "not found: $appimage" >&2; exit 1; }
    mkdir -p "$bin_dir" "$(dirname "$menu_entry")" "$(dirname "$icon")"
    install -m 755 "$appimage" "$target"
    # pull the icon out of the AppImage without needing FUSE
    tmp="$(mktemp -d)"
    if (cd "$tmp" && "$target" --appimage-extract osmooffload.png >/dev/null 2>&1) \
            && [ -f "$tmp/squashfs-root/osmooffload.png" ]; then
        install -m 644 "$tmp/squashfs-root/osmooffload.png" "$icon"
    fi
    rm -rf "$tmp"
    desktop_entry "" > "$menu_entry"
    refresh_menu
    echo "Installed $target and added Osmo Offload to the app menu."
elif [ ! -x "$target" ]; then
    echo "Osmo Offload is not installed yet. Pass the .AppImage file first." >&2
    exit 1
fi

if [ "$autostart" = 1 ]; then
    mkdir -p "$(dirname "$autostart_entry")"
    desktop_entry "X-GNOME-Autostart-enabled=true" > "$autostart_entry"
    echo "Start on login: on ($autostart_entry)"
elif [ "$autostart" = 0 ]; then
    rm -f "$autostart_entry"
    echo "Start on login: off"
fi

case ":$PATH:" in
    *":$bin_dir:"*) ;;
    *) echo "Note: $bin_dir is not on PATH; the app menu entry still works." ;;
esac
