import os
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from wfd.config import WFDMediaConfig, WFDNotReady  # noqa: E402
from wfd.constants import WFD_CEA_1080P60  # noqa: E402
from wfd.modes import (  # noqa: E402
    _choose_cea_mode, _parse_sink_r2_video_formats, _parse_sink_video_format,
    _selected_r2_video_format, _use_r2_format,
)
from wfd.rtsp.handler import _WFDRTSPHandler  # noqa: E402
from wfd.rtsp.message import RTSPMessage  # noqa: E402

# wfd2_video_formats from an LG OLED55C21LA (C2): H.264 only, level 5.1, R2 CEA modes.
LG_C2 = (
    "20 01 01 0040 0000000F97FF 0001555575DF 000000000555 00 0000 0000 1F, "
    "01 02 0040 0000000F97FF 0001555575DF 000000000555 00 0000 0000 1F, "
    "01 20 0040 0000000F97FF 0001555575DF 000000000555 00 0000 0000 1F 00"
)
# wfd_video_formats from the same TV: R1 CEA mask has no 1080p60.
LG_C2_R1 = "40 00 01 10 000194FF 155575DF 00000555 00 0000 0000 1F none none"


class WFDR2Test(unittest.TestCase):
    def test_lg_c2_reply_offers_h264_1080p60(self):
        sink = _parse_sink_r2_video_formats(LG_C2)
        self.assertTrue(sink.cea_mask & WFD_CEA_1080P60)
        self.assertEqual(sink.level, "40")
        config = WFDMediaConfig(monitor=None, fps=60, bitrate="8M")
        self.assertEqual(_choose_cea_mode(config, sink).name, "1920x1080p60")

    def test_m4_tuple(self):
        sink = _parse_sink_r2_video_formats(LG_C2)
        config = WFDMediaConfig(monitor=None, fps=60, bitrate="8M")
        self.assertEqual(
            _selected_r2_video_format(config, sink),
            "00 01 01 0010 000000000100 000000000000 000000000000 00 0000 0000 00 00",
        )

    def test_none_is_not_r2(self):
        self.assertIsNone(_parse_sink_r2_video_formats("none"))
        self.assertIsNone(_parse_sink_r2_video_formats(""))

    def test_auto_r2_picks_r2_when_it_unlocks_1080p60(self):
        config = WFDMediaConfig(monitor=None, fps=60, bitrate="8M")
        r1 = _parse_sink_video_format(LG_C2_R1)
        r2 = _parse_sink_r2_video_formats(LG_C2)
        self.assertTrue(_use_r2_format(config, r1, r2))

    def test_auto_r2_keeps_r1_when_mode_is_the_same(self):
        config = WFDMediaConfig(monitor=None, fps=30, bitrate="8M")
        r1 = _parse_sink_video_format(LG_C2_R1)
        r2 = _parse_sink_r2_video_formats(LG_C2)
        self.assertFalse(_use_r2_format(config, r1, r2))

    def test_auto_r2_missing_formats(self):
        config = WFDMediaConfig(monitor=None, fps=60, bitrate="8M")
        r1 = _parse_sink_video_format(LG_C2_R1)
        r2 = _parse_sink_r2_video_formats(LG_C2)
        self.assertTrue(_use_r2_format(config, None, r2))
        self.assertFalse(_use_r2_format(config, r1, None))

    def test_m3_rejected_with_r2_is_retried_as_r1(self):
        handler = _WFDRTSPHandler.__new__(_WFDRTSPHandler)
        handler._write_lock = threading.RLock()
        handler.server = SimpleNamespace(media_config=WFDMediaConfig(monitor=None))
        handler.pending = {"2": "M3_GET_PARAMETER"}
        handler.m3_r2 = True
        handler.m3_edid = False
        handler.m3_sent = True
        handler._send_request = mock.Mock()
        reply = RTSPMessage("RTSP/1.0 451 Parameter Not Understood", {"cseq": "2"}, [])

        handler._handle_response(reply)

        self.assertFalse(handler.m3_r2)
        handler._send_request.assert_called_once()
        body = handler._send_request.call_args.kwargs["body"]
        self.assertIn("wfd_video_formats", body)
        self.assertNotIn("wfd2_video_formats", body)
        self.assertNotIn("wfd_display_edid", body)

    def _start_m3(self, *, r2, uibc=False):
        handler = _WFDRTSPHandler.__new__(_WFDRTSPHandler)
        handler._write_lock = threading.RLock()
        config = WFDMediaConfig(monitor=None, r2=r2, uibc=uibc, fps=60, bitrate="8M")
        handler.server = SimpleNamespace(media_config=config, server_address=("127.0.0.1", 7236))
        handler.local_ip = "127.0.0.1"
        handler.pending = {}
        handler.next_cseq = 2
        handler.m3_r2 = r2
        handler.m3_sent = handler.sink_r2 = handler.negotiated_no_audio = False
        sent = []
        handler._send_bytes = sent.append
        handler._send_m3_get_parameters()
        return handler, sent

    def test_r2_keeps_1080p60_when_only_edid_is_rejected(self):
        for uibc in (False, True):
            for error in ("", "wfd_display_edid\r\n"):
                with self.subTest(uibc=uibc, error=error):
                    handler, sent = self._start_m3(r2=True, uibc=uibc)
                    handler._handle_response(RTSPMessage(
                        "RTSP/1.0 451 Parameter Not Understood", {"cseq": "2"}, [], error
                    ))
                    original, retry = (request.split("\r\n\r\n")[1] for request in sent)
                    self.assertEqual(retry, original.replace("wfd_display_edid\r\n", ""))
                    self.assertIn("wfd2_video_formats\r\n", retry)
                    self.assertEqual("wfd_uibc_capability" in retry, uibc)
                    self._accept_m3(handler, sent, cseq="3", r2=True)

    def _accept_m3(self, handler, sent, *, cseq, r2):
        body = (
            "wfd_client_rtp_ports: RTP/AVP/UDP;unicast 19000 19001 mode=play\r\n"
            f"wfd_video_formats: {LG_C2_R1}\r\n"
        )
        if r2:
            body += f"wfd2_video_formats: {LG_C2}\r\n"
        handler._handle_response(RTSPMessage("RTSP/1.0 200 OK", {"cseq": cseq}, [], body))
        self.assertEqual(handler._cea_mode().name, "1920x1080p60" if r2 else "1920x1080p30")
        self.assertEqual("wfd2_video_formats:" in sent[-1], r2)
        self.assertIn("SET_PARAMETER", sent[-1])

    def test_r2_acceptance_and_r1_fallback(self):
        handler, sent = self._start_m3(r2=True)
        self._accept_m3(handler, sent, cseq="2", r2=True)
        self.assertEqual(len(sent), 2)

        handler, sent = self._start_m3(r2=True)
        for cseq in ("2", "3"):
            handler._handle_response(RTSPMessage(
                "RTSP/1.0 451 Parameter Not Understood", {"cseq": cseq}, []
            ))
        self.assertEqual(len(sent), 3)
        self.assertNotIn("wfd2_", sent[-1])
        self.assertNotIn("wfd_display_edid", sent[-1])
        self._accept_m3(handler, sent, cseq="4", r2=False)

    def test_unknown_parameter_retries_are_bounded(self):
        status = "RTSP/1.0 451 Parameter Not Understood"
        for r2 in (False, True):
            with self.subTest(r2=r2):
                handler, sent = self._start_m3(r2=r2)
                handler._handle_response(RTSPMessage(status, {"cseq": "2"}, []))
                original, retry = (request.split("\r\n\r\n")[1] for request in sent)
                self.assertEqual(retry, original.replace("wfd_display_edid\r\n", ""))
                self.assertIn(f"Content-Length: {len(retry)}\r\n", sent[1])
                if r2:
                    handler._handle_response(RTSPMessage(status, {"cseq": "3"}, []))
                    self.assertNotIn("wfd2_", sent[2])
                    self.assertNotIn("wfd_display_edid", sent[2])
                with self.assertRaises(WFDNotReady):
                    handler._handle_response(RTSPMessage(status, {"cseq": "4" if r2 else "3"}, []))
                self.assertEqual(len(sent), 3 if r2 else 2)
                self.assertFalse(handler.pending)

    def test_edid_diagnostic_omits_display_identifiers(self):
        handler = _WFDRTSPHandler.__new__(_WFDRTSPHandler)
        for value, expected in (("0001 deadbeef", "present"), ("none", "none"), ("", "none")):
            with self.subTest(value=value), mock.patch("builtins.print") as log:
                body = f"wfd_display_edid: {value}\r\nwfd_video_formats: none\r\n"
                handler._log_message(RTSPMessage("RTSP/1.0 200 OK", {}, [], body))
                log.assert_any_call(f"[FluxCast WFD RTSP]   wfd_display_edid: {expected}")
                log.assert_any_call("[FluxCast WFD RTSP]   wfd_video_formats: none")
                self.assertNotIn("deadbeef", str(log.call_args_list))


