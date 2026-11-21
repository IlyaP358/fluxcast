"""
WFD LPCM MPEG-TS muxer for Microsoft Wireless Display Adapter.

Microsoft requires LPCM audio in MPEG-TS with stream_type=0x83 (WFD/WIDI LPCM)
and a 4-byte WFD LPCM PES header (0xA0 0x06 0x00 0x11) before PCM samples.
GStreamer mpegtsmux hardcodes stream_type=0x8b (Blu-ray LPCM) and cannot
be patched at runtime --- hence this pure-Python muxer.
"""

from __future__ import annotations

import array
import gc
import logging
import os
import queue
import socket
import struct
import sys
import threading
import time
from typing import Optional

log = logging.getLogger("FluxCast.WFDLPCMMux")

#MPEG-TS constants

TS_PACKET_SIZE = 188
TS_SYNC = 0x47

PID_PAT  = 0x0000
PID_PMT  = 0x0100
# WFD PMT lists PCR_PID apart from elementary streams: PCR is the program
# clock reference (adaptation-only packets), video/audio are PES streams.
# Assigned PIDs: PCR 0x1000, H.264 0x1011, LPCM 0x1100.
PID_PCR  = 0x1000   # PCR
PID_VID  = 0x1011   # H.264
PID_AUD  = 0x1100   # LPCM

STREAM_TYPE_H264 = 0x1B
STREAM_TYPE_LPCM = 0x83   # WFD / WIDI LPCM (NOT 0x8b which is Blu-ray)

PMT_PROG_NUM = 0x0001

