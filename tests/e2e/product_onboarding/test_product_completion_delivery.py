"""Offline delivery assembly; synthetic reports never constitute live acceptance."""

import hashlib
import json
from dataclasses import replace

import pytest

from tests.e2e.product_onboarding import product_completion_delivery as delivery
from tests.e2e.product_onboarding.product_completion_inventory import CASES


@pytest.fixture
def attempt(tmp_path, monkeypatch):
    from src.orchestration.delivery_contract import DeliveryContract
    from src.orchestration.deployment_workflow_provider import WorkflowContext

    tmp_path.chmod(0o700)
    cases = {
        "issue-8250-ac-01": replace(CASES[8250]["AC-01"], producers=("case:PR04-C01",)),
        "issue-8268-ac-02": CASES[8268]["AC-02"],
    }
    contract = DeliveryContract(
        schema_version=2,
        connection_id="fictional-connection",
        resource_kind="service",
        resource_id="fictional-test/service",
        baseline_revision="a" * 40,
        definition_revision="b" * 40,
        required_checks=list(cases),
        cleanup_required=True,
    )
    context = WorkflowContext(
        schema_version=1,
        repository_id=123,
        run_id=42,
        run_attempt=2,
        workflow_path=".github/workflows/example.yml",
        workflow_revision="b" * 40,
        source_revision="a" * 40,
        account_id="123456789012",
        region="us-east-1",
        resource_kind="service",
        resource_id="fictional-test/service",
        correlation="execution-1",
        inputs=contract.inputs,
    )
    for name, value in {
        "GITHUB_REPOSITORY_ID": context.repository_id,
        "GITHUB_RUN_ID": context.run_id,
        "GITHUB_RUN_ATTEMPT": context.run_attempt,
        "PRODUCT_EXPECTED_REVISION": context.source_revision,
        "PRODUCT_BROWSER_WORKFLOW_REVISION": context.workflow_revision,
        "PRODUCT_CORRELATION": context.correlation,
    }.items():
        monkeypatch.setenv(name, str(value))
    monkeypatch.setattr(delivery, "required_cases", lambda: cases)
    monkeypatch.setattr(delivery, "required_checks", lambda: tuple(cases))
    results = {}
    for check_id, spec in cases.items():
        directory = tmp_path / check_id
        directory.mkdir(mode=0o700)
        cleanup = directory / "cleanup.json"
        cleanup.write_text(
            json.dumps(
                {
                    "check_id": check_id,
                    "run_id": context.run_id,
                    "run_attempt": context.run_attempt,
                    "source_revision": context.source_revision,
                    "verified": True,
                }
            )
        )
        cleanup.chmod(0o600)
        report = directory / "junit.xml"
        report.write_text("<testsuite tests='1'><testcase/></testsuite>")
        report.chmod(0o600)
        results[check_id] = [
            {
                "selector": spec.producers[0],
                "status": "passed",
                "report_path": str(report),
                "report_sha256": hashlib.sha256(report.read_bytes()).hexdigest(),
                **(
                    {"run_id": "product-42-2"}
                    if spec.producers[0].startswith("case:")
                    else {
                        "tests": 1,
                        "command": ["python", "-m", "pytest", spec.producers[0]],
                    }
                ),
            }
        ]
    monkeypatch.setattr(delivery, "run_inventory", lambda root: results)
    return tmp_path, context, contract, cases, results


def test_full_regression_refuses_issue_only_and_unproduced_supplemental_checks(
    attempt, monkeypatch
):
    from tests.e2e.product_onboarding.product_completion_regression import (
        required_checks,
    )

    root, context, contract, cases, _ = attempt
    monkeypatch.setattr(delivery, "required_checks", required_checks)
    issue_cases = required_checks()[:-4]
    monkeypatch.setattr(delivery, "required_cases", lambda: dict.fromkeys(issue_cases))
    monkeypatch.setattr(
        delivery,
        "run_inventory",
        lambda _: pytest.fail("fixture claimed before check preflight"),
    )
    assert len(cases) == 2 and len(issue_cases) == 31 and len(required_checks()) == 35
    issue_contract = contract.model_copy(update={"required_checks": list(issue_cases)})
    issue_context = context.model_copy(update={"inputs": issue_contract.inputs})
    with pytest.raises(ValueError, match="contract differs"):
        delivery.publish_inventory(
            root, context=issue_context, contract=issue_contract, component="product"
        )
    complete_contract = contract.model_copy(
        update={"required_checks": list(required_checks())}
    )
    complete_context = context.model_copy(update={"inputs": complete_contract.inputs})
    with pytest.raises(ValueError, match="contract differs"):
        delivery.publish_inventory(
            root,
            context=complete_context,
            contract=complete_contract,
            component="product",
        )
    assert not (root / "delivery.json").exists()


