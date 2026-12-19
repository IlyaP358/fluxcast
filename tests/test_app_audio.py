import unittest
from unittest.mock import patch

import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from wfd.env import (
    SinkInputApp,
    _list_sink_input_apps,
    _resolve_sink_input,
    _sink_input_to_app,
)
from wfd.config import WFDNotReady


PACTL_TYPICAL = """\
Sink Input #12
\tDriver: PipeWire
\tSink: 1
\tProperties:
\t\tapplication.name = "Firefox"
\t\tapplication.process.binary = "firefox"
\t\tmedia.name = "AudioStream"

Sink Input #34
\tDriver: PipeWire
\tSink: 1
\tProperties:
\t\tapplication.name = "Spotify"
\t\tmedia.name = "Music"

"""

PACTL_NO_APP_NAME = """\
Sink Input #7
\tDriver: PipeWire
\tSink: 1
\tProperties:
\t\tmedia.name = "SystemSounds"

"""

PACTL_DEVICE_ONLY = """\
Sink Input #99
\tDriver: PipeWire
\tSink: 1
\tProperties:
\t\tdevice.description = "Bluetooth Headset"

"""

PACTL_EMPTY = ""


class ListSinkInputAppsTest(unittest.TestCase):
    def _run(self, stdout: str) -> list[SinkInputApp]:
        with patch("subprocess.check_output", return_value=stdout):
            return _list_sink_input_apps()

    def test_typical_two_apps(self):
        apps = self._run(PACTL_TYPICAL)
        self.assertEqual(len(apps), 2)
        self.assertEqual(apps[0].index, 12)
        self.assertEqual(apps[0].display_name, "Firefox")
        self.assertEqual(apps[1].index, 34)
        self.assertEqual(apps[1].display_name, "Spotify")

    def test_fallback_to_media_name(self):
        apps = self._run(PACTL_NO_APP_NAME)
        self.assertEqual(len(apps), 1)
        self.assertEqual(apps[0].index, 7)
        self.assertEqual(apps[0].display_name, "SystemSounds")

    def test_fallback_to_device_description(self):
        apps = self._run(PACTL_DEVICE_ONLY)
        self.assertEqual(len(apps), 1)
        self.assertEqual(apps[0].display_name, "Bluetooth Headset")

    def test_empty_output_returns_empty_list(self):
        self.assertEqual(self._run(PACTL_EMPTY), [])

    def test_pactl_failure_returns_empty_list(self):
        with patch("subprocess.check_output", side_effect=FileNotFoundError):
            self.assertEqual(_list_sink_input_apps(), [])

    def test_pactl_error_returns_empty_list(self):
        import subprocess
        with patch("subprocess.check_output", side_effect=subprocess.CalledProcessError(1, "pactl")):
            self.assertEqual(_list_sink_input_apps(), [])


class SinkInputToAppTest(unittest.TestCase):
    def test_application_name_wins(self):
        app = _sink_input_to_app(1, {"application.name": "VLC", "media.name": "Track"})
        self.assertEqual(app.display_name, "VLC")

    def test_media_name_fallback(self):
        app = _sink_input_to_app(1, {"media.name": "AudioStream"})
        self.assertEqual(app.display_name, "AudioStream")

    def test_device_description_fallback(self):
        app = _sink_input_to_app(1, {"device.description": "BT Headset"})
        self.assertEqual(app.display_name, "BT Headset")

    def test_index_fallback_when_no_props(self):
        app = _sink_input_to_app(42, {})
        self.assertEqual(app.display_name, "sink-input #42")


class ResolveSinkInputTest(unittest.TestCase):
    def setUp(self):
        self.apps = [
            SinkInputApp(index=12, display_name="Firefox"),
            SinkInputApp(index=34, display_name="Spotify"),
        ]

    def test_resolve_by_index(self):
        app = _resolve_sink_input("12", self.apps)
        self.assertEqual(app.display_name, "Firefox")

    def test_resolve_by_name_substring(self):
        app = _resolve_sink_input("spotify", self.apps)
        self.assertEqual(app.index, 34)

    def test_resolve_case_insensitive(self):
        app = _resolve_sink_input("FIRE", self.apps)
        self.assertEqual(app.index, 12)

    def test_no_match_raises(self):
        with self.assertRaises(WFDNotReady):
            _resolve_sink_input("VLC", self.apps)

    def test_ambiguous_raises(self):
        apps = [
            SinkInputApp(index=1, display_name="Firefox audio"),
            SinkInputApp(index=2, display_name="Firefox video"),
        ]
        with self.assertRaises(WFDNotReady):
            _resolve_sink_input("firefox", apps)

    def test_nonexistent_index_falls_through_to_name(self):
        with self.assertRaises(WFDNotReady):
            _resolve_sink_input("99", self.apps)


if __name__ == "__main__":
    unittest.main()
