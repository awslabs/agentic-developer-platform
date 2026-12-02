"""Offline closure contract; protected live absence and retention proof is separate."""

import datetime
import hashlib
import json
import os
import tempfile
from pathlib import Path
from unittest import mock

from modules.insights.tests.devlake_poc.test_s09_cleanup import CleanupFixture


def test_reviewed_recommendations_are_bound_to_closure_results():
    from modules.insights.tests.devlake_poc.test_closure_campaign import ClosureReceiptTests, SOURCE, VERIFY

    fixture = ClosureReceiptTests("runTest")
    fixture.setUp()
    try:
        import recommendation_source
        fixture.manifest["evaluation_contract"] = {"document_sha256": "a" * 64}
        report = {"source_revision": fixture.manifest["source_revision"],
                  "evaluation_contract_sha256": "a" * 64,
                  "criteria": {key: {"outcome": "not-run", "evidence_ref": value["ref"]}
                               for key, value in fixture.manifest["criteria"].items()
                               if key not in ("S08-AC-01", "S08-AC-02")},
                  "decisions": {option: {"recommendation": "reject", "benefit_ref": "measured-benefit",
                                         "cost_ref": "measured-cost", "gaps": ["gap-1"]}
                                for option in recommendation_source.OPTIONS},
                  "gaps": {"gap-1": {"destination": "Refs #8895", "owner": "lead",
                                     "effort_ref": "measured-effort", "upstream_strategy": "compare"}},
                  "build_cost_ref": "build-cost-receipt", "customization_cost_ref": "patch-cost-receipt",
                  "review": {"pull_number": 8, "review_id": 9, "revision": "b" * 40}}
        approval = {"id": 9, "state": "APPROVED", "commit_id": "b" * 40,
                    "user": {"login": "independent-reviewer"},
                    "body": "sha256:" + recommendation_source.measurement_plan.digest(report)}
        pull = {"number": 8, "base": {"repo": {"full_name": "aws-e/adp"}}, "head": {"sha": "b" * 40},
                "user": {"login": "report-author"}}

        def reviewed(path):
            return json.dumps(approval if path.endswith("/reviews/9") else pull).encode()

        with mock.patch.object(recommendation_source, "private_json", return_value=report):
            criteria = recommendation_source.observe(fixture.manifest, fixture.plan,
                                                      {"report": "private-report"}, reviewed)
        import native_source
        mapping = SOURCE.parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"
        fixture.manifest["acceptance_mapping_sha256"] = hashlib.sha256(mapping.read_bytes()).hexdigest()
        config = {"observer_revision": "c" * 40, "recommendations": {"report": "private-report"}}
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "observation.json"
            with mock.patch.object(native_source, "private_json", side_effect=[fixture.manifest, config]), \
                    mock.patch.object(recommendation_source, "private_json", return_value=report), \
                    mock.patch.object(recommendation_source, "_review", return_value={
                        "pull": pull, "approval": approval}):
                assert native_source.main(["--manifest", "private-manifest", "--config", "private-config",
                                           "--root", directory, "--revision", "c" * 40,
                                           "--criterion-id", "S08-AC-01", "--plan", str(mapping),
                                           "--output", str(output)]) == 0
            assert json.loads(output.read_text()) == criteria[0]
        for index, criterion in enumerate(criteria, start=4995):
            key = criterion["criterion_id"]
            raw = json.dumps(criterion, sort_keys=True).encode()
            fixture.by_artifact[str(index)] = raw
            fixture.manifest["criteria"][key] = {"ref": str(index), "sha256": hashlib.sha256(raw).hexdigest()}
            fixture.bindings[key] = {**fixture.binding(
                f"devlake-criterion-{key}-{{run_id}}-{{run_attempt}}"),
                "workflow": ".github/workflows/devlake-poc-native-source.yml"}

        def transport(path):
            if path.endswith("runs/903"):
                return json.dumps({"id": 903, "run_attempt": 1, "head_sha": "c" * 40,
                                   "conclusion": "success", "event": "workflow_dispatch",
                                   "path": ".github/workflows/devlake-poc-native-source.yml@refs/heads/main"}).encode()
            if "runs/903/attempts/1/jobs" in path:
                return json.dumps({"total_count": 1, "jobs": [{"name": "observe", "conclusion": "success",
                                                               "run_id": 903, "runner_name": "controlled-runner"}]}).encode()
            raw = fixture.github(path)
            if path.endswith(("artifacts/4995", "artifacts/4996")):
                document = json.loads(raw)
                document["workflow_run"]["id"] = 903
                document["name"] = document["name"].replace("-901-1", "-903-1")
                return json.dumps(document).encode()
            return raw

        def evaluate():
            reader = fixture.reader_module.approved_reader(fixture.manifest, fixture.plan,
                                                           fixture.bindings, transport, phase="closure")
            return VERIFY.closure_document(fixture.manifest, fixture.plan, reader)

        receipt = evaluate()
        assert receipt["required_passed"] == 2 and receipt["status"] == "incomplete"
        missing_review = fixture.manifest["criteria"]["S08-AC-02"]
        original_review = fixture.by_artifact[missing_review["ref"]]
        changed = {**json.loads(original_review), "outcome": "not-run", "observer": "controlled-test-reader",
                   "evidence_ref": "private-test-observation", "observations": {"measurement": "not-run"}}
        altered = json.dumps(changed, sort_keys=True).encode()
        fixture.by_artifact[missing_review["ref"]] = altered
        missing_review["sha256"] = hashlib.sha256(altered).hexdigest()
        with fixture.assertRaisesRegex(ValueError, "reviewed recommendations differ"):
            evaluate()
        fixture.by_artifact[missing_review["ref"]] = original_review
        missing_review["sha256"] = hashlib.sha256(original_review).hexdigest()
        reference = fixture.manifest["criteria"]["S14-AC-04"]
        original = fixture.by_artifact[reference["ref"]]
        changed = {**json.loads(original), "outcome": "fail"}
        altered = json.dumps(changed, sort_keys=True).encode()
        fixture.by_artifact[reference["ref"]] = altered
        reference["sha256"] = hashlib.sha256(altered).hexdigest()
        with fixture.assertRaisesRegex(ValueError, "reviewed recommendations differ"):
            evaluate()
        fixture.by_artifact[reference["ref"]] = original
        reference["sha256"] = hashlib.sha256(original).hexdigest()
        fixture.bindings["S08-AC-01"]["artifact"] = "unrelated-{run_id}-{run_attempt}"
        with fixture.assertRaisesRegex(ValueError, "dedicated native source artifact"):
            evaluate()
        approval["user"]["login"] = "report-author"
        with mock.patch.object(recommendation_source, "private_json", return_value=report), \
                fixture.assertRaisesRegex(ValueError, "independent review"):
            recommendation_source.observe(fixture.manifest, fixture.plan,
                                          {"report": "private-report"}, reviewed)
        approval["user"]["login"] = "independent-reviewer"
        report["decisions"]["full_runtime"]["cost_ref"] = ""
        approval["body"] = "sha256:" + recommendation_source.measurement_plan.digest(report)
        with mock.patch.object(recommendation_source, "private_json", return_value=report), \
                fixture.assertRaisesRegex(ValueError, "measured costs"):
            recommendation_source.observe(fixture.manifest, fixture.plan,
                                          {"report": "private-report"}, reviewed)
    finally:
        fixture.doCleanups()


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
