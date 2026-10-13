import contextlib
import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from modules.tools.platform.scripts import smoke


class SmokeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.targets = self.directory / "targets.jsonl"
        self.targets.write_text("\n".join(json.dumps(target) for target in [
            {"targetId": "second", "lastSynchronizedAt": "2026-01-02T03:04:05.001Z"},
            {"targetId": "first", "lastSynchronizedAt": "2026-01-02T03:04:05+00:00"},
        ]))

    def test_target_revision_matches_runtime_datetime_serialization(self):
        expected = [["first", "2026-01-02T03:04:05+00:00"], ["second", "2026-01-02T03:04:05.001000+00:00"]]
        self.assertEqual(smoke.target_revision(self.targets), hashlib.sha256(
            json.dumps(expected, separators=(",", ":")).encode()).hexdigest())
        self.targets.write_text("\n".join(reversed(self.targets.read_text().splitlines())))
        self.assertEqual(smoke.target_revision(self.targets), hashlib.sha256(
            json.dumps(expected, separators=(",", ":")).encode()).hexdigest())

    def test_invalid_sync_timestamp_refuses_evidence(self):
        for timestamp in ("invalid", "2026-01-01T00:00:00"):
            self.targets.write_text(json.dumps({"targetId": "first", "lastSynchronizedAt": timestamp}))
            with self.assertRaises(ValueError):
                smoke.target_revision(self.targets)

    def test_redirect_cannot_forward_bearer_to_another_origin(self):
        with self.assertRaisesRegex(ValueError, "redirected"):
            smoke.NoRedirects().redirect_request(None, None, 302, "redirect", {}, "https://other.example.invalid")

    def test_auth_session_is_private_and_removed_on_success_or_failure(self):
        outputs = self.directory / "outputs.json"
        outputs.write_text(json.dumps({"gateway_url": {"value": "https://gateway.example.invalid/mcp"}}))
        for fails in (False, True):
            directories = []

            def authenticate(command, **kwargs):
                home = Path(kwargs["env"]["HOME"])
                directories.append(home)
                self.assertEqual(home.stat().st_mode & 0o777, 0o700)
                self.assertNotIn("ADP_TOOLS_SMOKE_REFRESH_TOKEN", kwargs["env"])
                self.assertNotIn("synthetic-refresh", " ".join(command))
                if "import" in command:
                    self.assertEqual(kwargs["input"], "synthetic-refresh\n")
                    (home / "session").write_text("synthetic-secret")
                    if fails:
                        raise subprocess.CalledProcessError(1, command)
                return subprocess.CompletedProcess(command, 0, stdout="synthetic-access")

            with patch.dict(os.environ, {
                "RUNNER_TEMP": str(self.directory), "ADP_TOOLS_SMOKE_REFRESH_TOKEN": "synthetic-refresh",
                "ADP_TOOLS_SMOKE_GATEWAY_URL": "https://facade.example.invalid",
            }), patch("sys.argv", ["smoke.py", "--outputs", str(outputs), "--targets", str(self.targets)]), \
                    patch.object(smoke.subprocess, "run", side_effect=authenticate), \
                    patch.object(smoke, "verify", return_value="a" * 64), contextlib.redirect_stdout(io.StringIO()):
                if fails:
                    with self.assertRaises(subprocess.CalledProcessError):
                        smoke.main()
                else:
                    smoke.main()
            self.assertTrue(directories)
            self.assertTrue(all(not directory.exists() for directory in directories))


if __name__ == "__main__":
    unittest.main()
