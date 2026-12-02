"""A sha256 digest literal must never read as a foreign AWS account reference.

`worker_image_digests` in `environments/<env>/modules/gateway.tfvars` is a list of
sha256 hex strings. A hex digest can coincidentally contain 12 consecutive decimal
digits, and the account-isolation check previously treated any such run as a
literal account id -- refusing every gateway update deploy once the digest list
grew long enough to collide, for a target account that was in fact correct.
"""
import importlib.util
from pathlib import Path
import tempfile
import unittest

MODULE_PATH = Path(__file__).resolve().parents[1] / "tfvars-account-check.py"


def load_module():
    spec = importlib.util.spec_from_file_location("tfvars_account_check", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TfvarsAccountCheckTests(unittest.TestCase):
    def setUp(self):
        self.module = load_module()

    def check(self, text, account="879318057152"):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "gateway.tfvars"
            path.write_text(text)
            return self.module.check(str(path), account)

    def test_accepts_the_targets_own_account_id(self):
        self.check('foo = "arn:aws:iam::879318057152:role/bar"')

    def test_refuses_a_genuine_foreign_account_id(self):
        with self.assertRaisesRegex(ValueError, "references a different AWS account"):
            self.check('foo = "arn:aws:iam::123456789012:role/bar"')

    def test_ignores_a_decimal_run_embedded_in_a_sha256_digest(self):
        # Issue #10301 follow-up: this literal 64-char hex string contains
        # "109244629856" sandwiched between hex letters ("...11b109244629856..."),
        # not any real account id.
        self.check(
            'worker_image_digests = ["sha256:436d8afe8392e54ce5601d45955b6266e3c572d397ef0d6fc773f2cc98a7e62a",'
            ' "sha256:34e063a0c8c97eb3f7681063b98886461825ecb67bbdf47296007e460f460851"]'
        )

    def test_still_refuses_a_foreign_account_adjacent_to_a_hex_digest(self):
        # The hex-digest exclusion must not blind the check to a real foreign
        # account id that merely happens to sit next to a digest in the file.
        with self.assertRaisesRegex(ValueError, "references a different AWS account"):
            self.check(
                'producer_role = "arn:aws:iam::123456789012:role/bar"\n'
                'digest = "sha256:436d8afe8392e54ce5601d45955b6266e3c572d397ef0d6fc773f2cc98a7e62a"'
            )

    def test_ignores_account_ids_inside_comments(self):
        self.check('# references 123456789012 for context\nfoo = "879318057152"')


if __name__ == "__main__":
    unittest.main()