def test_assembles_pinned_v2_evidence_from_selected_reports_and_cleanup(attempt):
    from src.orchestration.delivery_contract import (
        WorkflowDeliveryEvidence,
        verify_delivery_evidence,
    )

    root, context, contract, cases, results = attempt
    destination = delivery.publish_inventory(
        root, context=context, contract=contract, component="product"
    )
    artifact = WorkflowDeliveryEvidence.model_validate_json(destination.read_text())
    assert {check.id for check in artifact.checks} == set(cases)
    assert artifact.cleanup == "passed" and artifact.run_attempt == 2
    assert (destination.stat().st_mode & 0o777) == 0o600
    for check_id in cases:
        summary = json.loads((root / check_id / "result.json").read_text())
        assert (
            summary["observations"][0]["sha256"]
            == results[check_id][0]["report_sha256"]
        )
        assert summary["cleanup"] == f"evidence/{check_id}/cleanup.json"
    receipt = verify_delivery_evidence(
        artifact,
        contract=contract,
        context=context,
        component="product",
        digest="d" * 64,
        reference="evidence/delivery.json",
    )
    assert len(receipt.checks) == len(cases)


@pytest.mark.parametrize(
    "failure",
    [
        "missing_case",
        "skipped",
        "missing_selector",
        "wrong_release",
        "stale_correlation",
        "wrong_attempt",
        "failed_cleanup",
        "missing_cleanup",
        "changed_report",
        "foreign_report",
        "missing_command",
        "replayed_delivery",
        "wrong_environment",
        "wrong_cli_attempt",
        "symlinked_report",
        "uncorrelated_context",
    ],
)
def test_refuses_unverified_attempt_without_publishing(attempt, failure):
    root, context, contract, _, results = attempt
    check_id = "issue-8268-ac-02"
    if failure == "missing_case":
        del results[check_id]
    elif failure == "skipped":
        results[check_id][0]["status"] = "skipped"
    elif failure == "missing_selector":
        results[check_id][0]["selector"] = "other"
    elif failure == "wrong_release":
        context = context.model_copy(update={"source_revision": "c" * 40})
    elif failure == "stale_correlation":
        context = context.model_copy(
            update={"inputs": {"adp_contract_digest": "0" * 64}}
        )
    elif failure == "wrong_attempt":
        receipt = root / check_id / "cleanup.json"
        data = json.loads(receipt.read_text())
        data["run_attempt"] = 1
        receipt.write_text(json.dumps(data))
    elif failure == "failed_cleanup":
        receipt = root / check_id / "cleanup.json"
        data = json.loads(receipt.read_text())
        data["verified"] = False
        receipt.write_text(json.dumps(data))
    elif failure == "missing_cleanup":
        (root / check_id / "cleanup.json").unlink()
    elif failure == "changed_report":
        (root / check_id / "junit.xml").write_text("replaced")
    elif failure == "foreign_report":
        results[check_id][0]["report_path"] = str(
            root / "issue-8250-ac-01" / "junit.xml"
        )
    elif failure == "missing_command":
        del results[check_id][0]["command"]
    elif failure == "wrong_cli_attempt":
        results["issue-8250-ac-01"][0]["run_id"] = "product-42-1"
    elif failure == "symlinked_report":
        report = root / check_id / "junit.xml"
        report.rename(root / check_id / "retained.xml")
        report.symlink_to(root / check_id / "retained.xml")
    elif failure == "uncorrelated_context":
        context = context.model_copy(update={"correlation": ""})
        from unittest.mock import patch

        with (
            patch.dict("os.environ", {"PRODUCT_CORRELATION": ""}),
            pytest.raises(ValueError, match="correlated"),
        ):
            delivery.publish_inventory(
                root, context=context, contract=contract, component="product"
            )
        assert not (root / "delivery.json").exists()
        return
    elif failure == "wrong_environment":
        from unittest.mock import patch

        with (
            patch.dict("os.environ", {"PRODUCT_CORRELATION": "stale"}),
            pytest.raises(ValueError, match="running workflow"),
        ):
            delivery.publish_inventory(
                root, context=context, contract=contract, component="product"
            )
        assert not (root / "delivery.json").exists()
        return
    else:
        (root / "delivery.json").write_text("previous attempt")
    with pytest.raises((ValueError, OSError)):
        delivery.publish_inventory(
            root, context=context, contract=contract, component="product"
        )
    if failure != "replayed_delivery":
        assert not (root / "delivery.json").exists()
