"""Native UUID cell identities survive IAM naming and SQL admission unchanged."""
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

MODULE = Path(__file__).resolve().parents[2] / "poc/devlake"


class RegisteredCellIdTest(unittest.TestCase):
    def test_digit_leading_uuid_is_kept_in_verified_receipt_query(self):
        sys.path.insert(0, str(MODULE))
        self.addCleanup(lambda: sys.path.remove(str(MODULE)))
        spec = importlib.util.spec_from_file_location("registered_cell_receipt", MODULE / "migration_receipt.py")
        receipt = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(receipt)
        cell = "12345678-abcd-4abc-8abc-123456789abc"
        identity = '{"Account":"000000000000","Arn":"arn:aws:sts::000000000000:assumed-role/migrator/test"}'
        with tempfile.TemporaryDirectory() as directory:
            ca = Path(directory) / "ca.pem"
            ca.write_text("test CA")
            target = dict(host="test.us-east-1.rds.amazonaws.com", database="insights_cell", cell=cell,
                          resource_id="db-FIXTURE", username="migrator", ca_path=ca, region="us-east-1",
                          account="000000000000", role="migrator", label="test")
            with mock.patch.object(receipt.publish, "broker", side_effect=[identity, "test-token"]), \
                    mock.patch.object(receipt.subprocess, "run", return_value=mock.Mock(stdout="a" * 64 + "\n")) as sql:
                self.assertEqual(receipt.readback(**target), "a" * 64)
                self.assertIn(f"cell_id = '{cell}'", sql.call_args.args[0][-1])
                self.assertEqual(sql.call_args.kwargs["env"]["PGSSLMODE"], "verify-full")
            for invalid in ("123invalid", cell + "'", cell + "/other", cell.upper()):
                with self.subTest(cell=invalid), mock.patch.object(receipt.publish, "broker") as broker:
                    with self.assertRaises(ValueError):
                        receipt.readback(**(target | {"cell": invalid}))
                    broker.assert_not_called()
