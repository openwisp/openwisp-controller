"""Check the controller full-suite configuration and retry sequence."""

import contextlib
import io
import os
import runpy
import subprocess
import sys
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

    def test_full_suite_skips_retries_after_success(self):
        runner = runpy.run_path("runtests")
        with patch("subprocess.run") as run, patch("builtins.print"):
            run.return_value.returncode = 0
            runner["run_full_suite"]()
        self.assertEqual(run.call_count, 6)
        self.assertIn("--parallel", run.call_args_list[1].args[0])
        self.assertIn("--parallel", run.call_args_list[3].args[0])

    def test_full_suite_stops_after_checked_failure(self):
        runner = runpy.run_path("runtests")
        failure = subprocess.CalledProcessError(1, "coverage")
        success = subprocess.CompletedProcess("coverage", 0)
        with patch("subprocess.run", side_effect=[None, success, failure]) as run:
            with patch("builtins.print"), self.assertRaises(
                subprocess.CalledProcessError
            ):
                runner["run_full_suite"]()
        self.assertEqual(run.call_count, 3)
        self.assertTrue(run.call_args_list[2].kwargs["check"])

    def test_focused_label_dispatches_to_django(self):
        label = "openwisp_controller.config.tests.test_models"
        with patch.dict(os.environ, {"SAMPLE_APP": "1"}), patch.object(
            sys, "path", sys.path[:]
        ), patch.object(sys, "argv", ["runtests", label, "--failfast"]):
            with patch("django.setup"), patch(
                "openwisp_utils.test.runner.validate_test_labels"
            ) as validate, patch(
                "django.core.management.execute_from_command_line"
            ) as execute:
                runner = runpy.run_path("runtests")
                self.assertEqual(runner["run_focused_tests"]([label, "--failfast"]), 0)
            self.assertNotIn("SAMPLE_APP", os.environ)
            validate.assert_called_once()
            execute.assert_called_once_with(["runtests", "test", label, "--failfast"])

    def test_rejects_unsupported_suite_arguments(self):
        with patch.object(sys, "argv", ["runtests", "--suite", "--invalid"]):
            with patch("subprocess.run") as run, contextlib.redirect_stderr(
                io.StringIO()
            ) as stderr:
                with self.assertRaises(SystemExit) as result:
                    runpy.run_path("runtests", run_name="__main__")
        self.assertEqual(result.exception.code, 2)
        self.assertIn("Unsupported test argument", stderr.getvalue())
        run.assert_not_called()

    def test_full_entrypoint_runs_runner_tests(self):
        with patch.object(sys, "argv", ["runtests"]):
            with patch("subprocess.run") as run, patch("builtins.print"):
                run.return_value.returncode = 0
                with self.assertRaises(SystemExit) as result:
                    runpy.run_path("runtests", run_name="__main__")
        self.assertEqual(result.exception.code, 0)
        self.assertEqual(
            run.call_args_list[0].args[0],
            [
                sys.executable,
                "-m",
                "unittest",
                "discover",
                "-s",
                "tests",
                "-p",
                "test_runner.py",
            ],
        )

    def test_focused_runner_tests_do_not_run_full_suite(self):
        with patch.object(sys, "argv", ["runtests", "tests/test_runner.py"]):
            with patch("subprocess.run") as run:
                run.return_value.returncode = 0
                with self.assertRaises(SystemExit) as result:
                    runpy.run_path("runtests", run_name="__main__")
        self.assertEqual(result.exception.code, 0)
        run.assert_called_once()

    def test_failing_runner_tests_stop_full_suite(self):
        failure = subprocess.CalledProcessError(1, "unittest")
        with patch.object(sys, "argv", ["runtests"]):
            with patch("subprocess.run", side_effect=failure) as run:
                with self.assertRaises(SystemExit) as result:
                    runpy.run_path("runtests", run_name="__main__")
        self.assertEqual(result.exception.code, 1)
        run.assert_called_once()
