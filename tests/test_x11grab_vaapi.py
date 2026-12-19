import contextlib
import io
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import wfd  # noqa: E402


class Mon:
    name, width, height, x, y, display = "eDP-1", 1920, 1080, 0, 0, ":0"


class Proc:
    returncode = 0
    pid = 4242

    def poll(self):
        return None

    def terminate(self):
        pass

    def wait(self, timeout=None):
        return 0


def _x11grab_cmd(encoder="x264", render_devices=("/dev/dri/renderD128",),
                 no_audio=True, output_resolution="1280x720"):
    config = wfd.WFDMediaConfig(
        monitor=Mon(), output_resolution=output_resolution, fps=30,
        bitrate="4M", no_audio=no_audio, peer_name="X", encoder=encoder,
    )
    pipeline = wfd.WFDMediaPipeline(config, tv_ip="10.42.0.2", local_ip="10.42.0.1",
                                    sink_rtp_port=35034)
    pipeline.tx_interface = "lo"
    captured = []
    with (
        mock.patch("wfd.media.x11.glob.glob", return_value=list(render_devices)),
        mock.patch("wfd.media.x11.subprocess.Popen",
                   side_effect=lambda cmd, *a, **k: (captured.append(list(cmd)), Proc())[1]),
        mock.patch("wfd.media.x11.time.sleep"),
        mock.patch("wfd.media.x11._detect_audio_monitor", return_value="pulse_monitor"),
        contextlib.redirect_stdout(io.StringIO()),
    ):
        pipeline._start_desktop_x11grab()
    return captured[0]


class X11GrabEncoderTest(unittest.TestCase):
    def test_default_encoder_is_libx264(self):
        cmd = _x11grab_cmd()
        self.assertIn("libx264", cmd)
        self.assertNotIn("h264_vaapi", cmd)
        self.assertNotIn("-vaapi_device", cmd)

    def test_va_encoder_replaces_libx264(self):
        cmd = _x11grab_cmd(encoder="va")
        self.assertNotIn("libx264", cmd)
        self.assertIn("h264_vaapi", cmd)
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "h264_vaapi")

    def test_va_encoder_sets_vaapi_device(self):
        cmd = _x11grab_cmd(encoder="va")
        self.assertIn("-vaapi_device", cmd)
        self.assertEqual(cmd[cmd.index("-vaapi_device") + 1], "/dev/dri/renderD128")

    def test_va_encoder_uses_first_render_device(self):
        cmd = _x11grab_cmd(encoder="va",
                           render_devices=("/dev/dri/renderD128", "/dev/dri/renderD129"))
        self.assertEqual(cmd[cmd.index("-vaapi_device") + 1], "/dev/dri/renderD128")

    def test_va_encoder_falls_back_to_libx264_when_no_device(self):
        cmd = _x11grab_cmd(encoder="va", render_devices=())
        self.assertIn("libx264", cmd)
        self.assertNotIn("h264_vaapi", cmd)
        self.assertNotIn("-vaapi_device", cmd)

    def test_va_profile_baseline_becomes_constrained_baseline(self):
        cmd = _x11grab_cmd(encoder="va")
        idx = cmd.index("-profile:v")
        self.assertEqual(cmd[idx + 1], "constrained_baseline")

    def test_va_vf_uploads_to_vaapi_without_scaling(self):
        cmd = _x11grab_cmd(encoder="va", output_resolution="1920x1080")
        vf = cmd[cmd.index("-vf") + 1]
        self.assertIn("hwupload", vf)
        self.assertIn("format=yuv420p", vf)

    def test_va_vf_letterboxes_on_cpu_before_upload(self):
        cmd = _x11grab_cmd(encoder="va", output_resolution="1280x720")
        vf = cmd[cmd.index("-vf") + 1]
        self.assertIn("hwupload", vf)
        self.assertIn("scale=", vf)
        self.assertIn("pad=", vf)
        self.assertTrue(vf.endswith(",hwupload"), vf)

    def test_x264_vf_does_not_contain_hwupload(self):
        cmd = _x11grab_cmd(encoder="x264")
        vf = cmd[cmd.index("-vf") + 1]
        self.assertNotIn("hwupload", vf)

    def test_va_no_x264_params(self):
        cmd = _x11grab_cmd(encoder="va")
        self.assertNotIn("-x264-params", cmd)

    def test_x264_has_x264_params(self):
        cmd = _x11grab_cmd(encoder="x264")
        self.assertIn("-x264-params", cmd)

    def test_audio_args_present_regardless_of_encoder(self):
        for enc in ("x264", "va"):
            cmd = _x11grab_cmd(encoder=enc, no_audio=False)
            self.assertIn("-c:a", cmd)
            self.assertIn("aac", cmd)

    def test_no_audio_omits_audio_args(self):
        for enc in ("x264", "va"):
            cmd = _x11grab_cmd(encoder=enc, no_audio=True)
            self.assertNotIn("-c:a", cmd)


if __name__ == "__main__":
    unittest.main()
