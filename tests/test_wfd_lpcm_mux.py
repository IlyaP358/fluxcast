"""Byte-level tests for the WFD LPCM muxer (#207).

Everything in `_wfd_lpcm_mux` below the RTP framer is deterministic: a given
input has to produce one exact MPEG-TS byte sequence, because that is what a
Microsoft Wireless Display Adapter reads. These tests pin those sequences
against the layout in ISO 13818-1 rather than against the implementation, so a
change in the muxer has to keep producing the same wire format.
"""

import os
import sys
import unittest
import zlib

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from drivers.wfd_lpcm_mux import (  # noqa: E402
    PID_AUD,
    PID_PAT,
    PID_PCR,
    PID_PMT,
    PID_VID,
    PMT_PROG_NUM,
    PES_SID_AUDIO,
    PES_SID_VIDEO,
    STREAM_TYPE_H264,
    STREAM_TYPE_LPCM,
    TS_PACKET_SIZE,
    TS_SYNC,
    WIDI_LPCM_HEADER,
    _build_pat,
    _build_pmt,
    _crc32_mpeg,
    _packetize_pes,
    _pcr_adaptation,
    _pes_header,
    _ts_packet,
    make_audio_pipeline,
)


def pid_of(packet):
    return ((packet[1] & 0x1F) << 8) | packet[2]


def pes_timestamp(header, offset=9):
    """Decode the 33-bit PTS/DTS that starts at `offset`, per ISO 13818-1."""
    b = header[offset:offset + 5]
    return (
        (((b[0] >> 1) & 0x07) << 30)
        | (b[1] << 22)
        | ((b[2] >> 1) << 15)
        | (b[3] << 7)
        | (b[4] >> 1)
    )


class CRC32MPEGTest(unittest.TestCase):
    def test_matches_the_published_check_vector(self):
        self.assertEqual(_crc32_mpeg(b"123456789"), 0x0376E6E7)

    def test_empty_input_is_the_initial_register(self):
        self.assertEqual(_crc32_mpeg(b""), 0xFFFFFFFF)

    def test_is_not_crc32_zlib(self):
        # A section CRC that happens to be the zlib polynomial is a wrong CRC.
        self.assertNotEqual(_crc32_mpeg(b"123456789"), zlib.crc32(b"123456789"))


class TSPacketTest(unittest.TestCase):
    def test_always_188_bytes_starting_with_the_sync_byte(self):
        packet = _ts_packet(PID_AUD, b"\x01\x02\x03")
        self.assertEqual(len(packet), TS_PACKET_SIZE)
        self.assertEqual(packet[0], TS_SYNC)

    def test_header_names_the_pid(self):
        packet = _ts_packet(PID_AUD, b"x")
        self.assertEqual(pid_of(packet), PID_AUD)
        self.assertEqual(packet[:4], bytes([TS_SYNC, 0x11, 0x00, 0x10]))

    def test_pusi_is_set_only_when_asked(self):
        self.assertEqual(_ts_packet(PID_AUD, b"x", pusi=True)[1] & 0x40, 0x40)
        self.assertEqual(_ts_packet(PID_AUD, b"x")[1] & 0x40, 0x00)

    def test_continuity_counter_is_kept_in_four_bits(self):
        self.assertEqual(_ts_packet(PID_AUD, b"x", continuity=13)[3] & 0x0F, 13)
        self.assertEqual(_ts_packet(PID_AUD, b"x", continuity=0x1D)[3] & 0x0F, 13)

    def test_payload_starts_after_the_header(self):
        packet = _ts_packet(PID_AUD, b"payload", continuity=3)
        self.assertEqual(packet[4:11], b"payload")
        self.assertEqual(len(packet), TS_PACKET_SIZE)

    def test_adaptation_field_comes_before_the_payload(self):
        adaptation = bytes([0x10, 0xA5, 0x00])
        packet = _ts_packet(PID_VID, b"data", adaptation=adaptation)
        self.assertEqual(packet[3] & 0x30, 0x30)  # adaptation followed by payload
        length = packet[4]
        self.assertEqual(length, TS_PACKET_SIZE - 4 - 1 - 4)
        self.assertEqual(packet[5:8], adaptation)
        self.assertEqual(packet[5 + length:], b"data")

    def test_stuffing_is_zero_bytes(self):
        """Pins what ships: padding is 0x00, while ISO 13818-1 asks for 0xFF.

        Microsoft adapters have accepted this muxer with zero padding, so the value stays as it
        is until someone can test a change on real hardware.
        """
        self.assertEqual(_ts_packet(PID_AUD, b"payload")[11:], bytes(TS_PACKET_SIZE - 11))
        packet = _ts_packet(PID_VID, b"data", adaptation=bytes([0x10, 0xA5, 0x00]))
        self.assertEqual(packet[4], 179)  # adaptation_field_length, stuffing included
        self.assertEqual(packet[8:184], bytes(176))
        self.assertEqual(packet[184:], b"data")


