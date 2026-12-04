"""Paged media list (Osmo Pocket 3): query bytes, chunk reassembly, paging."""

import struct

from osmooffload.camera import manifest as mf
from osmooffload.camera import session as sess
from osmooffload.duml import DumlFrame


def _chunk_frame(ctr: int, idx: int, data: bytes) -> bytes:
    pl = bytes([0x4A, 0x01]) + struct.pack("<H", 10 + len(data)) + bytes([ctr, 0])
    pl += struct.pack("<I", idx) + data
    return DumlFrame(sender=0x01, receiver=0x02, msg_id=idx, flags=0,
                     cmd_set=0x00, cmd_id=0x27, payload=pl).encode()


def test_list_cmd_default_is_unchanged():
    assert sess.list_cmd(1, 1) == bytes.fromhex(
        "4a002a10010000000000010000002d000d0100ffffffffffffffff000100000000000000000000000000"
    )


def test_list_cmd_start_and_count():
    p = sess.list_cmd(7, 46, 10)
    assert p[4] == 7
    assert struct.unpack_from("<I", p, 10)[0] == 46
    assert struct.unpack_from("<H", p, 14)[0] == 10
    assert len(p) == len(sess.LIST_BASE)


def test_list_close_cmd():
    assert sess.list_close_cmd(5) == bytes.fromhex("4a040e1005000000000001000000")


def test_reassemble_indexed_orders_and_dedupes():
    raw = (_chunk_frame(3, 1, b"BB") + _chunk_frame(3, 0, b"AA")
           + _chunk_frame(3, 1, b"BB") + _chunk_frame(4, 0, b"XX"))
    buf, complete = mf.reassemble_indexed(raw, 3)
    assert buf == b"AABB"
    assert complete


def test_reassemble_indexed_reports_gap():
    raw = _chunk_frame(3, 0, b"AA") + _chunk_frame(3, 2, b"CC")
    buf, complete = mf.reassemble_indexed(raw, 3)
    assert buf == b"AACC"
    assert not complete
    assert mf.reassemble_indexed(raw, 9) == (b"", False)


def _rec(n: int) -> mf.MediaRecord:
    base = f"DJI_0{n:03d}"
    return mf.MediaRecord(folder="DJI_001", name=base + ".MP4",
                          media_path=f"DCIM/DJI_001/{base}", thumb_path=None,
                          handle=n, size=n)


# A list ending at a short page.
ANSWERED = _chunk_frame(1, 0, b"\x00")  # any 0x00/0x27 frame counts as answered


def _fake_dl(pages):
    """CameraDatalink whose _list_page replays `pages` in order."""
    dl = sess.CameraDatalink.__new__(sess.CameraDatalink)
    dl.model_id = 0x20
    import threading
    dl._io_lock = threading.RLock()
    calls = []
    it = iter(pages)

    def fake(start, count):
        calls.append(start)
        return next(it)

    dl._list_page = fake
    return dl, calls


def test_paging_overlaps_and_stops_at_short_page():
    p1 = [_rec(n) for n in range(100, 55, -1)]  # 45 files
    p2 = [_rec(n) for n in range(70, 25, -1)]  # overlaps p1
    p3 = [_rec(n) for n in range(30, 10, -1)]  # 20 < 45: the end
    dl, calls = _fake_dl([
        (p1, 45, True, ANSWERED), (p2, 45, True, ANSWERED), (p3, 20, True, ANSWERED),
    ])
    recs, _raw = dl.query_newest_page()  # routed to paging for the Pocket 3
    assert calls == [1, 46, 91]
    assert len(recs) == 90
    assert {r.storage for r in recs} == {0}


def test_paging_retries_incomplete_page_and_keeps_best():
    full = [_rec(n) for n in range(45)]
    dl, calls = _fake_dl([
        (full[:40], 45, False, ANSWERED),
        (full, 45, True, ANSWERED),
        ([], 0, True, ANSWERED),  # past the end
    ])
    recs, _ = dl.query_all_pages()
    assert calls == [1, 1, 46]
    assert len(recs) == 45


def test_paging_stops_when_unanswered():
    dl, calls = _fake_dl([([], 0, False, b"")])
    recs, raw = dl.query_all_pages()
    assert calls == [1]
    assert recs == [] and raw == b""


def test_other_models_keep_newest_page_path():
    assert 0x20 in sess.PAGED_LIST_MODELS
    for model in (None, 0x15, 0x19):
        assert model not in sess.PAGED_LIST_MODELS


def test_large_size_from_u64_field():
    # tail of a Pocket 3 record for a 4 667 225 670 B clip (u32 slot reads 0)
    tail = bytes.fromhex("8a01b30200 00b34200001201001446363016010000001300")
    assert mf._large_size(tail, 0, len(tail)) == 4667225670
    # an under-4 GiB value in that slot is not trusted
    small = bytes.fromhex("1201001400000010000000001300")
    assert mf._large_size(small, 0, len(small)) is None
    assert mf._large_size(b"\x12\x01\x00\x13\x00", 0, 5) is None
