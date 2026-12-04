"""Camera datalink session: registration, playback hold, media list, status.

Blocking (plain sockets) — run it in a worker thread; the BLE keepalive lives
on the asyncio loop. Ported from osmosis CameraSession/DumlSession, minus what
we don't need (GPS, trim, drones).
"""

from __future__ import annotations

import logging
import socket
import struct
import threading
import time
from dataclasses import dataclass, field

from ..duml import commands as blecmd
from ..net.datalink import DatalinkTransport
from . import manifest as mf

log = logging.getLogger("osmo.session")

LIST_BASE = bytes.fromhex(
    "4a002a10010000000000010000002d000d0100ffffffffffffffff000100000000000000000000000000"
)
LIST_TRIGGER = bytes.fromhex("4a040e1001000000000001000000")
APP_PRESENCE = bytes.fromhex("170046237c415050000000000002")
SD_QUERY_CTR = 1
INTERNAL_QUERY_CTR = 2
NEWEST_SENTINEL = 0x40000001

PARAM_SUBS = [
    "camcap_mode_profile", "camcap_video_format", "camcap_fov", "camcap_iso",
    "camcap_photo_storage_format", "camcap_color_mode", "cam_storage", "cam_status",
]


def _stores_complete(raw: bytes, expect_sd: bool) -> bool:
    """True once the internal store (and the SD card, when the camera reports
    one) has answered, every answered slice holds as many records as its
    manifest header says, and there is at least one record."""
    slices = {ctr: mf.reassemble(raw, request_ctr=ctr) for ctr in (SD_QUERY_CTR, INTERNAL_QUERY_CTR)}
    if not slices[INTERNAL_QUERY_CTR] or (expect_sd and not slices[SD_QUERY_CTR]):
        return False
    total = 0
    for buf in slices.values():
        if buf:
            n = len(mf.decode(buf))
            if n < mf.header_count(buf):
                return False
            total += n
    return total > 0


def list_cmd(ctr: int, cursor: int, count: int | None = None) -> bytes:
    """0x00/0x26 list query. ``cursor`` is the 1-based start index (or
    NEWEST_SENTINEL); ``count`` is the page size, 45 unless given."""
    p = bytearray(LIST_BASE)
    p[4] = ctr
    struct.pack_into("<I", p, 10, cursor & 0xFFFFFFFF)
    if count is not None:
        struct.pack_into("<H", p, 14, count & 0xFFFF)
    return bytes(p)


def list_close_cmd(ctr: int) -> bytes:
    """Ends a list transfer (the same 0x4a04 frame as LIST_TRIGGER, for ``ctr``)."""
    p = bytearray(LIST_TRIGGER)
    p[4] = ctr
    return bytes(p)


def device_info_payload() -> bytes:
    b = bytearray(62)
    b[1:4] = b"APP"
    b[41] = 0x02
    b[50] = 0x02
    b[51] = 0x08
    return bytes(b)


def subscription_payload(name: str, sub_id: int) -> bytes:
    nb = name.encode("ascii")
    inner = len(nb) + 6
    return (
        bytes([0x02, 0x02, 0x00, 0x00])
        + struct.pack("<I", sub_id)
        + b"\x00\x00\x00"
        + struct.pack("<H", inner)
        + struct.pack("<H", len(nb))
        + nb
        + b"\x00\x00\x00\x00"
    )


# Datalink transport per body. Every Osmo takes the DJI-standard udp/9004
# after a tcp/7001 poke *except* the Xtra Edge Pro / Action 5 Pro (model 0x15),
# which answers on udp/10004 only: it refuses tcp/7001 and never opens 9004.
# Ordered most-likely-first; callers fall through to the next on a failed open.
UDP_10004_ONLY_MODELS = {0x15}


# Bodies whose single store is the built-in one. The rule is which physical
# store the body has, not the list ordinal: a Nano's only store is internal,
# while a Pocket 3's only store is a microSD. These report the 22 B 0x02/0xdc
# frame with stores=1, which carries one block and no internal block at all.
SINGLE_STORE_INTERNAL_MODELS = {0x19}