class WFDR2OptInTest(unittest.TestCase):
    """R2 is opt-in until reports from more sinks come in: a TV that stops
    working would not tell its owner that an opt-out flag exists."""

    def _parse(self, argv):
        import main
        with mock.patch.object(sys, "argv", ["fluxcast", *argv]):
            return main.parse_args()

    def _m3_body(self, config):
        handler = _WFDRTSPHandler.__new__(_WFDRTSPHandler)
        handler.server = SimpleNamespace(media_config=config)
        handler.m3_r2 = config.r2
        handler.m3_sent = False
        handler._rtsp_control_uri = lambda: "rtsp://localhost/wfd1.0"
        handler._send_request = mock.Mock()
        handler._send_m3_get_parameters()
        return handler._send_request.call_args.kwargs["body"]

    def test_m3_queries_display_edid_once_in_both_versions(self):
        for r2 in (False, True):
            with self.subTest(r2=r2):
                body = self._m3_body(WFDMediaConfig(monitor=None, r2=r2))
                self.assertEqual(body.split("\r\n").count("wfd_display_edid"), 1)

    def test_off_by_default(self):
        self.assertIs(self._parse([]).wfd_r2, False)
        self.assertIs(WFDMediaConfig(monitor=None).r2, False)
        self.assertNotIn("wfd2_video_formats", self._m3_body(WFDMediaConfig(monitor=None)))

    def test_wfd_r2_asks_for_r2_formats(self):
        self.assertIs(self._parse(["--wfd-r2"]).wfd_r2, True)
        body = self._m3_body(WFDMediaConfig(monitor=None, r2=True))
        self.assertIn("wfd_video_formats", body)
        self.assertIn("wfd2_video_formats", body)


if __name__ == "__main__":
    unittest.main()