class PATTest(unittest.TestCase):
    def test_is_one_packet_on_pid_zero(self):
        packet = _build_pat()
        self.assertEqual(len(packet), TS_PACKET_SIZE)
        self.assertEqual(pid_of(packet), PID_PAT)
        self.assertEqual(packet[1] & 0x40, 0x40)

    def test_points_at_the_pmt(self):
        packet = _build_pat()
        self.assertEqual(packet[4], 0x00)  # pointer_field
        section = packet[5:21]
        self.assertEqual(section[0], 0x00)  # table_id: PAT
        self.assertEqual(((section[1] & 0x0F) << 8) | section[2], 13)
        self.assertEqual(int.from_bytes(section[8:10], "big"), PMT_PROG_NUM)
        self.assertEqual(((section[10] & 0x1F) << 8) | section[11], PID_PMT)

    def test_crc_covers_the_section(self):
        packet = _build_pat()
        section = packet[5:21]
        self.assertEqual(_crc32_mpeg(section[:-4]), int.from_bytes(section[-4:], "big"))

    def test_continuity_only_changes_the_counter(self):
        zero = _build_pat()
        five = _build_pat(continuity=5)
        self.assertEqual(five[3] & 0x0F, 5)
        self.assertEqual(zero[:3] + zero[4:], five[:3] + five[4:])


class PMTTest(unittest.TestCase):
    def section(self):
        packet = _build_pmt()
        section_length = ((packet[6] & 0x0F) << 8) | packet[7]
        return packet, packet[5:5 + 3 + section_length]

    def test_declares_h264_and_wfd_lpcm(self):
        packet, section = self.section()
        self.assertEqual(pid_of(packet), PID_PMT)
        self.assertEqual(packet[1] & 0x40, 0x40)
        self.assertEqual(section[0], 0x02)  # table_id: PMT
        self.assertEqual(int.from_bytes(section[3:5], "big"), PMT_PROG_NUM)
        self.assertEqual(((section[8] & 0x1F) << 8) | section[9], PID_PCR)

        program_info_length = ((section[10] & 0x0F) << 8) | section[11]
        offset = 12 + program_info_length
        video = section[offset:offset + 5]
        audio = section[offset + 5:offset + 10]

        self.assertEqual(video[0], STREAM_TYPE_H264)
        self.assertEqual(((video[1] & 0x1F) << 8) | video[2], PID_VID)
        self.assertEqual(audio[0], STREAM_TYPE_LPCM)
        self.assertEqual(audio[0], 0x83)
        self.assertNotEqual(audio[0], 0x8B)  # Blu-ray LPCM, which GStreamer would emit
        self.assertEqual(((audio[1] & 0x1F) << 8) | audio[2], PID_AUD)

    def test_section_length_covers_every_byte_before_the_stuffing(self):
        packet, section = self.section()
        self.assertEqual(((section[1] & 0x0F) << 8) | section[2], 9 + 10 + 4)
        self.assertEqual(len(section), 3 + 9 + 10 + 4)
        self.assertEqual(len(packet[5 + len(section):]), TS_PACKET_SIZE - 5 - len(section))

    def test_crc_covers_the_section(self):
        _, section = self.section()
        self.assertEqual(_crc32_mpeg(section[:-4]), int.from_bytes(section[-4:], "big"))


class PCRAdaptationTest(unittest.TestCase):
    def test_is_a_flags_byte_and_six_pcr_bytes(self):
        adaptation = _pcr_adaptation(90_000)
        self.assertEqual(len(adaptation), 7)
        self.assertEqual(adaptation[0], 0x10)  # PCR_flag only

    def test_carries_the_base_clock_and_the_reserved_bits(self):
        for pcr in (0, 1, 90_000, 2 ** 33 - 1):
            raw = int.from_bytes(_pcr_adaptation(pcr)[1:], "big")
            self.assertEqual(raw >> 15, pcr)
            self.assertEqual((raw >> 9) & 0x3F, 0x3F)  # reserved
            self.assertEqual(raw & 0x1FF, 0)  # extension


