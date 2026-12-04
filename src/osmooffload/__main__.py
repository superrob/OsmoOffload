"""Command line entry point: ``python -m osmooffload`` and the ``osmooffload`` script."""

from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="osmooffload")
    ap.add_argument("--mock", action="store_true", help="demo data, no camera I/O")
    ap.add_argument("--screenshot", help="save a PNG of the window and exit (diagnostics)")
    args = ap.parse_args(argv)
    if not getattr(sys, "frozen", False):
        # Qt names the X11 window class after argv[0]; under ``python -m`` that is
        # __main__.py. Match the packaged builds so StartupWMClass works.
        sys.argv[0] = "OsmoOffload"

    from .ui.app import run_app  # PySide6 is only needed past argument parsing

    return run_app(mock=args.mock, screenshot=args.screenshot)


if __name__ == "__main__":
    raise SystemExit(main())
