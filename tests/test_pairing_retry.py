"""Credential reads retry while the camera answers with a bare status byte."""

import asyncio
from types import SimpleNamespace

import pytest

from osmooffload.ble import pairing


class FakeLink:
    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.calls = 0

    async def request_retry(self, build, timeout=3.0, attempts=3):
        self.calls += 1
        return SimpleNamespace(payload=self.payloads.pop(0))


@pytest.fixture(autouse=True)
def fast_sleep(monkeypatch):
    real = asyncio.sleep
    monkeypatch.setattr(pairing.asyncio, "sleep", lambda s: real(0))


def test_retries_bare_status_then_reads_ssid():
    link = FakeLink([b"\xe4", b"\xe4", b"\x00\x10OsmoPocket3-C566"])
    ssid = asyncio.run(pairing._read_string(link, None, "SSID"))
    assert ssid == "OsmoPocket3-C566"
    assert link.calls == 3


def test_gives_up_after_budget():
    link = FakeLink([b"\xe4"] * 5)
    with pytest.raises(ConnectionError):
        asyncio.run(pairing._read_string(link, None, "SSID", budget=0))
    assert link.calls == 1