# Audio parameters (fixed for WFD LPCM)
AUDIO_RATE     = 48_000
AUDIO_CHANNELS = 2
AUDIO_BITS     = 16
LPCM_FRAMES_PER_AU = 80
LPCM_AUS_PER_PES = 6
LPCM_FRAME_BYTES = AUDIO_CHANNELS * (AUDIO_BITS // 8)  # 4
LPCM_PCM_BYTES_PER_PES = LPCM_AUS_PER_PES * LPCM_FRAMES_PER_AU * LPCM_FRAME_BYTES
LPCM_PES_STUFFING = 2

# WFD LPCM sub-stream header (4 bytes) + fixed PCM body.
# 6 AUs × 80 stereo frames × 4 bytes/frame = 1920 bytes PCM.
# Header: 16-bit quantization, 48 kHz, stereo (2ch).
WFD_LPCM_HEADER = bytes([
    0xA0,
    LPCM_AUS_PER_PES,
    0x00,
    (0 << 6) | (2 << 3) | 1,
])

# PMT ES descriptors
AVC_VIDEO_DESCRIPTOR = bytes([
    40, 4,       # tag, length
    0x42,        # profile_idc = Baseline
    0x40,        # constraint_set1 (constrained baseline)
    0x1F,        # level_idc = 3.1
    0x3F,        # AVC_still/24h flags + reserved
])
AVC_TIMING_HRD_DESCRIPTOR = bytes([42, 2, 0x7E, 0x1F])
LPCM_ES_DESCRIPTOR = bytes([
    0x83,
    0x02,
    (2 << 5) | (3 << 1) | 0,  # 48 kHz, reserved, emphasis off
    (1 << 5) | 0x0F,          # stereo + reserved
])

# RTP
RTP_PT_MP2T  = 33 # RFC 2250 — MPEG-TS over RTP
RTP_CLOCK_HZ = 90_000 # 90 kHz clock
RTP_MAX_PAYLOAD = 1316 # 7 × 188 bytes
# One program clock for PCR, video PTS, and LPCM PTS.
# 60 fps is exactly 1500 ticks. One LPCM PES (6×80 samples) is 10 ms = 900
# ticks. The 100 ms lead keeps PTS ahead of PCR without stepping the clock.
PROGRAM_LEAD_90K = 9000
AUDIO_AU_TICKS = 900
# One access unit is 10 ms. The FIFO target is 20 ms. The cap is only a
# safety valve: trimming is a cut, so it sits at 1 s, past scheduling jitter.
AUDIO_FIFO_TARGET_FRAMES = 960
AUDIO_FIFO_CAP_FRAMES = 48_000
# Steady steer. ±200 ppm covers the null-sink clock.
AUDIO_RATIO_PPM = 200
# A small gap is closed by stretching, up to 2%. Past the 100 ms lead the
# sink was given, the television has already underrun. Splice once so it
# can lock again. 150 ms is that point.
AUDIO_CATCHUP_PPM = 20_000
AUDIO_RESYNC_LATE_AUS = 15
# Rejoin only when capture has produced nothing for a full second.
AUDIO_REJOIN_LATE_AUS = 100
# One drain must not emit an unbounded stall as silence.
AUDIO_PULL_MAX = 24
# A wakeup this far behind the frame slot is a stall, not a late picture.
# Keep the newest access unit only when it is an IDR; otherwise drop until
# the next one. Do not restart the capture process for this.
LATE_VIDEO_JITTER_MS = 40.0
LPCM_SAMPLES_PER_AU = LPCM_AUS_PER_PES * LPCM_FRAMES_PER_AU  # 480
PTS_MASK = 0x1FFFFFFFF


def _au_has_idr(data: bytes) -> bool:
    """True when an Annex-B access unit contains an IDR slice (NAL type 5)."""
    buf = data if isinstance(data, (bytes, bytearray)) else b""
    i = 0
    n = len(buf)
    while i + 3 < n:
        if buf[i] == 0 and buf[i + 1] == 0 and buf[i + 2] == 1:
            nal = i + 3
        elif (
            i + 4 < n
            and buf[i] == 0
            and buf[i + 1] == 0
            and buf[i + 2] == 0
            and buf[i + 3] == 1
        ):
            nal = i + 4
        else:
            i += 1
            continue
        if nal < n and (buf[nal] & 0x1F) == 5:
            return True
        i = nal + 1
    return False


def ns_to_90k(ns: int) -> int:
    """Exact 90 kHz ticks. 1e9 ns -> 90000. Integer math, no float rounding."""
    if ns <= 0:
        return 0
    return (int(ns) * 9) // 100_000


def video_frame_ticks(fps: int) -> int:
    rate = int(fps) if int(fps or 0) > 0 else 60
    return 90_000 // rate


def quantize_video_delta(delta_90k: int, fps: int) -> int:
    """Snap a capture delta onto the exact frame grid (1500 ticks at 60 fps)."""
    step = video_frame_ticks(fps)
    if delta_90k <= 0 or step <= 0:
        return 0
    n = (int(delta_90k) + step // 2) // step
    return n * step

# PES stream IDs
PES_SID_VIDEO = 0xE0
PES_SID_AUDIO = 0xBD



# CRC-32/MPEG helper (SUMMA)
def _crc32_mpeg(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            if crc & 0x80000000:
                crc = (crc << 1) ^ 0x04C11DB7
            else:
                crc <<= 1
            crc &= 0xFFFFFFFF
    return crc

def _ts_packet(pid: int, payload: bytes, *,
               pusi: bool = False,
               continuity: int = 0,
               adaptation: Optional[bytes] = None) -> bytes:
    """
    Build one 188-byte TS packet.
    If payload+adaptation < 184 bytes it is stuffed with 0xFF.
    """
    flags = 0x40 if pusi else 0x00   # payload_unit_start_indicator
    payload = bytes(payload)

    if adaptation is not None and not payload:
        # STUFFING
        if len(adaptation) > 183:
            raise ValueError("adaptation too large for adaptation-only packet")
        adapt_field = bytes([183]) + adaptation + bytes(183 - len(adaptation))
        adaptation_control = 0x02
    else:
        # Bytes available after the 4-byte TS header.
        free = 184
        adapt_body = bytes(adaptation) if adaptation is not None else b""
        # Space consumed by adaptation = 1 length byte + body (if any).
        if adapt_body or len(payload) < free:
            # How many bytes must the adaptation section occupy?
            # free = adapt_section_len + len(payload); adapt_section_len >= 1
            # when we need any stuffing or have an explicit adaptation body.
            need = free - len(payload)
            if need <= 0 and not adapt_body:
                adapt_field = b""
                adaptation_control = 0x01
            else:
                if need < 1:
                    # Payload alone would overflow; caller must chunk first.
                    raise ValueError("TS payload exceeds 184 bytes")
                # adapt_field_length byte + content (flags/PCR/stuff) = need
                content_len = need - 1
                if len(adapt_body) > content_len:
                    raise ValueError("adaptation body exceeds stuffing budget")
                if adapt_body:
                    content = adapt_body + bytes(
                        [0xFF] * (content_len - len(adapt_body))
                    )
                elif content_len == 0:
                    content = b""
                else:
                    # flags=0 then 0xFF stuffing (ISO 13818-1)
                    content = bytes([0x00]) + bytes([0xFF] * (content_len - 1))
                adapt_field = bytes([content_len]) + content
                adaptation_control = 0x03 if payload else 0x02
        else:
            adapt_field = b""
            adaptation_control = 0x01

    header = bytes([
        TS_SYNC,
        flags | ((pid >> 8) & 0x1F),
        pid & 0xFF,
        (adaptation_control << 4) | (continuity & 0x0F),
    ])
    pkt = header + adapt_field + payload
    if len(pkt) != TS_PACKET_SIZE:
        raise AssertionError(
            f"TS packet size mismatch: {len(pkt)} "
            f"(adapt={len(adapt_field)} payload={len(payload)})"
        )
    return pkt


def _build_pat(continuity: int = 0) -> bytes:
    section = bytearray()
    section += bytes([
        0x00,                     # table_id = PAT
        0xB0, 0x0D,                # section_syntax=1, section_length=13
        0x00, 0x01,                # transport_stream_id = 1
        0xC3,                      # version=1, current_next=1
        0x00,                      # section_number
        0x00,                      # last_section_number
        (PMT_PROG_NUM >> 8) & 0xFF,
        PMT_PROG_NUM & 0xFF,
        0xE0 | ((PID_PMT >> 8) & 0x1F),
        PID_PMT & 0xFF,
    ])
    crc = _crc32_mpeg(bytes(section))
    section += struct.pack(">I", crc)

    payload = bytes([0x00]) + bytes(section)  # pointer_field = 0
    return _ts_packet(PID_PAT, payload, pusi=True, continuity=continuity)

def _build_pmt(continuity: int = 0) -> bytes:
    # Build PMT section body (before CRC)
    streams = bytearray()

    # Video: H.264
    vid_info = AVC_VIDEO_DESCRIPTOR + AVC_TIMING_HRD_DESCRIPTOR
    streams += bytes([
        STREAM_TYPE_H264,
        0xE0 | ((PID_VID >> 8) & 0x1F),
        PID_VID & 0xFF,
        0xF0 | ((len(vid_info) >> 8) & 0x0F),
        len(vid_info) & 0xFF,
    ])
    streams += vid_info

    # Audio: WFD LPCM (stream_type=0x83)
    aud_info = LPCM_ES_DESCRIPTOR
    streams += bytes([
        STREAM_TYPE_LPCM,
        0xE0 | ((PID_AUD >> 8) & 0x1F),
        PID_AUD & 0xFF,
        0xF0 | ((len(aud_info) >> 8) & 0x0F),
        len(aud_info) & 0xFF,
    ])
    streams += aud_info

    # PMT header
    section_length = 9 + len(streams) + 4  # 9=fixed header, 4=CRC
    section = bytearray()
    section += bytes([
        0x02,  # table_id = PMT
        0x80 | 0x30 | ((section_length >> 8) & 0x0F),
        section_length & 0xFF,
        (PMT_PROG_NUM >> 8) & 0xFF,
        PMT_PROG_NUM & 0xFF,
        0xC3,                      # version=1, current_next=1
        0x00, 0x00,                # section/last_section
        0xE0 | ((PID_PCR >> 8) & 0x1F),
        PID_PCR & 0xFF,
        0xF0, 0x00,                # no program info descriptors
    ])
    section += streams
    crc = _crc32_mpeg(bytes(section))
    section += struct.pack(">I", crc)

    payload = bytes([0x00]) + bytes(section)
    return _ts_packet(PID_PMT, payload, pusi=True, continuity=continuity)


def _pcr_adaptation(pcr_90k: int) -> bytes:
    """Flags + 6 PCR bytes (no length byte — caller adds adaptation_field_length)."""
    base = pcr_90k & 0x1FFFFFFFF
    ext = 0
    pcr_b = (base << 15) | (0x3F << 9) | ext
    return bytes([
        0x10,  # PCR_flag=1
        (pcr_b >> 40) & 0xFF,
        (pcr_b >> 32) & 0xFF,
        (pcr_b >> 24) & 0xFF,
        (pcr_b >> 16) & 0xFF,
        (pcr_b >> 8) & 0xFF,
        pcr_b & 0xFF,
    ])


def _pcr_packet(pcr_90k: int, continuity: int = 0) -> bytes:
    """Dedicated PCR TS packet on PID 0x1000.

    ISO 13818-1 increments the continuity counter on every packet of a PID,
    including adaptation-only PCR. A receiver treats a repeated counter as a
    duplicate and discards the clock.
    """
    return _ts_packet(
        PID_PCR,
        b"",
        pusi=True,
        continuity=continuity & 0x0F,
        adaptation=_pcr_adaptation(pcr_90k),
    )


def _pes_header(stream_id: int, pts_90k: int,
                payload_len: int, *, dts_90k: Optional[int] = None,
                stuffing: int = 0) -> bytes:
    """Build a PES header with PTS (and optional DTS / stuffing)."""
    has_dts = dts_90k is not None

    def _encode_ts(ts: int) -> bytes:
        ts &= 0x1FFFFFFFF
        b  = ((ts >> 30) & 0x07) << 1 | 0x01
        b1 = (ts >> 22) & 0xFF
        b2 = ((ts >> 15) & 0x7F) << 1 | 0x01
        b3 = (ts >>  7) & 0xFF
        b4 = (ts & 0x7F) << 1 | 0x01
        return bytes([b, b1, b2, b3, b4])

    pts_bytes = _encode_ts(pts_90k)
    # Marker nibble: 0x20 = '0010' for PTS-only, 0x30 = '0011' for PTS+DTS.
    pts_flag  = 0x30 if has_dts else 0x20
    pts_bytes = bytes([pts_flag | pts_bytes[0]]) + pts_bytes[1:]

    optional = pts_bytes
    if has_dts:
        dts_bytes = _encode_ts(dts_90k)
        dts_bytes = bytes([0x10 | dts_bytes[0]]) + dts_bytes[1:]
        optional += dts_bytes
    if stuffing:
        optional += bytes([0xFF] * stuffing)

    header_data_len = len(optional)
    pes_packet_len  = 3 + header_data_len + payload_len
    # PES packet length = 0 for unbounded video stream
    if stream_id == PES_SID_VIDEO:
        pes_packet_len = 0

    flags2 = 0xC0 if has_dts else 0x80
    # flags1: marker '10' + data_alignment_indicator=1
    flags1 = 0x84
    hdr = struct.pack(">I", 0x00000100 | stream_id)
    hdr += struct.pack(">H", pes_packet_len)
    hdr += bytes([flags1, flags2, header_data_len])
    hdr += optional
    return hdr


def _packetize_pes(pid: int, stream_id: int, pts_90k: int,
                   data: bytes, cc: list, *,
                   stuffing: int = 0,
                   discontinuity: bool = False) -> list[bytes]:
    """Split PES into TS packets. cc is a mutable list [counter]."""
    pes_hdr = _pes_header(stream_id, pts_90k, len(data), stuffing=stuffing)
    payload  = pes_hdr + data
    packets  = []
    first    = True

    while payload:
        max_payload = TS_PACKET_SIZE - 4  # 184 after header
        if first and discontinuity:
            max_payload -= 2  # adaptation length + discontinuity flag
        chunk    = payload[:max_payload]
        payload  = payload[max_payload:]
        adapt = bytes([0x80]) if first and discontinuity else None
        pkt      = _ts_packet(
            pid, chunk, pusi=first, continuity=cc[0], adaptation=adapt,
        )
        cc[0]    = (cc[0] + 1) & 0x0F
        packets.append(pkt)
        first = False

    return packets


# RTP framer

class _RTPFramer:
    def __init__(self, ssrc: int = 0xDEADBEEF):
        self._ssrc = ssrc
        self._seq  = 0
        self._start_time = time.monotonic()

    def _rtp_ts(self) -> int:
        elapsed = time.monotonic() - self._start_time
        return int(elapsed * RTP_CLOCK_HZ) & 0xFFFFFFFF

    def frame(self, ts_data: bytes) -> list[bytes]:
        """Split ts_data into RTP packets of ≤RTP_MAX_PAYLOAD bytes."""
        packets = []
        rtp_ts  = self._rtp_ts()
        offset  = 0

        while offset < len(ts_data):
            chunk = ts_data[offset:offset + RTP_MAX_PAYLOAD]
            offset += RTP_MAX_PAYLOAD

            is_last = offset >= len(ts_data)
            hdr = struct.pack(">BBHII",
                0x80,                               # V=2 P=0 X=0 CC=0
                (0x80 if is_last else 0x00) | RTP_PT_MP2T,
                self._seq & 0xFFFF,
                rtp_ts,
                self._ssrc,
            )
            self._seq += 1
            packets.append(hdr + chunk)

        return packets


class LPCMAudioPacker:
    """Accumulate S16BE PCM into fixed WFD LPCM PES payloads.

    Emits (payload_bytes, start_frame_index) when a full 6×80-frame body is
    ready. PTS is derived from the sample index (not wall-clock arrival) so
    the sink does not hear stretch/chop from capture jitter.
    """

    __slots__ = ("_buf", "_frame_index")

    def __init__(self) -> None:
        self._buf = bytearray()
        self._frame_index = 0  # stereo frames consumed at start of _buf

    def reset(self) -> None:
        self._buf.clear()
        self._frame_index = 0

    def skip_frames(self, n: int) -> None:
        """Advance the sample clock past PCM that was dropped, not sent."""
        if n > 0:
            self._frame_index += n

    def feed(self, pcm: bytes) -> list[tuple[bytes, int]]:
        out: list[tuple[bytes, int]] = []
        if not pcm:
            return out
        # Keep stereo s16 frame alignment (4 bytes).
        odd = len(pcm) % LPCM_FRAME_BYTES
        if odd:
            pcm = pcm[: len(pcm) - odd]
        if not pcm:
            return out
        self._buf.extend(pcm)
        frames_per_pes = LPCM_PCM_BYTES_PER_PES // LPCM_FRAME_BYTES
        while len(self._buf) >= LPCM_PCM_BYTES_PER_PES:
            body = bytes(self._buf[:LPCM_PCM_BYTES_PER_PES])
            del self._buf[:LPCM_PCM_BYTES_PER_PES]
            payload = WFD_LPCM_HEADER + body
            out.append((payload, self._frame_index))
            self._frame_index += frames_per_pes
        return out


# id(clock) → monotonic ns of the last captured chunk. Kept off the
# instance so a clock created before this field existed can still use it.
_AUDIO_PUSH_NS: dict[int, int] = {}


class LPCMAudioClock:
    """Emit one LPCM access unit per 10 ms step of the program clock.

    PTS is ``N × 900`` ticks, where N is the PCR step plus the program
    lead. Samples sit in a FIFO and are read with a fractional index.
    The read rate follows the FIFO level. A capture clock that is not
    the monotonic clock stays inside ±200 ppm. When the mux wakes up
    late, the same read stretches by up to 2% so the timestamps catch
    the program clock without a splice. A discontinuity is set when the
    FIFO is trimmed at the 1 s cap, or when capture has been dry for a
    full second.
    """

    __slots__ = (
        "_buf",
        "_read",
        "_next_au",
        "_underflow",
        "_discontinuity",
        "frames_dropped",
        "_lock",
        "_trim_logs",
    )

    def __init__(self) -> None:
        self._buf = bytearray()
        self._read = 0.0
        self._next_au: Optional[int] = None
        self._underflow = False
        self._discontinuity = False
        self.frames_dropped = 0
        self._trim_logs = 0
        self._lock = threading.Lock()
        _AUDIO_PUSH_NS[id(self)] = 0

    def level_frames(self) -> float:
        return (len(self._buf) // LPCM_FRAME_BYTES) - self._read

    def push(self, pcm: bytes) -> None:
        odd = len(pcm) % LPCM_FRAME_BYTES
        if odd:
            pcm = pcm[: len(pcm) - odd]
        if not pcm:
            return
        with self._lock:
            _AUDIO_PUSH_NS[id(self)] = time.monotonic_ns()
            self._buf.extend(pcm)
            extra = self.level_frames() - AUDIO_FIFO_CAP_FRAMES
            if extra > 0:
                drop = int(extra + (AUDIO_FIFO_CAP_FRAMES - AUDIO_FIFO_TARGET_FRAMES))
                self._discard_oldest(drop)
                self._discontinuity = True
                self.frames_dropped += drop
                self._trim_logs += 1
                if self._trim_logs == 1 or self._trim_logs % 250 == 0:
                    log.warning(
                        "LPCM audio fifo over cap; dropped oldest (%d frames)",
                        self.frames_dropped,
                    )

    def pull(self, pcr_90k: int) -> list[tuple[int, bytes, bool]]:
        """Return (pts, pcm body, discontinuity) for each due access unit."""
        with self._lock:
            due = (int(pcr_90k) + PROGRAM_LEAD_90K) // AUDIO_AU_TICKS
            if self._next_au is None:
                if self.level_frames() < AUDIO_FIFO_TARGET_FRAMES:
                    return []
                self._next_au = due
                self._discontinuity = True
            out: list[tuple[int, bytes, bool]] = []
            emitted = 0
            while self._next_au <= due and emitted < AUDIO_PULL_MAX:
                late = due - self._next_au
                # Samples are flowing, but the timestamps are already
                # behind the lead. One discontinuity lets the sink lock.
                if (
                    late >= AUDIO_RESYNC_LATE_AUS
                    and self.level_frames() >= LPCM_SAMPLES_PER_AU
                ):
                    log.warning(
                        "LPCM audio %.0f ms behind the lead; resyncing onto PCR",
                        late * 10,
                    )
                    self._next_au = due
                    self._discontinuity = True
                    late = 0
                body = self._read_au(self._ratio(late))
                if body is None:
                    # A scheduling stall keeps this access unit's place
                    # in line. Rejoin only after capture itself has been
                    # silent for a full second.
                    idle_ns = time.monotonic_ns() - _AUDIO_PUSH_NS.get(id(self), 0)
                    if (
                        idle_ns >= 1_000_000_000
                        and late >= AUDIO_REJOIN_LATE_AUS
                        and self.level_frames() < LPCM_SAMPLES_PER_AU
                    ):
                        if not self._underflow:
                            log.warning(
                                "LPCM audio fifo underflow; rejoining PCR"
                            )
                        self._underflow = True
                        self._next_au = None
                        self._discontinuity = True
                    break
                discont = self._discontinuity
                self._discontinuity = False
                if self._underflow:
                    discont = True
                    self._underflow = False
                pts = (self._next_au * AUDIO_AU_TICKS) & PTS_MASK
                self._next_au += 1
                emitted += 1
                out.append((pts, body, discont))
            return out

    def _ratio(self, late_aus: int = 0) -> float:
        target = AUDIO_FIFO_TARGET_FRAMES
        err = (self.level_frames() - target) / target
        ppm = err * AUDIO_RATIO_PPM
        if ppm > AUDIO_RATIO_PPM:
            ppm = float(AUDIO_RATIO_PPM)
        elif ppm < -AUDIO_RATIO_PPM:
            ppm = float(-AUDIO_RATIO_PPM)
        # Behind the program clock and short on samples: stretch so the
        # next units cover the gap. Ahead of the target level: speed up
        # the drain, past the gentle 200 ppm, so a stall does not sit
        # in the buffer until the cap trim cuts it.
        if late_aus > 2 and err < 0:
            catch = min(float(AUDIO_CATCHUP_PPM), (late_aus - 2) * 2_000.0)
            ppm -= catch
        elif err > 1:
            ppm += min(float(AUDIO_CATCHUP_PPM), (err - 1) * 2_000.0)
        if ppm > AUDIO_CATCHUP_PPM:
            ppm = float(AUDIO_CATCHUP_PPM)
        elif ppm < -AUDIO_CATCHUP_PPM:
            ppm = float(-AUDIO_CATCHUP_PPM)
        return 1.0 + ppm * 1e-6

    def _discard_oldest(self, frames: int) -> None:
        avail = int(self.level_frames())
        if frames > avail:
            frames = avail
        if frames <= 0:
            return
        self._read += frames
        self._compact()

    def _compact(self) -> None:
        whole = int(self._read)
        if whole <= 0:
            return
        nbytes = whole * LPCM_FRAME_BYTES
        if nbytes > len(self._buf):
            nbytes = len(self._buf) - (len(self._buf) % LPCM_FRAME_BYTES)
        del self._buf[:nbytes]
        self._read -= nbytes // LPCM_FRAME_BYTES

    def _read_au(self, ratio: float) -> Optional[bytes]:
        n = LPCM_SAMPLES_PER_AU
        start = self._read
        # Steady state is one source frame per output frame. Copy it.
        # The interpolate loop is only for the catch-up stretch.
        if abs(ratio - 1.0) < 1e-9 and start == int(start):
            origin = int(start)
            nframes = len(self._buf) // LPCM_FRAME_BYTES
            if origin + n > nframes:
                return None
            byte0 = origin * LPCM_FRAME_BYTES
            body = bytes(self._buf[byte0 : byte0 + n * LPCM_FRAME_BYTES])
            self._read = origin + n
            self._compact()
            return body
        end = start + (n - 1) * ratio
        last = int(end)
        if end > last:
            last += 1
        nframes = len(self._buf) // LPCM_FRAME_BYTES
        if last >= nframes:
            return None
        first = int(start)
        raw = self._buf[first * LPCM_FRAME_BYTES : (last + 1) * LPCM_FRAME_BYTES]
        samples = array.array("h")
        samples.frombytes(raw)
        if sys.byteorder == "little":
            samples.byteswap()
        out = array.array("h", [0]) * (n * 2)
        for i in range(n):
            pos = start + i * ratio
            i0 = int(pos) - first
            frac = pos - int(pos)
            if frac == 0.0:
                out[2 * i] = samples[2 * i0]
                out[2 * i + 1] = samples[2 * i0 + 1]
                continue
            for c in (0, 1):
                s0 = int(samples[2 * i0 + c])
                s1 = int(samples[2 * i0 + 2 + c])
                sm = int(round(s0 + frac * (s1 - s0)))
                if sm > 32767:
                    sm = 32767
                elif sm < -32768:
                    sm = -32768
                out[2 * i + c] = sm
        if sys.byteorder == "little":
            out.byteswap()
        self._read = start + n * ratio
        self._compact()
        return out.tobytes()


# ─────────────────────────── Main muxer class ────────────────────────────────
class WFDLPCMMuxer:
    """
    Custom MPEG-TS muxer that produces stream_type=0x83 LPCM audio
    required by the Microsoft Wireless Display Adapter.

    Call start() with GStreamer pipeline descriptions for video and audio.
    Both pipelines must end in appsink named 'sink'.
    """

    def __init__(
        self,
        dest_ip: str,
        dest_port: int,
        local_ip: str | None = None,
        local_port: int | None = None,
        bind_iface: str | None = None,
        fps: int = 60,
    ):
        self._dest   = (dest_ip, dest_port)
        self._bind_ip = local_ip
        self._bind_port = int(local_port) if local_port else None
        self._bind_iface = bind_iface
        self._sock   = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        # Force RTP onto the P2P iface. Without this, after rebind packets can
        # leave via STA wifi while Sender health still counts frames_sent —
        # TV stays dark and p2p tx+ goes flat.
        if self._bind_iface:
            try:
                self._sock.setsockopt(
                    socket.SOL_SOCKET,
                    socket.SO_BINDTODEVICE,
                    self._bind_iface.encode("utf-8") + b"\0",
                )
            except OSError as exc:
                log.warning(
                    "SO_BINDTODEVICE(%s) failed (need CAP_NET_RAW?): %s",
                    self._bind_iface,
                    exc,
                )
        # WFD RTSP advertises a fixed client_rtp_ports source port; sinks often
        # drop RTP that does not come from that port.
        if self._bind_port:
            try:
                self._sock.bind((self._bind_ip or "0.0.0.0", self._bind_port))
            except OSError as exc:
                self._sock.close()
                raise OSError(
                    f"LPCM muxer could not bind RTP source port {self._bind_port}: {exc}"
                ) from exc
        self._rtp    = _RTPFramer()
        self._running = False
        self._audio_clock = LPCMAudioClock()
        self.udp_send_failures: int = 0

        # Continuity counters (mutable lists so helpers can mutate in-place)
        self._cc_pat = [0]
        self._cc_pmt = [0]
        self._cc_pcr = [0]
        self._cc_vid = [0]
        self._cc_aud = [0]

        self._fps = int(fps) if int(fps or 60) > 0 else 60
        # 100 ms program lead (PROGRAM_LEAD_90K). Six pictures at 60 fps.
        # A blocking put froze vah264enc, so a full queue returns immediately.
        self._drop_until_idr = False
        self._video_q: queue.Queue = queue.Queue(maxsize=max(2, self._fps // 10))
        # Audio is a 20 ms FIFO read on the program clock. See LPCMAudioClock.

        self._video_pipeline = None
        self._audio_pipeline = None
        self._mux_thread: Optional[threading.Thread] = None
        self._audio_thread: Optional[threading.Thread] = None
        self._send_lock = threading.Lock()
        self._on_audio_dry = None
        self._audio_dry_fired = False

        # Public stats — read from outside for monitoring/tests
        self.frames_sent: int = 0
        self.frames_dropped_video: int = 0
        self.audio_frames_sent: int = 0
        # PCR and both presentation timestamps share this 90 kHz clock.
        # Audio PTS is the PCR step itself. The FIFO absorbs capture-clock
        # error, so drift does not move the timestamps.
        self._pcr_90k: int = 0
        self._clock_origin_ns: Optional[int] = None
        self._gst_origin_ns: Optional[int] = None
        self._last_video_pts: Optional[int] = None
        self._video_pts_ns0: Optional[int] = None
        self.audio_chunks_dropped: int = 0
        self.video_frames_dropped_late: int = 0
        self.audio_aus_discarded: int = 0
        # PCR jitter tracking (ms); updated each frame
        self.pcr_jitter_last_ms: float = 0.0
        self.pcr_jitter_max_ms: float = 0.0
        self._last_psi_mono: float = 0.0

    # === GStreamer pipeline helpers ===========================================

    def _make_video_pipeline(self, pipeline_str: str):
        try:
            import gi
            gi.require_version("Gst", "1.0")
            from gi.repository import Gst, GLib
            Gst.init(None)
        except Exception as e:
            raise RuntimeError(f"GStreamer not available: {e}")

        pipe = Gst.parse_launch(pipeline_str)
        sink = pipe.get_by_name("sink")
        if sink is None:
            raise RuntimeError("Video pipeline must contain appsink named 'sink'")
        sink.set_property("emit-signals", True)
        sink.set_property("max-buffers", 1)
        sink.set_property("drop", True)

        def _on_sample(appsink):
            sample = appsink.emit("pull-sample")
            if sample is None:
                return Gst.FlowReturn.OK
            buf = sample.get_buffer()
            ok, mapinfo = buf.map(Gst.MapFlags.READ)
            if ok:
                pts_ns = buf.pts if buf.pts != Gst.CLOCK_TIME_NONE else 0
                frame = (bytes(mapinfo.data), pts_ns)
                self._enqueue_video(frame)
                buf.unmap(mapinfo)
            return Gst.FlowReturn.OK

        sink.connect("new-sample", _on_sample)
        return pipe

    def _make_audio_pipeline(self, pipeline_str: str):
        try:
            import gi
            gi.require_version("Gst", "1.0")
            from gi.repository import Gst
        except Exception as e:
            raise RuntimeError(f"GStreamer not available: {e}")

        pipe = Gst.parse_launch(pipeline_str)
        sink = pipe.get_by_name("sink")
        if sink is None:
            raise RuntimeError("Audio pipeline must contain appsink named 'sink'")
        sink.set_property("emit-signals", True)
        sink.set_property("max-buffers", 32)
        # Do not drop here. A dropped buffer splices PCM and the dongle
        # hears a click. The mux queue drop-oldest path skips PTS instead.
        sink.set_property("drop", False)

        def _on_sample(appsink):
            sample = appsink.emit("pull-sample")
            if sample is None:
                return Gst.FlowReturn.OK
            buf = sample.get_buffer()
            ok, mapinfo = buf.map(Gst.MapFlags.READ)
            if ok:
                self._enqueue_audio(bytes(mapinfo.data))
                buf.unmap(mapinfo)
            return Gst.FlowReturn.OK

        sink.connect("new-sample", _on_sample)
        return pipe

    # === Mux loop =============================================================

    def _ns_to_90k(self, ns: int) -> int:
        return ns_to_90k(ns) & PTS_MASK

    def _note_program_clock(self) -> int:
        now_ns = time.monotonic_ns()
        if self._clock_origin_ns is None:
            self._clock_origin_ns = now_ns
        pcr = ns_to_90k(now_ns - self._clock_origin_ns) & PTS_MASK
        self._pcr_90k = pcr
        return pcr

    def _video_pts_for_ns(self, pts_ns: int) -> Optional[int]:
        """Stamp a picture from its capture timestamp on the frame grid.

        Audio access units already advance in real time. Spacing every
        accepted picture by one frame makes video fall behind whenever the
        encoder delivers fewer than 60 pictures a second, and the sink plays
        the sound ahead of the picture. A dropped frame is a gap on this
        grid. A timestamp that lands on the same slot still keeps the
        picture, one frame later, so a bunched pair does not punch a hole.
        """
        step = video_frame_ticks(self._fps)
        if self._last_video_pts is None or self._video_pts_ns0 is None:
            self._video_pts_ns0 = int(pts_ns)
            self._last_video_pts = PROGRAM_LEAD_90K
            return self._last_video_pts
        delta = ns_to_90k(max(0, int(pts_ns) - self._video_pts_ns0))
        quant = quantize_video_delta(delta, self._fps)
        pts = (PROGRAM_LEAD_90K + quant) & PTS_MASK
        if pts <= self._last_video_pts:
            pts = (self._last_video_pts + step) & PTS_MASK
        self._last_video_pts = pts
        return pts

    def _revive_socket(self) -> None:
        """Recreate the RTP UDP socket after EBADF / close races during rebind."""
        import errno as _errno

        old = self._sock
        self._sock = None
        try:
            if old is not None:
                old.close()
        except OSError:
            pass
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        iface = getattr(self, "_bind_iface", None)
        if iface:
            try:
                sock.setsockopt(
                    socket.SOL_SOCKET,
                    socket.SO_BINDTODEVICE,
                    iface.encode("utf-8") + b"\0",
                )
            except OSError as exc:
                log.warning("SO_BINDTODEVICE revive(%s) failed: %s", iface, exc)
        local_port = getattr(self, "_bind_port", None)
        local_ip = getattr(self, "_bind_ip", None)
        if local_port:
            try:
                sock.bind((local_ip or "0.0.0.0", int(local_port)))
            except OSError as exc:
                sock.close()
                log.error("LPCM muxer socket revive bind failed: %s", exc)
                return
        self._sock = sock
        log.warning("LPCM muxer RTP socket revived after send failure")

    def _send(self, ts_packets: list[bytes]) -> bool:
        """Send RTP. Returns False if the UDP socket is dead (caller should not
        count the frame as delivered).

        Video and audio each have a thread. One lock keeps the shared RTP
        sequence and the socket in order.
        """
        if not ts_packets:
            return True
        with self._send_lock:
            if self._sock is None:
                return False
            raw = b"".join(ts_packets)
            ok = True
            for pkt in self._rtp.frame(raw):
                try:
                    self._sock.sendto(pkt, self._dest)
                except OSError as e:
                    log.warning("UDP send error: %s", e)
                    ok = False
                    # EBADF: stop() closed under us, or fd recycled mid-rebind.
                    if getattr(e, "errno", None) in (9, 1009):  # EBADF
                        self._revive_socket()
                    break
            return ok

    def _coalesce_late_video(
        self, frame: tuple[bytes, int], jitter_ms: float
    ) -> Optional[tuple[bytes, int]]:
        """On a late wakeup, send the newest picture and drop the backlog.

        The capture process stays up. Later pictures are not held for an
        IDR. Latching that wait froze the sink when wakeups were late as
        a steady state.
        """
        if jitter_ms < LATE_VIDEO_JITTER_MS:
            return frame
        newest = frame
        dropped = 0
        while True:
            try:
                newest = self._video_q.get_nowait()
                dropped += 1
            except queue.Empty:
                break
        if dropped:
            self.frames_dropped_video += dropped
            log.warning(
                "late video wakeup (%.0f ms); kept the newest picture, dropped %d",
                jitter_ms,
                dropped,
            )
        return newest

    def _enqueue_video(self, frame: tuple[bytes, int]) -> None:
        """Hold pictures for the 100 ms lead. Never block the encoder.

        A picture that does not fit means the queued P-frames no longer
        form a decodable run. Drop them, and every following non-IDR
        access unit, until the next IDR.
        """
        if self._drop_until_idr:
            if not _au_has_idr(frame[0]):
                self.frames_dropped_video += 1
                return
            self._drop_until_idr = False
        try:
            self._video_q.put_nowait(frame)
            return
        except queue.Full:
            pass
        self._drop_until_idr = True
        discarded = 0
        try:
            while True:
                self._video_q.get_nowait()
                discarded += 1
        except queue.Empty:
            pass
        self.frames_dropped_video += discarded
        if _au_has_idr(frame[0]):
            self._drop_until_idr = False
            try:
                self._video_q.put_nowait(frame)
                return
            except queue.Full:
                pass
        self.frames_dropped_video += 1

    def _enqueue_audio(self, pcm: bytes) -> None:
        self._audio_clock.push(pcm)
        self.audio_chunks_dropped = self._audio_clock.frames_dropped

    def _drain_audio_packets(self) -> list[bytes]:
        """Return TS packets for the access units the program clock is due."""
        # A process that still has the old queue feeds it into the clock.
        pending = getattr(self, "_audio_q", None)
        if pending is not None:
            try:
                while True:
                    self._audio_clock.push(pending.get_nowait())
            except queue.Empty:
                pass
        out: list[bytes] = []
        for aud_pts_90k, body, discont in self._audio_clock.pull(self._pcr_90k):
            out += _packetize_pes(
                PID_AUD, PES_SID_AUDIO, aud_pts_90k,
                WFD_LPCM_HEADER + body, self._cc_aud,
                stuffing=LPCM_PES_STUFFING,
                discontinuity=discont,
            )
            self.audio_frames_sent += 1
        self.audio_chunks_dropped = self._audio_clock.frames_dropped
        return out

    def _maybe_psi(self, now: float, force: bool = False) -> list[bytes]:
        """PAT/PMT/PCR about every 100 ms, from the program clock."""
        out: list[bytes] = []
        if not force and self._last_psi_mono and (now - self._last_psi_mono) < 0.1:
            return out
        self._last_psi_mono = now
        pcr_90k = self._pcr_90k & PTS_MASK
        out.append(_build_pat(self._cc_pat[0]))
        self._cc_pat[0] = (self._cc_pat[0] + 1) & 0x0F
        out.append(_build_pmt(self._cc_pmt[0]))
        self._cc_pmt[0] = (self._cc_pmt[0] + 1) & 0x0F
        out.append(_pcr_packet(pcr_90k, self._cc_pcr[0]))
        self._cc_pcr[0] = (self._cc_pcr[0] + 1) & 0x0F
        return out

    def _mux_loop(self) -> None:
        log.info("WFDLPCMMuxer mux loop started → %s:%d", *self._dest)

        # Keep the packet thread ahead of the raw-capture copy when the
        # machine is busy. A 30 ms stall is an audible audio cut.
        try:
            os.nice(-10)
        except OSError:
            pass

        # Disable GC inside the mux thread to avoid unpredictable pauses mid-packet.
        gc.disable()

        frame_counter = 0
        prev_send_time: float = time.monotonic()

        try:
            while self._running:
                # Manual gen-0 GC at a safe point between packets.
                if frame_counter % 60 == 0 and frame_counter > 0:
                    gc.collect(0)

                # Wait for next video frame
                have_video = False
                vid_data = b""
                vid_pts_ns = 0
                try:
                    vid_data, vid_pts_ns = self._video_q.get(timeout=0.02)
                    have_video = True
                except queue.Empty:
                    pass

                now = time.monotonic()
                if self._clock_origin_ns is None:
                    if not have_video:
                        # Samples stay in the FIFO until PCR exists. The
                        # clock assigns their timestamps from that PCR.
                        continue
                    prev_send_time = now
                    self._last_psi_mono = 0.0

                self._note_program_clock()
                if have_video:
                    frame_interval_ms = 1000.0 / float(self._fps or 60)
                    actual_delta_ms = (now - prev_send_time) * 1000.0
                    jitter_ms = abs(actual_delta_ms - frame_interval_ms)
                    self.pcr_jitter_last_ms = jitter_ms
                    if jitter_ms > self.pcr_jitter_max_ms:
                        self.pcr_jitter_max_ms = jitter_ms
                    prev_send_time = now

                    kept = self._coalesce_late_video(
                        (vid_data, vid_pts_ns), jitter_ms
                    )
                    if kept is None:
                        have_video = False
                    else:
                        vid_data, vid_pts_ns = kept
                if have_video:
                    pts_90k = self._video_pts_for_ns(vid_pts_ns)
                    ts_out: list[bytes] = []
                    ts_out += self._maybe_psi(now)
                    if pts_90k is None:
                        n = self.video_frames_dropped_late
                        if n == 1 or n % 250 == 0:
                            log.warning(
                                "dropped late or duplicate video picture (%d)",
                                n,
                            )
                        if ts_out and not self._send(ts_out):
                            self.udp_send_failures += 1
                    else:
                        ts_out += _packetize_pes(
                            PID_VID, PES_SID_VIDEO, pts_90k,
                            vid_data, self._cc_vid,
                        )
                        frame_counter += 1
                        if self._send(ts_out):
                            self.frames_sent += 1
                        else:
                            self.udp_send_failures += 1
                else:
                    psi = self._maybe_psi(now)
                    if psi:
                        if not self._send(psi):
                            self.udp_send_failures += 1

        finally:
            gc.enable()

        log.info("WFDLPCMMuxer mux loop stopped")

    def _audio_loop(self) -> None:
        """Send LPCM on a 10 ms clock. Video queue waits do not delay it."""
        try:
            os.nice(-10)
        except OSError:
            pass
        next_deadline = time.monotonic()
        try:
            while self._running:
                next_deadline += 0.01
                delay = next_deadline - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                else:
                    next_deadline = time.monotonic()
                if self._clock_origin_ns is None:
                    continue
                self._note_program_clock()
                aud_out = self._drain_audio_packets()
                if aud_out:
                    self._audio_dry_fired = False
                    if not self._send(aud_out):
                        self.udp_send_failures += 1
                else:
                    self._maybe_restart_audio_capture()
        finally:
            log.info("WFDLPCMMuxer audio loop stopped")

    def _maybe_restart_audio_capture(self) -> None:
        """pw-cat can wedge while the encoder is fine. Restart only that."""
        if self.audio_frames_sent <= 0 and self._audio_clock._next_au is None:
            return
        if self._audio_clock.level_frames() >= LPCM_SAMPLES_PER_AU:
            return
        idle_ns = time.monotonic_ns() - _AUDIO_PUSH_NS.get(id(self._audio_clock), 0)
        if idle_ns < 1_000_000_000:
            return
        if self._audio_dry_fired:
            return
        callback = self._on_audio_dry
        if callback is None:
            return
        self._audio_dry_fired = True
        log.warning("LPCM audio capture silent for 1s; restarting pw-cat only")
        try:
            callback()
        except Exception as exc:  # noqa: BLE001
            log.warning("pw-cat restart failed: %s", exc)

    # ── Public API ──

    def start(self, video_pipeline: str, audio_pipeline: str) -> None:
        self._running = True

        try:
            self._video_pipeline = self._make_video_pipeline(video_pipeline)
            self._audio_pipeline = self._make_audio_pipeline(audio_pipeline)
        except Exception as e:
            self._running = False
            raise

        self._mux_thread = threading.Thread(
            target=self._mux_loop, name="WFDLPCMMuxer", daemon=True)
        self._audio_thread = threading.Thread(
            target=self._audio_loop, name="WFDLPCMAudio", daemon=True)
        self._mux_thread.start()
        self._audio_thread.start()

        self._video_pipeline.set_state(
            __import__("gi").repository.Gst.State.PLAYING)
        self._audio_pipeline.set_state(
            __import__("gi").repository.Gst.State.PLAYING)

        log.info("WFDLPCMMuxer started (video + audio pipelines running)")

    def stop(self) -> None:
        self._running = False

        try:
            import gi
            from gi.repository import Gst
            if self._video_pipeline:
                self._video_pipeline.set_state(Gst.State.NULL)
            if self._audio_pipeline:
                self._audio_pipeline.set_state(Gst.State.NULL)
        except Exception:
            pass

        if self._audio_thread:
            self._audio_thread.join(timeout=2.0)
        if self._mux_thread:
            self._mux_thread.join(timeout=3.0)
            if self._mux_thread.is_alive():
                log.error(
                    "WFDLPCMMuxer mux thread still alive after join; "
                    "closing socket to unblock"
                )

        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        log.info("WFDLPCMMuxer stopped")


# ─────────────────────────── Pipeline string helpers ─────────────────────────

def make_video_pipeline(node_id: int, width: int, height: int,
                        fps_n: int, fps_d: int, bitrate_kbps: int) -> str:
    """
    Build a GStreamer pipeline string for H.264 capture via PipeWire.
    """
    caps = (f"video/x-raw,width={width},height={height},"
            f"framerate={fps_n}/{fps_d}")
    return (
        f"pipewiresrc target-object={node_id} ! "
        f"{caps} ! "
        f"videoconvert ! "
        f"x264enc tune=zerolatency bitrate={bitrate_kbps} speed-preset=ultrafast "
        f"key-int-max={fps_n} ! "
        f"video/x-h264,stream-format=byte-stream,alignment=au ! "
        f"appsink name=sink"
    )


def make_audio_pipeline(node_id: int) -> str:
    """
    Build a GStreamer pipeline string for S16BE 48kHz stereo capture via PipeWire.
    """
    return (
        f"pipewiresrc target-object={node_id} ! "
        f"audioconvert ! "
        f"audioresample ! "
        f"audio/x-raw,format=S16BE,rate=48000,channels=2,layout=interleaved ! "
        f"appsink name=sink"
    )
