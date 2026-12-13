import os
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from wfd.encoding import _ffmpeg_major_version, _thread_queue_size_args  # noqa: E402


def _completed(stdout="", returncode=0):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout)


class FfmpegMajorVersionTest(unittest.TestCase):
    def setUp(self):
        _ffmpeg_major_version.cache_clear()

    def tearDown(self):
        _ffmpeg_major_version.cache_clear()

    @mock.patch("wfd.encoding.subprocess.run")
    def test_ffmpeg8(self, run):
        run.return_value = _completed("ffmpeg version 8.1 Copyright ...")
        self.assertEqual(_ffmpeg_major_version(), 8)

    @mock.patch("wfd.encoding.subprocess.run")
    def test_ffmpeg9(self, run):
        run.return_value = _completed("ffmpeg version 9.0 Copyright ...")
        self.assertEqual(_ffmpeg_major_version(), 9)

    @mock.patch("wfd.encoding.subprocess.run")
    def test_ffmpeg_arch_snapshot(self, run):
        # Arch packages ffmpeg with an "n" prefix: "ffmpeg version n9.1"
        run.return_value = _completed("ffmpeg version n9.1 Copyright ...")
        self.assertEqual(_ffmpeg_major_version(), 9)

    @mock.patch("wfd.encoding.subprocess.run", side_effect=OSError)
    def test_oserror_returns_zero(self, _run):
        self.assertEqual(_ffmpeg_major_version(), 0)

    @mock.patch("wfd.encoding.subprocess.run", side_effect=subprocess.TimeoutExpired("ffmpeg", 5))
    def test_timeout_returns_zero(self, _run):
        self.assertEqual(_ffmpeg_major_version(), 0)

    @mock.patch("wfd.encoding.subprocess.run")
    def test_unrecognised_version_string_returns_zero(self, run):
        run.return_value = _completed("ffmpeg-custom-build")
        self.assertEqual(_ffmpeg_major_version(), 0)


class ThreadQueueSizeArgsTest(unittest.TestCase):
    def setUp(self):
        _ffmpeg_major_version.cache_clear()

    def tearDown(self):
        _ffmpeg_major_version.cache_clear()

    @mock.patch("wfd.encoding.subprocess.run")
    def test_included_for_ffmpeg8(self, run):
        run.return_value = _completed("ffmpeg version 8.1 Copyright ...")
        self.assertEqual(_thread_queue_size_args(), ["-thread_queue_size", "1024"])

    @mock.patch("wfd.encoding.subprocess.run")
    def test_omitted_for_ffmpeg9(self, run):
        run.return_value = _completed("ffmpeg version 9.0 Copyright ...")
        self.assertEqual(_thread_queue_size_args(), [])

    @mock.patch("wfd.encoding.subprocess.run", side_effect=OSError)
    def test_omitted_on_detection_failure(self, _run):
        # An unreadable version is almost always a master snapshot, where the
        # flag kills the session. Every distro package reports a parseable
        # version, and on the input side the flag has done nothing since the
        # FFmpeg 7 threading rework, so dropping it costs nothing on the
        # builds this could misjudge.
        self.assertEqual(_thread_queue_size_args(), [])


if __name__ == "__main__":
    unittest.main()
