"""WFD LPCM framing — Wi-Fi Display contract (AOSP-inspired, Linux muxer)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(ROOT))

from drivers.wfd_lpcm_mux import (  # noqa: E402
    AUDIO_AU_TICKS,
    AUDIO_FIFO_CAP_FRAMES,
    AUDIO_FIFO_TARGET_FRAMES,
    AUDIO_RATIO_PPM,
    AVC_VIDEO_DESCRIPTOR,
    LPCM_ES_DESCRIPTOR,
    LPCM_FRAME_BYTES,
    LPCM_PCM_BYTES_PER_PES,
    LPCM_SAMPLES_PER_AU,
    LPCMAudioClock,
    LPCMAudioPacker,
    PID_VID,
    PROGRAM_LEAD_90K,
    STREAM_TYPE_LPCM,
    WFD_LPCM_HEADER,
    WFDLPCMMuxer,
    _au_has_idr,
    _build_pmt,
    _pcr_packet,
    ns_to_90k,
    quantize_video_delta,
    video_frame_ticks,
)


class TestWFDLPCMFraming(unittest.TestCase):
    def test_wfd_lpcm_header_48k_stereo_16bit(self):
        self.assertEqual(WFD_LPCM_HEADER, bytes([0xA0, 0x06, 0x00, 0x11]))
        self.assertEqual(LPCM_PCM_BYTES_PER_PES, 1920)

    def test_packer_emits_only_full_access_units(self):
        packer = LPCMAudioPacker()
        self.assertEqual(packer.feed(bytes(960)), [])
        out = packer.feed(bytes(960))
        self.assertEqual(len(out), 1)
        payload, frame_index = out[0]
        self.assertEqual(frame_index, 0)
        self.assertEqual(payload[:4], WFD_LPCM_HEADER)
        self.assertEqual(len(payload), 4 + LPCM_PCM_BYTES_PER_PES)

    def test_packer_multiple_aus_sample_index(self):
        packer = LPCMAudioPacker()
        out = packer.feed(bytes(LPCM_PCM_BYTES_PER_PES * 2 + 100))
        self.assertEqual(len(out), 2)
        self.assertTrue(all(x[0][:4] == WFD_LPCM_HEADER for x in out))
        frames_per = LPCM_PCM_BYTES_PER_PES // 4
        self.assertEqual(out[0][1], 0)
        self.assertEqual(out[1][1], frames_per)
        self.assertTrue(packer.feed(bytes(LPCM_PCM_BYTES_PER_PES - 100)))
        self.assertEqual(packer.feed(b""), [])

    def test_packer_skip_frames_advances_sample_clock(self):
        packer = LPCMAudioPacker()
        packer.skip_frames(480)
        out = packer.feed(bytes(LPCM_PCM_BYTES_PER_PES))
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0][1], 480)

    def test_pmt_matches_aosp_layout(self):
        pmt = _build_pmt(0)
        self.assertIn(bytes([STREAM_TYPE_LPCM]), pmt)
        self.assertIn(LPCM_ES_DESCRIPTOR, pmt)
        self.assertIn(AVC_VIDEO_DESCRIPTOR, pmt)
        # Video elementary PID 0x1011 (AOSP), not 0x1000.
        self.assertEqual(PID_VID, 0x1011)
        self.assertIn(bytes([0xE0 | ((PID_VID >> 8) & 0x1F), PID_VID & 0xFF]), pmt)

    def test_pcr_packet_is_adaptation_only(self):
        pkt = _pcr_packet(90_000)
        self.assertEqual(len(pkt), 188)
        self.assertEqual(pkt[0], 0x47)
        # PID 0x1000
        self.assertEqual(((pkt[1] & 0x1F) << 8) | pkt[2], 0x1000)
        # adaptation_field_control == 0b10 (adaptation only)
        self.assertEqual((pkt[3] >> 4) & 0x3, 0x2)
        # Continuity counter is the low nibble and must advance per packet.
        self.assertEqual(pkt[3] & 0x0F, 0)
        nxt = _pcr_packet(180_000, continuity=1)
        self.assertEqual(nxt[3] & 0x0F, 1)


class TestProgramClock(unittest.TestCase):
    def test_ns_to_90k_is_exact(self):
        self.assertEqual(ns_to_90k(1_000_000_000), 90_000)
        self.assertEqual(ns_to_90k(16_666_667), 1500)
        self.assertEqual(video_frame_ticks(60), 1500)

    def test_video_delta_snaps_to_frame_grid(self):
        self.assertEqual(quantize_video_delta(0, 60), 0)
        self.assertEqual(quantize_video_delta(200, 60), 0)
        self.assertEqual(quantize_video_delta(1500, 60), 1500)
        self.assertEqual(quantize_video_delta(1600, 60), 1500)
        self.assertEqual(quantize_video_delta(3000, 60), 3000)

    def _muxer(self):
        return WFDLPCMMuxer("127.0.0.1", 9, fps=60)

    def test_au_idr_is_nal_type_5(self):
        self.assertTrue(_au_has_idr(b"\x00\x00\x00\x01\x65\x00"))
        self.assertTrue(_au_has_idr(b"\x00\x00\x01\x65\x00"))
        self.assertFalse(_au_has_idr(b"\x00\x00\x00\x01\x41\x00"))
        self.assertFalse(_au_has_idr(b"\x00\x00\x00\x01\x67\x00"))

    def test_overflow_drops_until_idr(self):
        m = self._muxer()
        self.assertEqual(m._video_q.maxsize, 6)
        pframe = b"\x00\x00\x00\x01\x41\x00"
        for i in range(6):
            m._enqueue_video((pframe, i))
        self.assertEqual(m.frames_dropped_video, 0)
        self.assertFalse(m._drop_until_idr)
        m._enqueue_video((pframe, 6))
        self.assertTrue(m._drop_until_idr)
        self.assertTrue(m._video_q.empty())
        self.assertEqual(m.frames_dropped_video, 7)
        m._enqueue_video((pframe, 7))
        self.assertEqual(m.frames_dropped_video, 8)
        self.assertTrue(m._video_q.empty())
        m._enqueue_video((b"\x00\x00\x00\x01\x65\x88", 8))
        self.assertFalse(m._drop_until_idr)
        self.assertEqual(m._video_q.get_nowait()[1], 8)

    def test_video_pts_advances_one_frame_even_when_capture_bunches(self):
        m = self._muxer()
        m._pcr_90k = 50_000
        first = m._video_pts_for_ns(0)
        # Same millisecond, then many seconds later. Both are real pictures.
        second = m._video_pts_for_ns(1_000)
        third = m._video_pts_for_ns(5_000_000_000)
        self.assertEqual(first, PROGRAM_LEAD_90K)
        self.assertEqual(second, first + 1500)
        # Five seconds of capture time is a gap, not another single frame.
        # That keeps video on the same clock as real-time audio.
        self.assertEqual(third, first + 450_000)
        self.assertEqual(m.video_frames_dropped_late, 0)

    def _tone(self, frames: int, start: int = 0) -> bytes:
        import array
        import sys
        samples = array.array("h", [0]) * (frames * 2)
        for i in range(frames):
            samples[2 * i] = (start + i) % 20000
            samples[2 * i + 1] = -((start + i) % 20000)
        if sys.byteorder == "little":
            samples.byteswap()
        return samples.tobytes()

    def test_audio_waits_for_prefill_then_locks_to_pcr(self):
        clock = LPCMAudioClock()
        short = self._tone(AUDIO_FIFO_TARGET_FRAMES - 1)
        clock.push(short)
        self.assertEqual(clock.pull(0), [])
        clock.push(self._tone(1, start=AUDIO_FIFO_TARGET_FRAMES - 1))
        aus = clock.pull(0)
        self.assertEqual(len(aus), 1)
        pts, body, discont = aus[0]
        self.assertEqual(pts, PROGRAM_LEAD_90K)
        self.assertEqual(len(body), LPCM_PCM_BYTES_PER_PES)
        self.assertTrue(discont)
        # The same PCR step does not emit another unit.
        self.assertEqual(clock.pull(0), [])
        # The next PCR step is the next grid point, with no new hole.
        nxt = clock.pull(AUDIO_AU_TICKS)
        self.assertEqual(len(nxt), 1)
        self.assertEqual(nxt[0][0] - pts, AUDIO_AU_TICKS)
        self.assertFalse(nxt[0][2])

    def test_audio_ratio_one_copies_samples(self):
        clock = LPCMAudioClock()
        clock.push(self._tone(AUDIO_FIFO_TARGET_FRAMES))
        # At the target level the steer is zero, so the first unit is a copy.
        _pts, body, _dis = clock.pull(0)[0]
        import array
        import sys
        got = array.array("h")
        got.frombytes(body)
        if sys.byteorder == "little":
            got.byteswap()
        self.assertEqual(list(got[:8]), [0, 0, 1, -1, 2, -2, 3, -3])

    def test_slow_capture_clock_stays_on_the_program_grid(self):
        clock = LPCMAudioClock()
        clock.push(self._tone(AUDIO_FIFO_TARGET_FRAMES))
        pcr = 0
        last = None
        holes = 0
        for _ in range(8_000):
            # ~50 ppm more program time than samples pushed.
            clock.push(self._tone(LPCM_SAMPLES_PER_AU))
            pcr += 900.045
            for pts, _body, discont in clock.pull(int(pcr)):
                self.assertEqual(pts % AUDIO_AU_TICKS, 0)
                if last is not None:
                    self.assertEqual(pts - last, AUDIO_AU_TICKS)
                last = pts
                due = (
                    (int(pcr) + PROGRAM_LEAD_90K) // AUDIO_AU_TICKS
                ) * AUDIO_AU_TICKS
                self.assertLessEqual(pts, due)
                self.assertGreater(pts, due - 2 * AUDIO_AU_TICKS)
                if discont:
                    holes += 1
        self.assertIsNotNone(last)
        self.assertEqual(holes, 1)  # the lock-in flag only
        level = clock.level_frames()
        self.assertGreater(level, LPCM_SAMPLES_PER_AU)
        self.assertLess(level, AUDIO_FIFO_CAP_FRAMES)

    def test_short_stall_keeps_the_timeline(self):
        clock = LPCMAudioClock()
        clock.push(self._tone(AUDIO_FIFO_TARGET_FRAMES))
        first = clock.pull(0)
        self.assertEqual(len(first), 1)
        clock.pull(AUDIO_AU_TICKS)
        # 100 ms ahead of the samples we have. That is a scheduling
        # stall, not a dead capture, so the timeline stays put.
        stalled = clock.pull(10 * AUDIO_AU_TICKS)
        self.assertEqual(stalled, [])
        self.assertFalse(clock._discontinuity)
        clock.push(self._tone(AUDIO_FIFO_TARGET_FRAMES))
        again = clock.pull(10 * AUDIO_AU_TICKS)
        self.assertGreaterEqual(len(again), 1)
        self.assertFalse(again[0][2])
        self.assertEqual(again[0][0], first[0][0] + 2 * AUDIO_AU_TICKS)
        self.assertLess(clock._ratio(8), 1.0)

    def test_stall_past_the_lead_resyncs_onto_pcr(self):
        from drivers.wfd_lpcm_mux import AUDIO_RESYNC_LATE_AUS

        clock = LPCMAudioClock()
        clock.push(self._tone(AUDIO_FIFO_TARGET_FRAMES))
        first = clock.pull(0)
        clock.pull(AUDIO_AU_TICKS)
        # Fresh samples, so this is not a dead capture. The gap is past
        # the lead, which is the underrun the sink does not leave on its own.
        pcr = (AUDIO_RESYNC_LATE_AUS + 5) * AUDIO_AU_TICKS
        clock.push(self._tone(AUDIO_FIFO_TARGET_FRAMES))
        again = clock.pull(pcr)
        self.assertEqual(len(again), 1)
        self.assertTrue(again[0][2])
        due = (
            (pcr + PROGRAM_LEAD_90K) // AUDIO_AU_TICKS
        ) * AUDIO_AU_TICKS
        self.assertEqual(again[0][0], due)
        self.assertGreater(again[0][0], first[0][0] + AUDIO_AU_TICKS)
        self.assertNotEqual(again[0][1], bytes(LPCM_PCM_BYTES_PER_PES))

    def test_dead_capture_rejoins_pcr(self):
        from drivers.wfd_lpcm_mux import AUDIO_REJOIN_LATE_AUS

        clock = LPCMAudioClock()
        clock.push(self._tone(AUDIO_FIFO_TARGET_FRAMES))
        first = clock.pull(0)
        clock.pull(AUDIO_AU_TICKS)
        pcr = (AUDIO_REJOIN_LATE_AUS + 30) * AUDIO_AU_TICKS
        from drivers.wfd_lpcm_mux import _AUDIO_PUSH_NS

        _AUDIO_PUSH_NS[id(clock)] = 0
        missed = clock.pull(pcr)
        self.assertEqual(missed, [])
        clock.push(self._tone(AUDIO_FIFO_TARGET_FRAMES))
        again = clock.pull(pcr)
        self.assertEqual(len(again), 1)
        self.assertTrue(again[0][2])
        self.assertGreater(again[0][0], first[0][0] + AUDIO_AU_TICKS)
        self.assertNotEqual(again[0][1], bytes(LPCM_PCM_BYTES_PER_PES))

    def test_on_time_video_keeps_its_place_in_the_queue(self):
        pframe = b"\x00\x00\x00\x01\x41\x00"
        m = self._muxer()
        m._video_q.put((pframe, 2))
        kept = m._coalesce_late_video((pframe, 1), 5.0)
        self.assertEqual(kept[1], 1)
        self.assertEqual(m._video_q.qsize(), 1)
        self.assertFalse(m._drop_until_idr)

    def test_late_video_wakeup_keeps_the_newest_picture(self):
        pframe = b"\x00\x00\x00\x01\x41\x00"
        idr = b"\x00\x00\x00\x01\x65\x88"
        m = self._muxer()
        m._video_q.put((idr, 2))
        m._video_q.put((pframe, 3))
        kept = m._coalesce_late_video((pframe, 1), 80.0)
        self.assertEqual(kept[1], 3)
        self.assertFalse(m._drop_until_idr)
        self.assertEqual(m.frames_dropped_video, 2)
        self.assertTrue(m._video_q.empty())
        m._enqueue_video((pframe, 4))
        self.assertEqual(m._video_q.get_nowait()[1], 4)

    def test_audio_dry_restarts_pw_cat_once_while_samples_are_absent(self):
        from drivers.wfd_lpcm_mux import _AUDIO_PUSH_NS

        m = self._muxer()
        fired = []
        m._on_audio_dry = lambda: fired.append("pw-cat")
        m.audio_frames_sent = 10
        _AUDIO_PUSH_NS[id(m._audio_clock)] = 0
        m._maybe_restart_audio_capture()
        m._maybe_restart_audio_capture()
        self.assertEqual(fired, ["pw-cat"])
        _AUDIO_PUSH_NS[id(m._audio_clock)] = 10**18
        m._audio_dry_fired = False
        m._maybe_restart_audio_capture()
        self.assertEqual(fired, ["pw-cat"])

    def test_over_cap_drops_oldest_and_marks_discontinuity(self):
        clock = LPCMAudioClock()
        clock.push(self._tone(AUDIO_FIFO_CAP_FRAMES + LPCM_SAMPLES_PER_AU))
        self.assertLessEqual(clock.level_frames(), AUDIO_FIFO_TARGET_FRAMES + 1)
        self.assertGreater(clock.frames_dropped, 0)
        aus = clock.pull(0)
        self.assertEqual(len(aus), 1)
        self.assertTrue(aus[0][2])
        self.assertLess(aus[0][0], AUDIO_RATIO_PPM * 100)

    def test_full_fifo_consumes_faster_than_a_low_one(self):
        fat = LPCMAudioClock()
        fat.push(self._tone(AUDIO_FIFO_TARGET_FRAMES * 3))
        thin = LPCMAudioClock()
        thin.push(self._tone(AUDIO_FIFO_TARGET_FRAMES))
        # One extra frame so the thin clock can still emit at a ratio under 1.
        thin.push(self._tone(2, start=AUDIO_FIFO_TARGET_FRAMES))
        self.assertGreater(fat._ratio(), 1.0)
        # Drain the thin clock down near one access unit, where the steer
        # is negative and an emit still has a sample to interpolate.
        thin.pull(0)
        self.assertLess(thin._ratio(), 1.0)

    def test_short_ts_packet_uses_adaptation_stuffing(self):
        from drivers.wfd_lpcm_mux import _ts_packet

        pkt = _ts_packet(0x1011, b"\x00\x00\x01\xe0" + b"\x11" * 20, pusi=True)
        self.assertEqual(len(pkt), 188)
        afc = (pkt[3] >> 4) & 0x3
        self.assertEqual(afc, 0x3)  # adaptation + payload
        adapt_len = pkt[4]
        # Stuffing after adaptation must be 0xFF, not mistaken PES payload.
        self.assertTrue(all(b == 0xFF for b in pkt[5 + 1 : 5 + adapt_len]))


if __name__ == "__main__":
    unittest.main()
