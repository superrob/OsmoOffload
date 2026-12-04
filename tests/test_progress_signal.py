"""The transfer progress signal must carry byte counts past 2 GiB intact."""

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QCoreApplication  # noqa: E402

from osmooffload.ui.controller import CameraController as Controller  # noqa: E402


def test_file_progress_carries_large_byte_counts():
    app = QCoreApplication.instance() or QCoreApplication([])  # noqa: F841
    mo = Controller.staticMetaObject
    idx = next(i for i in range(mo.methodCount())
               if bytes(mo.method(i).name()) == b"file_progress")
    types = [bytes(t).decode() for t in mo.method(idx).parameterTypes()]
    # done and total: anything but a 32-bit int
    assert types[1] != "int" and types[2] != "int", types
