import contextlib
import io
import os
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from wfd.p2p import dbus, nm  # noqa: E402


class NmScanAdvertisesWfdSourceTest(unittest.TestCase):
    """A bare NetworkManager StartFind probes without a Wi-Fi Display IE, and
    the Microsoft Wireless Display Adapter answers only probes that carry one:
    it stayed invisible to FluxCast while Windows found it at once. The scan
    must put our Source IE into wpa_supplicant first - without ever turning a
    tray scan into a sudo prompt (#113).
    """

    def setUp(self):
        patcher = mock.patch.object(dbus.shutil, "which", return_value="/usr/bin/gdbus")
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _completed(returncode=0, stderr=""):
        return subprocess.CompletedProcess(
            args=[], returncode=returncode, stdout="", stderr=stderr
        )

    def test_ie_is_set_before_find_starts(self):
        order = []
        with mock.patch.object(nm, "_nm_p2p_device_path", return_value="/dev/0"), \
             mock.patch.object(nm, "_nm_get_string", return_value="p2p-dev-wlan0"), \
             mock.patch.object(nm, "_nm_get_property", return_value=""), \
             mock.patch.object(nm, "_advertise_wfd_source",
                               side_effect=lambda *a: order.append("advertise")), \
             mock.patch.object(nm, "_nm_start_find",
                               side_effect=lambda *a: order.append("find")), \
             mock.patch.object(nm, "_nm_stop_find"), \
             mock.patch.object(nm, "_wpas_peer_capabilities", return_value={}), \
             mock.patch.object(nm.time, "sleep"), \
             contextlib.redirect_stdout(io.StringIO()):
            nm._nm_scan(None, 1)
        self.assertEqual(order, ["advertise", "find"])

    def test_sets_source_ie_on_the_root_object(self):
        with mock.patch.object(nm, "_wpas_running", return_value=True), \
             mock.patch.object(dbus, "_run", return_value=self._completed()) as run:
            self.assertTrue(nm._advertise_wfd_source(7236))
        cmd = run.call_args[0][0]
        self.assertNotEqual(cmd[0], "sudo")
        self.assertIn("/fi/w1/wpa_supplicant1", cmd)
        self.assertIn("WFDIEs", cmd)
        # Device Info subelement with the Source bitmap (0x0010), port 7236.
        self.assertIn("byte 0x00, byte 0x00, byte 0x06, byte 0x00, byte 0x10, "
                      "byte 0x1c, byte 0x44", cmd[-1])

    def test_access_denied_warns_and_never_escalates(self):
        denied = self._completed(
            returncode=1,
            stderr="Error: GDBus.Error:org.freedesktop.DBus.Error.AccessDenied: "
                   "Sender is not authorized to send message",
        )
        with mock.patch.object(nm, "_wpas_running", return_value=True), \
             mock.patch.object(dbus, "_run", return_value=denied) as run:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertFalse(nm._advertise_wfd_source(7236))
        self.assertEqual(run.call_count, 1)
        self.assertIn("Could not advertise Wi-Fi Display", out.getvalue())

    def test_iwd_host_is_left_alone(self):
        with mock.patch.object(nm, "_wpas_running", return_value=False), \
             mock.patch.object(dbus, "_run") as run:
            self.assertFalse(nm._advertise_wfd_source(7236))
        run.assert_not_called()



if __name__ == "__main__":
    unittest.main()
