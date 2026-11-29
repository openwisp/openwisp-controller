"""Check the controller full-suite configuration and retry sequence."""

import os
import runpy
import unittest
from unittest.mock import patch


class TestFullSuite(unittest.TestCase):
    def test_full_suite_runs_default_browser_and_sample_tests(self):
        runner = runpy.run_path("runtests")
        with patch.dict(os.environ, {"SAMPLE_APP": "1"}):
            with patch("subprocess.run") as run, patch("builtins.print"):
                run.return_value.returncode = 1
                runner["run_full_suite"]()
            calls = run.call_args_list
            self.assertEqual(len(calls), 8)
            for index in (1, 2, 3):
                self.assertNotIn("SAMPLE_APP", calls[index].kwargs["env"])
            for index in (4, 5):
                self.assertEqual(calls[index].kwargs["env"]["SAMPLE_APP"], "1")
            self.assertIn("--tag=selenium_tests", calls[3].args[0])
            self.assertIn("--exclude-pytest", calls[3].args[0])
