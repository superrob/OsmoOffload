#!/bin/sh
# /usr/bin/osmooffload for distro packages (see packaging/arch/PKGBUILD).
# Runs the app from its private virtualenv in /usr/lib/osmooffload.
venv=/usr/lib/osmooffload

# A venv only works with the Python minor version it was built for. After a
# Python upgrade (say 3.13 -> 3.14) the package has to be rebuilt.
if ! "$venv/bin/python" -c 'import osmooffload' 2>/dev/null; then
    msg="Osmo Offload needs to be rebuilt after a Python upgrade. Reinstall the osmooffload package (for example: paru -S --rebuild osmooffload-git)."
    echo "$msg" >&2
    command -v notify-send >/dev/null && notify-send -i osmooffload "Osmo Offload" "$msg"
    exit 1
fi

exec "$venv/bin/python" -m osmooffload "$@"
