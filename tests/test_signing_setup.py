import importlib.util
import subprocess
import traceback
import unittest
from pathlib import Path
from unittest import mock

SPEC = importlib.util.spec_from_file_location(
    "sudoai_signing_setup",
    Path(__file__).resolve().parents[1] / "macos/scripts/create-local-signing.py",
)
SIGNING = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SIGNING)


class SigningSetupTests(unittest.TestCase):
    def test_import_timeout_never_displays_secret_arguments(self):
        secret = "synthetic-one-use-export-password"
        args = ["/usr/bin/security", "import", "fixture.p12", "-P", secret]
        with mock.patch.object(
            SIGNING.subprocess, "run", side_effect=subprocess.TimeoutExpired(args, 30)
        ):
            try:
                SIGNING.run(args)
            except RuntimeError as error:
                formatted = "".join(traceback.format_exception(error))
                self.assertNotIn(secret, formatted)
                self.assertIn("timed out at security", formatted)
            else:
                self.fail("Expected a redacted timeout")

    def test_import_failure_never_displays_command_or_private_output(self):
        secret = "synthetic-export-password"
        args = ["/usr/bin/security", "import", "fixture.p12", "-P", secret]
        result = subprocess.CompletedProcess(args, 1, secret.encode(), secret.encode())
        with (
            mock.patch.object(SIGNING.subprocess, "run", return_value=result),
            self.assertRaises(RuntimeError) as raised,
        ):
            SIGNING.run(args)
        self.assertNotIn(secret, str(raised.exception))
        self.assertIn("failed at security; exit 1", str(raised.exception))
