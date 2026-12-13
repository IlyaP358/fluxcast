import os
import sys
import threading
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from wfd.rtsp.handler import _WFDRTSPHandler


class RTSPSessionHeaderTest(unittest.TestCase):
    def setUp(self):
        self.handler = _WFDRTSPHandler.__new__(_WFDRTSPHandler)
        self.handler._write_lock = threading.Lock()
        self.handler.pending = {}
        self.handler.next_cseq = 1
        self.sent = []
        self.handler._send_bytes = self.sent.append

    def test_outgoing_request_session_drops_timeout_parameter(self):
        self.handler._send_request(
            "M16_KEEPALIVE",
            "GET_PARAMETER",
            "rtsp://10.42.0.1:7236/wfd1.0",
            headers={"Session": "1319198;timeout=30"},
        )

        self.assertEqual(len(self.sent), 1)
        self.assertIn("\r\nSession: 1319198\r\n", self.sent[0])
        self.assertNotIn("timeout=30", self.sent[0])

    def test_setup_response_keeps_timeout_parameter(self):
        message = SimpleNamespace(cseq="1", method="SETUP", status=None)
        self.handler._send_response(
            message,
            headers={"Session": "1319198;timeout=30"},
        )

        self.assertEqual(len(self.sent), 1)
        self.assertIn("\r\nSession: 1319198;timeout=30\r\n", self.sent[0])


if __name__ == "__main__":
    unittest.main()
