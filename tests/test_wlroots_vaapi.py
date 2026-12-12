import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from wfd.config import WFDNotReady  # noqa: E402
from wfd.media import wlroots  # noqa: E402
from wfd.media.wlroots import WlrootsMixin, _va_render_node, _vaapi_level  # noqa: E402


class VaapiLevelTest(unittest.TestCase):
    def test_drops_trailing_zero(self):
        self.assertEqual(_vaapi_level("4.0"), "4")
        self.assertEqual(_vaapi_level("5.0"), "5")

    def test_keeps_minor_levels(self):
        self.assertEqual(_vaapi_level("3.1"), "3.1")
        self.assertEqual(_vaapi_level("4.2"), "4.2")


class VaRenderNodeTest(unittest.TestCase):
    @mock.patch("wfd.media.wlroots.glob.glob", return_value=[])
    def test_no_render_node(self, _glob):
        self.assertIsNone(_va_render_node())

    @mock.patch("wfd.media.wlroots.os.access", side_effect=lambda node, _mode: node.endswith("129"))
    @mock.patch("wfd.media.wlroots.glob.glob",
                return_value=["/dev/dri/renderD129", "/dev/dri/renderD128"])
    def test_first_accessible_node(self, _glob, _access):
        self.assertEqual(_va_render_node(), "/dev/dri/renderD129")


class _Sender(WlrootsMixin):
    def __init__(self, encoder):
        self.config = mock.Mock(encoder=encoder)
        self.calls = []

    def _start_desktop_wf_recorder_impl(self, va_device):
        self.calls.append(va_device)
        if va_device and self.fail_va:
            raise WFDNotReady("wf-recorder exited immediately during WFD streaming.")


class EncoderSelectionTest(unittest.TestCase):
    def test_x264_does_not_touch_the_gpu(self):
        sender = _Sender("x264")
        with mock.patch.object(wlroots, "_va_render_node") as node:
            sender._start_desktop_wf_recorder()
        node.assert_not_called()
        self.assertEqual(sender.calls, [None])

    @mock.patch("wfd.media.wlroots._va_render_node", return_value="/dev/dri/renderD128")
    def test_va_uses_the_render_node(self, _node):
        sender = _Sender("va")
        sender.fail_va = False
        sender._start_desktop_wf_recorder()
        self.assertEqual(sender.calls, ["/dev/dri/renderD128"])

    @mock.patch("wfd.media.wlroots._va_render_node", return_value="/dev/dri/renderD128")
    def test_va_failure_falls_back_to_x264(self, _node):
        sender = _Sender("va")
        sender.fail_va = True
        sender._start_desktop_wf_recorder()
        self.assertEqual(sender.calls, ["/dev/dri/renderD128", None])

    @mock.patch("wfd.media.wlroots._va_render_node", return_value=None)
    def test_va_without_render_node_uses_x264(self, _node):
        sender = _Sender("va")
        sender._start_desktop_wf_recorder()
        self.assertEqual(sender.calls, [None])


if __name__ == "__main__":
    unittest.main()