# Bodies that list their one store (a microSD) a page at a time with plain
# 0x00/0x26 queries: [start index (1-based), page size] and a 0x4a04 close
# after each page. The newest-page sequence below breaks them: the trigger
# sent 0.25 s after the first query cancels it before its data arrives, and
# the NEWEST_SENTINEL cursor is never answered, so the list came back empty.
# Without the close, the next query is silently dropped.
# Hardware-verified on an Osmo Pocket 3 (0x20).
PAGED_LIST_MODELS = {0x20}


def datalink_configs(model_id: int | None) -> list[tuple[int, bool]]:
    """Ordered (port, tcp_poke) candidates for a body, most likely first."""
    if model_id in UDP_10004_ONLY_MODELS:
        return [(10004, False), (9004, True)]
    return [(9004, True), (10004, False)]


@dataclass
class CameraStatus:
    battery_pct: int | None = None
    voltage_mv: int | None = None
    current_ma: int | None = None
    playback: bool | None = None
    recording: bool | None = None
    store_count: int | None = None
    sd_total_mib: int | None = None
    sd_free_mib: int | None = None
    internal_total_mib: int | None = None
    internal_free_mib: int | None = None
    active_total_mib: int | None = None
    active_free_mib: int | None = None
    last_update: float = field(default_factory=time.monotonic)


