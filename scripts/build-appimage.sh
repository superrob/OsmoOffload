#!/usr/bin/env bash
# Builds dist/OsmoOffload-<version>-<arch>.AppImage.
# Usage:  scripts/build-appimage.sh [version]
# Needs:  python with the project + pyinstaller installed (pip install -e .[dev] pyinstaller),
#         curl. appimagetool is downloaded to build/ if it is not on PATH.
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$root"

version="${1:-$(sed -n 's/^__version__ = "\(.*\)"/\1/p' src/osmooffload/__init__.py)}"
arch="$(uname -m)"
echo "Building Osmo Offload v$version ($arch)"

python="${PYTHON:-python3}"
"$python" -m PyInstaller --noconfirm --clean --onedir --windowed \
    --name OsmoOffload --paths src gui_entry.py

appdir="build/AppDir"
rm -rf "$appdir"
mkdir -p "$appdir/usr/lib" "$appdir/usr/share/applications" \
         "$appdir/usr/share/icons/hicolor/64x64/apps"
cp -a dist/OsmoOffload "$appdir/usr/lib/OsmoOffload"
install -m 755 packaging/linux/AppRun "$appdir/AppRun"
install -m 644 packaging/linux/osmooffload.desktop "$appdir/usr/share/applications/osmooffload.desktop"
install -m 644 assets/icon.png "$appdir/usr/share/icons/hicolor/64x64/apps/osmooffload.png"
# appimagetool wants the .desktop file and icon at the AppDir root too
cp "$appdir/usr/share/applications/osmooffload.desktop" "$appdir/"
cp assets/icon.png "$appdir/osmooffload.png"
ln -sf osmooffload.png "$appdir/.DirIcon"

if [ "${SKIP_APPIMAGETOOL:-}" = "1" ]; then
    echo "AppDir ready at $appdir (appimagetool skipped)"
    exit 0
fi

tool="$(command -v appimagetool || true)"
if [ -z "$tool" ]; then
    tool="build/appimagetool-$arch.AppImage"
    if [ ! -x "$tool" ]; then
        curl -fsSL -o "$tool" \
            "https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-$arch.AppImage"
        chmod +x "$tool"
    fi
fi

out="dist/OsmoOffload-$version-$arch.AppImage"
# extract-and-run: works without FUSE (CI runners, containers)
APPIMAGE_EXTRACT_AND_RUN=1 ARCH="$arch" "$tool" --no-appstream "$appdir" "$out"
echo "Done: $out ($(du -h "$out" | cut -f1))"
