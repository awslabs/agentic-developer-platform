"""Offline closure contract; protected live absence and retention proof is separate."""

import datetime
import os
from unittest import mock

from modules.insights.tests.devlake_poc.test_s09_cleanup import CleanupFixture


def test_cleanup_resume():
    fixture = CleanupFixture("runTest")
    fixture.setUp()
    try:
        frozen = datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc)
        fixture.add_worker()
        with mock.patch.dict(os.environ, {"FEATURE_DEVLAKE_CONNECTORS_ENABLED": "false"}), \
                mock.patch.object(fixture.artifacts, "now", return_value=frozen):
            fixture.wrong_inventory = True
            with fixture.assertRaisesRegex(ValueError, "independent ECR image readback"):
                fixture.artifacts.run("manual", "hold", "worker")
            assert "hold" not in fixture.record["artifacts"]["worker"]
            fixture.wrong_inventory = False
            fixture.artifacts.run("manual", "hold", "worker")
            fixture.interrupted = 1
            with fixture.assertRaisesRegex(ValueError, "response lost"):
                fixture.artifacts.run("manual", "failure")
            assert fixture.record["finalization_requested"]["reason"] == "failure"
            assert "receipt" not in fixture.record["artifacts"]["api"]
            assert "finalization_complete" not in fixture.record

            fixture.artifacts.run("manual")
            assert fixture.record["artifacts"]["api"]["receipt"]["outcome"] == "absent"
            assert fixture.record["artifacts"]["worker"]["receipt"]["outcome"] == "retained"
            assert fixture.record["artifacts"]["api"]["receipt"]["verified_at"] == frozen.isoformat()
            assert fixture.record["artifacts"]["api"]["cleanup"]["attempts"] == 2
            assert fixture.deletions == [("api", fixture.revision + "-api")]
            assert fixture.images["api"] == {"previous-good": "sha256:" + "d" * 64}
            assert fixture.images["worker"][fixture.revision + "-worker"] == "sha256:" + "c" * 64
            assert "held artifacts" in fixture.record["finalization_complete"]["remaining_cost"]
            fixture.record["artifacts"]["api"]["receipt"]["digest"] = "sha256:" + "f" * 64
            with fixture.assertRaisesRegex(ValueError, "cleanup receipt differs"):
                fixture.finalize.get_registered("finalizer", allow_expired=True)
    finally:
        fixture.doCleanups()
