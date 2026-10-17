"""codebuild-run.sh may run an alternate buildspec from the same source zip (#8054).

The Dev Box image project runs image/buildspec.yml by default; the Crew bundle
build reuses the project with image/bundle-buildspec.yml through
CODEBUILD_BUILDSPEC_OVERRIDE. Static checks only: no build is started.
"""
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "platform/scripts/codebuild-run.sh"


class CodebuildRunBuildspecOverrideTests(unittest.TestCase):
    def test_override_is_optional_and_passed_once(self):
        source = SCRIPT.read_text()
        self.assertIn('if [ -n "${CODEBUILD_BUILDSPEC_OVERRIDE:-}" ]; then', source)
        self.assertIn('CMD+=(--buildspec-override "$CODEBUILD_BUILDSPEC_OVERRIDE")', source)
        self.assertEqual(source.count("--buildspec-override"), 2, "documented once, applied once")
        self.assertIn("CODEBUILD_BUILDSPEC_OVERRIDE", source.split("set -euo pipefail")[0], "the header documents the variable")
        start = source.index("CMD=(aws codebuild start-build")
        self.assertLess(start, source.index('CMD+=(--buildspec-override'), "the override extends the start-build command")
        self.assertLess(source.index('CMD+=(--buildspec-override'), source.index("CMD+=(--query 'build.id'"))

    def test_only_the_dev_box_bundle_build_uses_it(self):
        result = subprocess.run(["grep", "-rl", "--include=*.sh", "--include=*.yml", "--include=*.py", "--exclude-dir=node_modules",
                                 "--exclude-dir=.terraform", "--exclude-dir=.git", "--exclude-dir=tests", "CODEBUILD_BUILDSPEC_OVERRIDE=",
                                 "modules", "platform", ".github"], capture_output=True, text=True, check=False, cwd=ROOT)
        users = sorted(result.stdout.split())
        self.assertEqual(users, ["modules/user-services/dev-box/scripts/build-crew-bundle.sh"])
        producer = (ROOT / users[0]).read_text()
        override = re.search(r'CODEBUILD_BUILDSPEC_OVERRIDE="([^"]+)"', producer).group(1)
        self.assertTrue((ROOT / override).is_file(), override)

    def test_script_parses(self):
        subprocess.run(["bash", "-n", str(SCRIPT)], check=True)


if __name__ == "__main__":
    unittest.main()
