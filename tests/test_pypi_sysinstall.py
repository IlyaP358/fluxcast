"""The installer's hint must work when FluxCast lives in a virtualenv or a
`pip install --user` tree, where `fluxcast-install-system` is not on root's
PATH (#113). The hint names the running interpreter by absolute path.
"""
import os
import shlex
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "meta", "pypi"))

import pypi_sysinstall  # noqa: E402


class RerunCommandTests(unittest.TestCase):
    def test_runs_this_file_with_the_running_interpreter(self):
        with mock.patch.object(sys, "executable", "/home/me/venv/bin/python"):
            self.assertEqual(
                pypi_sysinstall._rerun_command(),
                "sudo /home/me/venv/bin/python {}".format(
                    shlex.quote(os.path.abspath(pypi_sysinstall.__file__))
                ),
            )

    def test_file_is_named_by_absolute_path_for_user_site_installs(self):
        # A `pip install --user` tree is under the invoking user's home, which
        # root's Python does not search, so `-m pypi_sysinstall` would fail.
        user_site = "/home/me/.local/lib/python3.13/site-packages/pypi_sysinstall.py"
        with mock.patch.object(sys, "executable", "/usr/bin/python3"), \
                mock.patch.object(pypi_sysinstall, "__file__", user_site):
            self.assertEqual(
                pypi_sysinstall._rerun_command(),
                "sudo /usr/bin/python3 " + user_site,
            )
            self.assertNotIn("-m pypi_sysinstall", pypi_sysinstall._rerun_command())

    def test_quotes_paths_with_spaces(self):
        with mock.patch.object(sys, "executable", "/home/my user/venv/bin/python"):
            self.assertTrue(
                pypi_sysinstall._rerun_command().startswith(
                    "sudo '/home/my user/venv/bin/python' "
                )
            )

    def test_non_root_error_gives_the_absolute_command(self):
        with mock.patch.object(sys, "executable", "/home/me/venv/bin/python"), \
                mock.patch("os.geteuid", return_value=1000):
            with self.assertRaises(SystemExit) as ctx:
                pypi_sysinstall.main()
        message = str(ctx.exception)
        self.assertIn("Try: sudo /home/me/venv/bin/python ", message)
        self.assertIn(os.path.abspath(pypi_sysinstall.__file__), message)
        self.assertNotIn("Try: sudo fluxcast-install-system", message)


@unittest.skipIf(os.geteuid() == 0, "would run the real installer as root")
class RunFileDirectlyTests(unittest.TestCase):
    def test_file_runs_as_a_script_and_prints_the_hint(self):
        # This is what the printed command does, so it has to work end to end.
        result = subprocess.run(
            [sys.executable, os.path.abspath(pypi_sysinstall.__file__)],
            capture_output=True, text=True, timeout=30,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must be run as root", result.stderr)
        self.assertIn(
            "Try: sudo {} ".format(shlex.quote(sys.executable)), result.stderr
        )


if __name__ == "__main__":
    unittest.main()
