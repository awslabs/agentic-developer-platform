"""Offline delivery assembly; controlled reports never constitute live acceptance."""

import json

import pytest

from tests.e2e.product_onboarding import product_completion_delivery as delivery
from tests.e2e.product_onboarding.test_product_completion_attempt import attempt as controlled_attempt  # noqa: F401


@pytest.fixture
def delivery_attempt(controlled_attempt, monkeypatch):  # noqa: F811 - imported pytest fixture
    attempt = controlled_attempt
    from src.orchestration.delivery_contract import DeliveryContract
    from src.orchestration.deployment_workflow_provider import WorkflowContext

    checks = (*attempt["cases"], "baseline-regression", "repeatability", "cleanup", "evidence-index")
    contract = DeliveryContract(
        schema_version=2, connection_id="fictional-connection", resource_kind="service",
        resource_id="fictional-test/service", baseline_revision="a" * 40, definition_revision="b" * 40,
        required_checks=list(checks), cleanup_required=True,
    )
    context = WorkflowContext(
        schema_version=1, repository_id=123, run_id=42, run_attempt=1,
        workflow_path=".github/workflows/example.yml", workflow_revision="b" * 40,
        source_revision="a" * 40, account_id="123456789012", region="us-east-1",
        resource_kind="service", resource_id="fictional-test/service", correlation="execution-1",
        inputs=contract.inputs,
    )
    monkeypatch.setattr(delivery, "required_cases", lambda: attempt["cases"])
    monkeypatch.setattr(delivery, "required_checks", lambda: checks)
    return attempt, context, contract


def test_assembles_all_checks_from_two_executed_passes(delivery_attempt):
    from src.orchestration.delivery_contract import WorkflowDeliveryEvidence, verify_delivery_evidence

    attempt, context, contract = delivery_attempt
    destination = delivery.publish_inventory(attempt["root"], context=context, contract=contract, component="product")
    artifact = WorkflowDeliveryEvidence.model_validate_json(destination.read_text())
    assert {check.id for check in artifact.checks} == set(contract.required_checks)
    assert artifact.cleanup == "passed" and artifact.run_attempt == 1
    assert attempt["calls"] == ["pass-1", "pass-2"]
    assert destination.stat().st_mode & 0o777 == 0o600
    for check in artifact.checks:
        assert json.loads((attempt["root"] / check.evidence_ref.removeprefix("evidence/")).read_text())
    verify_delivery_evidence(artifact, contract=contract, context=context, component="product",
                             digest="d" * 64, reference="evidence/delivery.json")


@pytest.mark.parametrize("failure", ["wrong_release", "wrong_workflow", "wrong_correlation", "wrong_attempt",
                                      "wrong_digest", "missing_aggregate", "replayed_delivery", "uncorrelated"])
def test_refuses_mismatched_contract_before_execution(delivery_attempt, failure):
    attempt, context, contract = delivery_attempt
    root = attempt["root"]
    if failure == "wrong_release":
        context = context.model_copy(update={"source_revision": "c" * 40})
    elif failure == "wrong_workflow":
        context = context.model_copy(update={"workflow_revision": "c" * 40})
    elif failure == "wrong_correlation":
        context = context.model_copy(update={"correlation": "different"})
    elif failure == "wrong_attempt":
        context = context.model_copy(update={"run_attempt": 2})
    elif failure == "wrong_digest":
        context = context.model_copy(update={"inputs": {"adp_contract_digest": "0" * 64}})
    elif failure == "missing_aggregate":
        contract = contract.model_copy(update={"required_checks": list(attempt["cases"])})
        context = context.model_copy(update={"inputs": contract.inputs})
    elif failure == "uncorrelated":
        context = context.model_copy(update={"correlation": ""})
    else:
        (root / "delivery.json").write_text("original")
    with pytest.raises(ValueError):
        delivery.publish_inventory(root, context=context, contract=contract, component="product")
    assert attempt["calls"] == []
    if failure == "replayed_delivery":
        assert (root / "delivery.json").read_text() == "original"
    else:
        assert not (root / "delivery.json").exists()


def test_second_pass_failure_keeps_first_attempt_without_publishing(delivery_attempt):
    attempt, context, contract = delivery_attempt
    def fail_second(root, results):
        if root.name == "pass-2":
            next(iter(results.values()))[0]["status"] = "failed"
    attempt["fault"] = fail_second
    with pytest.raises(ValueError, match="failed or did not execute"):
        delivery.publish_inventory(attempt["root"], context=context, contract=contract, component="product")
    assert (attempt["root"] / "pass-1" / "result.json").is_file()
    assert not (attempt["root"] / "delivery.json").exists()