class CameraDatalink:
    def __init__(
        self,
        ip: str,
        port: int = 9004,
        tcp_poke: bool = True,
        identifier: str = "osmooffload",
        bind_local: bool = True,
        model_id: int | None = None,
    ):
        self.ip = ip
        self.port = port
        self.tcp_poke = tcp_poke
        self.identifier = identifier
        self.model_id = model_id
        # Symmetric port (9004->9004) like DJI Fly does with drones. On Windows
        # this also keeps the firewall's UDP state happy: replies come back to
        # the same flow instead of an unsolicited ephemeral port.
        self.tx = DatalinkTransport(ip, port, bind_local=bind_local)
        self.status = CameraStatus()
        self.playback_reported: bool | None = None
        self.channel_mismatch = False
        self._registered_at = 0.0
        # serializes socket use between caller thread and the keepalive beat
        self._io_lock = threading.RLock()
        self._ka_stop: threading.Event | None = None
        self._ka_thread: threading.Thread | None = None
        self._open = False
        self.on_status = None  # optional callback(CameraStatus), from the beat

    # -- bring-up ------------------------------------------------------------

    def open(self) -> bool:
        self.tx.open()
        if self.tcp_poke:
            try:
                with socket.create_connection((self.ip, 7001), timeout=1.2) as s:
                    frame = blecmd.set_pairing_pin(0x8092, self.identifier)
                    s.sendall(frame.encode())
                time.sleep(0.4)
                log.info("tcp/7001 poke sent")
            except OSError as e:
                log.warning("tcp/7001 poke failed: %s (continuing)", e)
        reply = self.tx.handshake()
        if reply is None:
            log.error("handshake FAILED on udp/%d", self.port)
            self.tx.close()
            return False
        log.info("handshake OK on udp/%d", self.port)
        for i in range(4):
            got = self.tx.recv_all(0.3)
            self._parse_status(got)
            self.tx.send_ack()
            if i >= 1 and self.tx.cam_channel != self.tx.base_seq:
                break
        # Continue our own sequence even when the camera's channel field has
        # run ahead of it: commands sent at channel+8 on such a session were
        # never answered.
        self.tx.start_seq()
        log.info(
            "session=0x%04x base=0x%04x channel=0x%04x",
            self.tx.session_id, self.tx.base_seq, self.tx.cam_channel,
        )
        self.channel_mismatch = self.tx.cam_channel != self.tx.base_seq
        if self.channel_mismatch:
            log.warning(
                "peer answered on its own sequence channel — may be holding a "
                "session from a previous connection"
            )
        self._open = True
        return True

    @property
    def alive(self) -> bool:
        return self._open

    def register(self) -> None:
        self.tx.send_duml(0x00, 0x81, device_info_payload(), receiver_type=0x08, receiver_id=2, cmd_type=4)
        self._drain(0.1)
        self.tx.send_duml(0x00, 0x88, APP_PRESENCE, receiver_type=0x08, receiver_id=1)
        self._drain(0.1)
        self.tx.send_duml(0x03, 0xDA, bytes.fromhex("05ffffffff"), receiver_type=0x03, receiver_id=0)
        self._drain(0.1)
        for i, name in enumerate(PARAM_SUBS):
            self.tx.send_duml(0x00, 0x99, subscription_payload(name, i + 1), receiver_type=0x08, receiver_id=1)
            self._drain(0.04)
        self._registered_at = time.monotonic()
        log.info("registered (devinfo + presence + gimbal init + %d subs)", len(PARAM_SUBS))

    def close(self) -> None:
        self.stop_keepalive()
        self._open = False
        try:
            # leave playback politely; harmless if we never entered
            self.tx.send_duml(0x02, 0x0C, bytes.fromhex("01010000"), receiver_type=0x01, receiver_id=0)
            time.sleep(0.1)
        except Exception:
            pass
        self.tx.close()

    # -- warm-hold keepalive --------------------------------------------------

    def start_keepalive(self) -> None:
        """Hold the datalink (and the camera AP) between actions: ~1 Hz
        presence beat + transport ACK, status kept fresh. Idempotent."""
        if self._ka_thread and self._ka_thread.is_alive():
            return
        self._ka_stop = threading.Event()

        def beat() -> None:
            ticks = 0
            while self._ka_stop is not None and not self._ka_stop.wait(1.0):
                try:
                    with self._io_lock:
                        self.presence_beat()
                        got = self.tx.recv_all(0.15)
                        self._parse_status(got)
                        self.tx.send_ack()
                    ticks += 1
                    if self.on_status and ticks % 3 == 0:
                        self.on_status(self.status)
                except Exception as e:
                    log.debug("keepalive beat died: %s", e)
                    self._open = False
                    return

        self._ka_thread = threading.Thread(target=beat, name="osmo-dl-keepalive", daemon=True)
        self._ka_thread.start()
        log.info("datalink keepalive started")

    def stop_keepalive(self) -> None:
        if self._ka_stop is not None:
            self._ka_stop.set()
        if self._ka_thread and self._ka_thread.is_alive():
            self._ka_thread.join(timeout=2.0)
        self._ka_thread = None
        self._ka_stop = None

    # -- status --------------------------------------------------------------

    def _drain(self, duration: float) -> list[bytes]:
        got = self.tx.recv_all(duration)
        self._parse_status(got)
        return got

    def _parse_status(self, datagrams: list[bytes]) -> None:
        st = self.status
        for d in datagrams:
            for cmd_set, cmd_id, pl in mf.iter_frames(d):
                if cmd_set == 0x02 and cmd_id == 0x80 and len(pl) >= 13:
                    flags = struct.unpack_from("<I", pl, 0)[0]
                    st.playback = bool(flags & 0x40000000)
                    self.playback_reported = st.playback
                    st.recording = bool(pl[0] & 0x80)
                    st.active_total_mib = struct.unpack_from("<I", pl, 5)[0]
                    st.active_free_mib = struct.unpack_from("<I", pl, 9)[0]
                    st.last_update = time.monotonic()
                elif cmd_set == 0x02 and cmd_id == 0xDC and len(pl) >= 22:
                    st.store_count = pl[2]
                    st.sd_total_mib = struct.unpack_from("<I", pl, 6)[0]
                    st.sd_free_mib = struct.unpack_from("<I", pl, 10)[0]
                    if len(pl) >= 32:
                        st.internal_total_mib = struct.unpack_from("<I", pl, 24)[0]
                        st.internal_free_mib = struct.unpack_from("<I", pl, 28)[0]
                    elif self.model_id in SINGLE_STORE_INTERNAL_MODELS:
                        # 22 B frame: one block, and on these bodies it is the
                        # built-in store, not a card. The block itself can read
                        # 0/0 on a Nano, so prefer the active-store numbers from
                        # 0x02/0x80, which are populated.
                        st.internal_total_mib = st.active_total_mib or st.sd_total_mib
                        st.internal_free_mib = (
                            st.active_free_mib
                            if st.active_free_mib is not None
                            else st.sd_free_mib
                        )
                        st.sd_total_mib = st.sd_free_mib = None
                    st.last_update = time.monotonic()
                elif cmd_set == 0x0D and cmd_id == 0x02 and len(pl) >= 21:
                    st.voltage_mv = struct.unpack_from("<H", pl, 1)[0]
                    st.current_ma = struct.unpack_from("<i", pl, 5)[0]
                    st.battery_pct = pl[20]
                    st.last_update = time.monotonic()

    # -- playback ------------------------------------------------------------

    def enter_playback(self, attempts: int = 3) -> bool:
        if self.playback_reported:
            return True
        for i in range(attempts):
            self.tx.send_duml(0x02, 0x0C, bytes.fromhex("01010001"), receiver_type=0x01, receiver_id=0)
            deadline = time.monotonic() + 0.9
            while time.monotonic() < deadline:
                self._drain(0.15)
                if self.playback_reported:
                    log.info("playback held (attempt %d)", i + 1)
                    return True
        return self._enter_playback_via_control()

    def _enter_playback_via_control(self) -> bool:
        """The Pocket 3 route: 0x01/0x01 control bursts, cmd_type 0, no replies."""
        log.info("0x02/0x0C did not move the camera — trying 0x01/0x01 route")
        prelude = bytes.fromhex("0300000000040000000701")
        enter = bytes.fromhex("0000000000040000000401")
        deadline = time.monotonic() + 2.5
        sent = silent = 0
        while time.monotonic() < deadline:
            self.tx.send_duml(0x01, 0x01, prelude if sent < 6 else enter,
                              receiver_type=0x01, receiver_id=0, cmd_type=0)
            sent += 1
            got = self._drain(0.05)
            if self.playback_reported:
                log.info("playback held via 0x01/0x01 (after %d frames)", sent)
                return True
            silent = silent + 1 if not got else 0
            if silent >= 8:
                log.warning("0x01/0x01: camera went quiet after %d frames", sent)
                return False
        log.warning("0x01/0x01 sent %d frames, still in capture", sent)
        return False

    def presence_beat(self) -> None:
        self.tx.send_duml(0x00, 0x88, APP_PRESENCE, receiver_type=0x08, receiver_id=1)

    # -- inline commands -----------------------------------------------------

    def run_command(
        self, cmd_set: int, cmd_id: int, payload: bytes,
        receiver_type: int = 0x01, receiver_id: int = 0,
        timeout: float = 2.5, cmd_type: int = 2,
    ) -> bytes | None:
        """Send a command and wait for its non-empty reply frame (the camera
        sends an empty transport ACK first — skip it). Status keeps parsing."""
        with self._io_lock:
            self.tx.send_duml(cmd_set, cmd_id, payload, receiver_type=receiver_type,
                              receiver_id=receiver_id, cmd_type=cmd_type)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                got = self.tx.recv_all(0.3)
                self._parse_status(got)
                for d in got:
                    for cs, ci, pl in mf.iter_frames(d):
                        if cs == cmd_set and ci == cmd_id and pl:
                            return pl
                self.tx.send_ack()
            return None

    # -- delete (irreversible) ----------------------------------------------

    @staticmethod
    def delete_payload(handles: list[int]) -> bytes:
        """0x00/0x28 payload: [count:u8][handle:u32-LE x n][n:u32] 00 [n:u32] 01 01 00 00"""
        n = len(handles)
        out = bytearray([n])
        for h in handles:
            out += struct.pack("<I", h)
        out += struct.pack("<I", n) + b"\x00" + struct.pack("<I", n) + bytes([1, 1, 0, 0])
        return bytes(out)

    def delete_files(self, handles: list[int]) -> int | None:
        """Delete by manifest handles. Returns the status word (0x0000 = OK,
        0x00d6 = no such handle) or None when no reply arrived — in which case
        the delete MAY still have landed: verify by re-listing, NEVER re-send
        (cameras reuse file numbers, so a stale handle can hit a newer file).
        """
        if not handles:
            return None
        # Hardware finding (osmosis): deletes are only answered while the
        # camera is actually in playback — re-assert right before, every time.
        self.run_command(0x02, 0x0C, bytes.fromhex("01010001"), timeout=1.5)
        log.info("DELETE 0x00/0x28 handles=%s", [f"0x{h:08x}" for h in handles])
        pl = self.run_command(0x00, 0x28, self.delete_payload(handles), timeout=10.0)
        if pl is None:
            log.warning("DELETE: no reply — may still have landed; caller must verify by re-list")
            return None
        status = pl[0] | (pl[1] << 8) if len(pl) >= 2 else pl[0]
        log.info("DELETE status=0x%04x", status)
        return status

    # -- media list ----------------------------------------------------------

    LIST_SEND_GAP_S = 0.25
    LIST_SLICE_S = 0.2
    LIST_UNANSWERED_S = 3.2
    LIST_STABLE_S = 1.6
    LIST_MAX_S = 12.0

    def query_newest_page(self) -> tuple[list[mf.MediaRecord], bytes]:
        """The 3-command newest-page sequence. Returns (records, raw_blob).

        Ends as soon as every store slice that answered holds as many records
        as its header announces; otherwise once the count stops changing.
        Bodies in PAGED_LIST_MODELS are listed page by page instead (the whole
        store, not just the newest page)."""
        if self.model_id in PAGED_LIST_MODELS:
            return self.query_all_pages()
        with self._io_lock:
            blob = bytearray()
            t0 = time.monotonic()

            def pump(duration: float) -> None:
                got = self.tx.recv_all(duration)
                for r in got:
                    blob.extend(r)
                self._parse_status(got)
                self.tx.send_ack()

            for payload in (list_cmd(SD_QUERY_CTR, 1), LIST_TRIGGER,
                            list_cmd(INTERNAL_QUERY_CTR, NEWEST_SENTINEL)):
                self.tx.send_duml(0x00, 0x26, payload, receiver_type=0x01, receiver_id=0)
                pump(self.LIST_SEND_GAP_S)

            last_count = -1
            last_change = time.monotonic()
            last_beat = 0.0
            while (now := time.monotonic()) - t0 < self.LIST_MAX_S:
                if now - last_beat >= 0.8:
                    self.presence_beat()
                    last_beat = now
                pump(self.LIST_SLICE_S)
                raw = bytes(blob)
                if now - t0 >= self.LIST_UNANSWERED_S and not mf.list_answered(raw):
                    # not a single 0x00/0x27 frame: dead/stale session —
                    # fail fast so the caller can re-handshake
                    log.warning("list unanswered after %.1fs — bailing early", now - t0)
                    break
                count = len(mf.decode(mf.reassemble(raw)))
                if count != last_count:
                    log.info("list: %d files (%.1fs, blob %d B)", count, now - t0, len(blob))
                    last_count = count
                    last_change = now
                if _stores_complete(raw, expect_sd=bool(self.status.sd_total_mib)):
                    log.info("list complete per store headers after %.1fs", now - t0)
                    break
                if count > 0 and now - last_change >= self.LIST_STABLE_S:
                    break
            raw = bytes(blob)
            return self._collect_stores(raw), raw

    # -- paged list (PAGED_LIST_MODELS) -------------------------------------

    LIST_PAGE_SIZE = 45  # what LIST_BASE asks for; 100 works too, 200 is refused
    LIST_PAGE_ATTEMPTS = 3
    LIST_PAGE_IDLE_S = 1.5  # no new data for this long: chunks were lost
    LIST_PAGE_MAX_S = 8.0
    LIST_MAX_PAGES = 400  # 18 000 files: a runaway guard, not a real limit

    def _next_ctr(self) -> int:
        # A fresh counter per query keeps a late chunk of an earlier query
        # out of this one. 0 and the two newest-page counters are skipped.
        self._list_ctr = getattr(self, "_list_ctr", 2) % 250 + 1
        if self._list_ctr <= INTERNAL_QUERY_CTR:
            self._list_ctr = INTERNAL_QUERY_CTR + 1
        return self._list_ctr

    def _list_page(self, start: int, count: int) -> tuple[list[mf.MediaRecord], int, bool, bytes]:
        """One page query. Returns (records, header_count, complete, raw).
        ``complete`` means every chunk arrived and the page holds as many
        records as its header says (0 for a page past the end)."""
        ctr = self._next_ctr()
        blob = bytearray()

        def pump(duration: float) -> int:
            got = self.tx.recv_all(duration)
            for r in got:
                blob.extend(r)
            self._parse_status(got)
            self.tx.send_ack()
            return sum(len(r) for r in got)

        self.tx.send_duml(0x00, 0x26, list_cmd(ctr, start, count),
                          receiver_type=0x01, receiver_id=0)
        t0 = last_data = time.monotonic()
        last_beat = 0.0
        seen_bytes = 0
        buf, contiguous = b"", False
        while (now := time.monotonic()) - t0 < self.LIST_PAGE_MAX_S:
            if now - last_beat >= 0.8:
                self.presence_beat()
                last_beat = now
            pump(self.LIST_SLICE_S)
            buf, contiguous = mf.reassemble_indexed(bytes(blob), ctr)
            if len(buf) != seen_bytes:
                seen_bytes = len(buf)
                last_data = now
            if buf and contiguous and len(mf.decode(buf)) >= mf.header_count(buf):
                break
            if now - t0 >= self.LIST_UNANSWERED_S and not mf.list_answered(bytes(blob)):
                break
            if buf and now - last_data >= self.LIST_PAGE_IDLE_S:
                break  # stalled with chunks missing
            if not buf and now - t0 >= self.LIST_UNANSWERED_S:
                break  # answered, but no records: past the end (or empty)
        # close the transfer, or the camera drops the next query
        self.tx.send_duml(0x00, 0x26, list_close_cmd(ctr), receiver_type=0x01, receiver_id=0)
        pump(0.3)
        records = mf.decode(buf) if buf else []
        header = mf.header_count(buf)
        complete = (not buf and mf.list_answered(bytes(blob))) or (
            bool(buf) and contiguous and len(records) >= header
        )
        return records, header, complete, bytes(blob)

    def query_all_pages(self) -> tuple[list[mf.MediaRecord], bytes]:
        """List the whole store a page at a time. Returns (records, raw_blob).
        A page that lost chunks is asked for again; if it never completes, the
        best attempt is kept so a flaky link still shows most files."""
        with self._io_lock:
            t0 = time.monotonic()
            raw = bytearray()
            out: dict[str, mf.MediaRecord] = {}
            start = 1
            count = self.LIST_PAGE_SIZE
            for _page in range(self.LIST_MAX_PAGES):
                best: list[mf.MediaRecord] = []
                header = 0
                for attempt in range(1, self.LIST_PAGE_ATTEMPTS + 1):
                    records, header, complete, blob = self._list_page(start, count)
                    raw += blob
                    if len(records) > len(best):
                        best = records
                    if complete:
                        break
                    if not mf.list_answered(blob):
                        log.warning("list page @%d unanswered", start)
                        break
                    log.info("list page @%d incomplete (%d/%d records, attempt %d)",
                             start, len(records), header, attempt)
                before = len(out)
                for r in best:
                    r.storage = 0  # the one store on these bodies is the card
                    out.setdefault(r.media_path, r)
                log.info("list: %d files (page @%d: %d, %.1fs)",
                         len(out), start, len(best), time.monotonic() - t0)
                # The start index counts in a space where one file can take
                # several slots, so a page of `count` files reaches past
                # start + count and the next page overlaps it (no gaps). A
                # page shorter than asked ran into the end of the list.
                if not best or header < count or len(out) == before:
                    break
                start += count
            log.info("list complete: %d files in %.1fs", len(out), time.monotonic() - t0)
            return list(out.values()), bytes(raw)

    def _collect_stores(self, raw: bytes) -> list[mf.MediaRecord]:
        def slice_of(ctr: int) -> list[mf.MediaRecord]:
            b = mf.reassemble(raw, request_ctr=ctr)
            return mf.decode(b) if b else []

        sd = slice_of(SD_QUERY_CTR)
        internal = slice_of(INTERNAL_QUERY_CTR)
        ambiguous = bool(sd) and bool(internal) and (
            {r.media_path for r in sd} == {r.media_path for r in internal}
        )
        if (not sd and not internal) or ambiguous:
            merged = mf.decode(mf.reassemble(raw))
            log.info("store split unavailable (%s) — %d files",
                     "identical lists" if ambiguous else "no counter echo", len(merged))
            return merged
        for r in internal:
            r.storage = 1
        for r in sd:
            r.storage = 0
        log.info("per-store lists — SD %d, internal %d", len(sd), len(internal))
        seen: set[str] = set()
        out: list[mf.MediaRecord] = []
        for r in internal + sd:  # internal first on the rare path overlap
            if r.media_path not in seen:
                seen.add(r.media_path)
                out.append(r)
        return out