class PESHeaderTest(unittest.TestCase):
    def test_video_headers_are_unbounded(self):
        header = _pes_header(PES_SID_VIDEO, 90_000, 1_000)
        self.assertEqual(header[:4], b"\x00\x00\x01\xE0")
        self.assertEqual(int.from_bytes(header[4:6], "big"), 0)
        self.assertEqual(len(header), 14)

    def test_audio_headers_declare_their_length(self):
        header = _pes_header(PES_SID_AUDIO, 90_000, 1_024)
        self.assertEqual(header[:4], b"\x00\x00\x01\xBD")
        self.assertEqual(int.from_bytes(header[4:6], "big"), 3 + 5 + 1_024)

    def test_marker_bits_and_flags(self):
        header = _pes_header(PES_SID_AUDIO, 90_000, 0)
        self.assertEqual(header[6], 0x80)  # marker bits
        self.assertEqual(header[7], 0x80)  # PTS only
        self.assertEqual(header[8], 5)
        self.assertEqual(header[9] >> 4, 0x2)
        for index in (9, 11, 13):
            self.assertEqual(header[index] & 0x01, 0x01, f"marker bit at {index}")

    def test_pts_survives_the_layout(self):
        for pts in (0, 1, 90_000, 2 ** 33 - 1):
            self.assertEqual(pes_timestamp(_pes_header(PES_SID_AUDIO, pts, 0)), pts)

    def test_dts_adds_five_bytes_and_switches_the_flags(self):
        header = _pes_header(PES_SID_AUDIO, 90_000, 0, dts_90k=87_000)
        self.assertEqual(header[7], 0xC0)
        self.assertEqual(header[8], 10)
        self.assertEqual(header[9] >> 4, 0x3)
        self.assertEqual(pes_timestamp(header), 90_000)
        self.assertEqual(pes_timestamp(header, 14), 87_000)


class PacketizePESTest(unittest.TestCase):
    def test_every_packet_is_full_and_the_stream_rebuilds(self):
        data = bytes(range(200))
        packets = _packetize_pes(PID_AUD, PES_SID_AUDIO, 0, data, [0])
        self.assertTrue(all(len(packet) == TS_PACKET_SIZE for packet in packets))
        self.assertGreater(len(packets), 1)
        rebuilt = b"".join(packet[4:] for packet in packets)
        header = _pes_header(PES_SID_AUDIO, 0, len(data))
        self.assertEqual(rebuilt[:len(header) + len(data)], header + data)

    def test_a_small_payload_fits_in_one_packet(self):
        packets = _packetize_pes(PID_AUD, PES_SID_AUDIO, 0, b"\x00" * 10, [0])
        self.assertEqual(len(packets), 1)

    def test_continuity_increments_and_wraps_in_the_list(self):
        cc = [15]
        packets = _packetize_pes(PID_AUD, PES_SID_AUDIO, 0, bytes(400), cc)
        self.assertEqual(
            [packet[3] & 0x0F for packet in packets],
            [(15 + index) % 16 for index in range(len(packets))],
        )
        self.assertEqual(cc[0], (15 + len(packets)) % 16)

    def test_only_the_first_packet_starts_a_unit(self):
        packets = _packetize_pes(PID_VID, PES_SID_VIDEO, 90_000, bytes(300), [0])
        self.assertEqual(bool(packets[0][1] & 0x40), True)
        self.assertEqual([bool(packet[1] & 0x40) for packet in packets[1:]], [False] * (len(packets) - 1))

    def test_the_first_packet_carries_the_pcr(self):
        packets = _packetize_pes(PID_VID, PES_SID_VIDEO, 90_000, bytes(300), [0], pcr_90k=90_000)
        self.assertEqual(packets[0][3] & 0x30, 0x30)  # adaptation + payload
        self.assertEqual(packets[0][4], 7)  # adaptation_field_length
        self.assertEqual(packets[0][5], 0x10)  # PCR_flag
        self.assertEqual(packets[1][3] & 0x30, 0x10)  # payload only


class WFDRegressionTest(unittest.TestCase):
    def test_first_access_unit_pointer_is_seven_bytes(self):
        # 4-byte WIDI sub-stream header plus a 3-byte frame header. 0x09 shipped once and the
        # adapter stayed silent.
        self.assertEqual(WIDI_LPCM_HEADER, bytes([0xA0, 0x06, 0x00, 0x07]))
        self.assertEqual(WIDI_LPCM_HEADER[3], 7)

    def test_audio_pipeline_asks_for_big_endian_samples(self):
        pipeline = make_audio_pipeline(7)
        self.assertIn("format=S16BE", pipeline)
        self.assertNotIn("S16LE", pipeline)
        self.assertIn("target-object=7", pipeline)


if __name__ == "__main__":
    unittest.main()
