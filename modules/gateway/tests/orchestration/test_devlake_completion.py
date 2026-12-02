"""A passed graph node alone does not establish the protected closure verdict."""

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.orchestration import devlake_completion as completion
from src.orchestration.repository_evaluation_contract import canonical, native_specification


@pytest.fixture
def binding(monkeypatch):
    proposal_path = Path(__file__).resolve().parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/proposal.authored.json"
    proposal = json.loads(proposal_path.read_text())
    closure = next(item for item in proposal["nodes"] if item["address"].endswith("/closure-evidence"))
    spec = native_specification(closure["evaluation"])
    criteria = [predicate.criterion_id for artifact in spec.workflows[0].artifacts for predicate in artifact.predicates]
    assert len(criteria) == 25
    selected = {
        "workflow_path": ".github/workflows/insights-poc-finalize.yml",
        "source_revision": "a" * 40,
        "definition_revision": "b" * 40,
        "run_id": 301,
        "run_attempt": 1,
    }
    node = SimpleNamespace(
        id="node",
        org_id="tenant",
        flow_id="flow",
        kind="eval",
        state="passed",
        attempts=3,
    )
    plan = SimpleNamespace(plan_hash="a" * 64, version=2, plan_document=proposal)
    workflow = {
        **selected,
        "criterion_id": "closure.workflow",
        "workflow_blob_sha": "d" * 40,
        "event": "workflow_dispatch",
        "jobs": [{"name": "finalize", "job_id": 201}],
        "artifacts": [{"artifact_id": 202, "name": "devlake-closure-301-1", "digest": "e" * 64, "path": "summary.json", "sha256": "f" * 64}],
        "criteria": [{"criterion_id": criterion_id, "passed": True} for criterion_id in criteria],
    }
    receipt = {
        "mandatory_passed": True,
        "cycle": 3,
        "org_id": "tenant",
        "flow_id": "flow",
        "node_id": "node",
        "accepted_plan_version": 2,
        "accepted_plan_hash": plan.plan_hash,
        "specification_hash": hashlib.sha256(canonical(spec.model_dump(mode="json")).encode()).hexdigest(),
        "workflows": [workflow],
        "evaluation_policy_hash": "a" * 64,
        "source_snapshot_hash": "b" * 64,
        "observed_at": datetime.now(UTC).isoformat(),
        "pull_requests": [],
        "evidence_schema": "repository-evaluation-receipt/v1",
        "live_attestation": False,
        "acceptance_decision_id": "approved",
        "harness_sha256": spec.runner.harness_sha256,
    }
    decision = SimpleNamespace(
        id="decision",
        reason=json.dumps({"action": "repository_evaluation", "receipt": receipt}),
    )
    session = SimpleNamespace(scalar=AsyncMock(return_value=decision))

    assert completion.receipt_model(spec).model_validate(receipt).mandatory_passed

    monkeypatch.setattr(
        completion,
        "accepted_evaluation",
        AsyncMock(return_value=(plan, spec, closure["address"])),
    )
    monkeypatch.setattr(
        completion,
        "accepted_contract",
        AsyncMock(return_value=(SimpleNamespace(id="approved"), spec, SimpleNamespace(policy_hash="a" * 64))),
    )
    monkeypatch.setattr(
        completion,
        "evaluation_inputs",
        AsyncMock(
            return_value=(SimpleNamespace(plan_version=2, policy=SimpleNamespace(policy_hash="a" * 64, repository_ids={spec.runner.repository})), {})
        ),
    )
    return node, plan, selected, criteria, receipt, decision, session


@pytest.mark.asyncio
async def test_read_machine_verdict_requires_exact_current_receipt(binding):
    node, plan, selected, criteria, receipt, decision, session = binding
    result = await completion.read_machine_verdict(
        session,
        node,
        decision_id="decision",
        plan_hash=plan.plan_hash,
        selected=selected,
    )
    assert result == {
        "scope": "native-machine-evaluation",
        "phase": "closure",
        "status": "passed",
        "decision_id": "decision",
        "plan_hash": plan.plan_hash,
        "accepted_plan_version": plan.version,
        "cycle": 3,
        "receipt_sha256": hashlib.sha256(canonical(receipt).encode()).hexdigest(),
    }
    assert "orchestration_decisions.org_id =" in str(session.scalar.call_args.args[0])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        None,
        "missing-supplement",
        "missing-closure-criterion",
        "wrong-pointer",
        "wrong-value",
        "wrong-original",
        "wrong-authority",
        "failed-s14",
        "extra-predicate",
    ],
)
async def test_current_native_contract_checks_s14_and_all_legacy_predicates(binding, fault):
    node, plan, selected, _, receipt, decision, session = binding
    closure = next(item for item in plan.plan_document["nodes"] if item["address"].endswith("/closure-evidence"))
    new_ids = [f"S14-AC-{number:02}" for number in range(1, 6)] + ["EC-11"]
    closure["criteria"].extend(new_ids)
    predicates = closure["evaluation"]["workflows"][0]["artifacts"][0]["predicates"]
    predicates.extend({"criterion_id": key, "pointer": f"/criteria/{key}/outcome", "operation": "equals", "expected": "pass"} for key in new_ids)
    if fault == "missing-supplement":
        predicates.pop()
    elif fault == "missing-closure-criterion":
        closure["criteria"].pop()
    elif fault == "wrong-pointer":
        predicates[-1]["pointer"] = "/criteria/EC-10/outcome"
    elif fault == "wrong-value":
        predicates[-1]["expected"] = "not-run"
    elif fault == "wrong-original":
        predicates[0]["pointer"] = "/criteria/S08-AC-02/outcome"
    elif fault == "wrong-authority":
        next(item for item in predicates if item["criterion_id"] == "closure.authority_snapshot_valid")["expected"] = False
    elif fault == "extra-predicate":
        predicates.append({"criterion_id": "unrelated", "pointer": "/status", "operation": "equals", "expected": "pass"})
    specification = native_specification(closure["evaluation"])
    completion.accepted_evaluation.return_value = (plan, specification, closure["address"])
    approval, _, policy = completion.accepted_contract.return_value
    completion.accepted_contract.return_value = (approval, specification, policy)
    receipt["specification_hash"] = hashlib.sha256(canonical(specification.model_dump(mode="json")).encode()).hexdigest()
    receipt["workflows"][0]["criteria"].extend({"criterion_id": key, "passed": True} for key in new_ids)
    if fault == "failed-s14":
        receipt["workflows"][0]["criteria"][-2]["passed"] = False
    decision.reason = json.dumps({"action": "repository_evaluation", "receipt": receipt})
    if fault is None:
        result = await completion.read_machine_verdict(session, node, decision_id="decision", plan_hash=plan.plan_hash, selected=selected)
        assert result["status"] == "passed"
    else:
        with pytest.raises(ValueError, match="native closure criteria|native predicates|closure predicates|protected closure verdict"):
            await completion.read_machine_verdict(session, node, decision_id="decision", plan_hash=plan.plan_hash, selected=selected)


@pytest.mark.asyncio
async def test_embedded_plan_verdict_has_no_invented_overlay_or_original_44_pass(binding):
    node, plan, selected, criteria, receipt, decision, session = binding
    assert len(criteria) == 25
    receipt["acceptance_decision_id"] = None
    completion.accepted_contract.return_value = None
    decision.reason = json.dumps({"action": "repository_evaluation", "receipt": receipt})
    result = await completion.read_machine_verdict(session, node, decision_id="decision", plan_hash=plan.plan_hash, selected=selected)
    assert result["scope"] == "native-machine-evaluation"
    assert "criteria" not in result


@pytest.mark.asyncio
async def test_embedded_plan_verdict_rejects_changed_policy(binding):
    node, plan, selected, _, receipt, decision, session = binding
    receipt["acceptance_decision_id"] = None
    completion.accepted_contract.return_value = None
    completion.evaluation_inputs.return_value[0].policy.policy_hash = "0" * 64
    decision.reason = json.dumps({"action": "repository_evaluation", "receipt": receipt})
    with pytest.raises(ValueError):
        await completion.read_machine_verdict(session, node, decision_id="decision", plan_hash=plan.plan_hash, selected=selected)

        ("changed-policy",)
        ("stale-policy-version",)
        ("foreign-policy-repository",)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "unpassed",
        "wrong-plan",
        "missing-decision",
        "changed-cycle",
        "changed-workflow",
        "failed-criterion",
        "missing-criterion",
        "wrong-approval",
        "unapproved",
        "changed-predicates",
        "changed-harness",
        "foreign-tenant",
        "wrong-schema",
        "changed-job",
        "changed-artifact",
        "changed-artifact-id",
    ],
)
async def test_read_machine_verdict_rejects_incomplete_or_foreign_proof(binding, fault):
    node, plan, selected, criteria, receipt, decision, session = binding
    if fault == "unpassed":
        node.state = "ready"
    elif fault == "wrong-plan":
        plan.plan_hash = "c" * 64
    elif fault == "missing-decision":
        session.scalar.return_value = None
    elif fault == "changed-cycle":
        receipt["cycle"] = 2
    elif fault == "changed-workflow":
        receipt["workflows"][0]["run_id"] = 302
    elif fault == "changed-policy":
        completion.accepted_contract.return_value[2].policy_hash = "0" * 64
    elif fault == "stale-policy-version":
        completion.evaluation_inputs.return_value[0].plan_version = 1
    elif fault == "foreign-policy-repository":
        completion.evaluation_inputs.return_value[0].policy.repository_ids = {"other/repository"}
    elif fault == "failed-criterion":
        receipt["workflows"][0]["criteria"][0]["passed"] = False
    elif fault == "missing-criterion":
        receipt["workflows"][0]["criteria"].pop()
    elif fault == "wrong-approval":
        receipt["acceptance_decision_id"] = "other"
    elif fault == "unapproved":
        completion.accepted_contract.return_value = None
    elif fault == "changed-predicates":
        receipt["workflows"][0]["criteria"][0]["criterion_id"] = "foreign-criterion"
    elif fault == "changed-harness":
        receipt["harness_sha256"] = "0" * 64
    elif fault == "foreign-tenant":
        receipt["org_id"] = "other-tenant"
    elif fault == "wrong-schema":
        accepted_plan, spec, address = completion.accepted_evaluation.return_value
        completion.accepted_evaluation.return_value = (accepted_plan, spec.model_copy(update={"evidence_schema": "workflow-evaluation/v1"}), address)
    elif fault == "changed-job":
        receipt["workflows"][0]["jobs"][0]["name"] = "other"
    elif fault == "changed-artifact":
        receipt["workflows"][0]["artifacts"][0]["name"] = "other"
    elif fault == "changed-artifact-id":
        receipt["workflows"][0]["artifacts"][0]["artifact_id"] = None
    decision.reason = json.dumps({"action": "repository_evaluation", "receipt": receipt})
    with pytest.raises(ValueError):
        await completion.read_machine_verdict(
            session,
            node,
            decision_id="decision",
            plan_hash="a" * 64,
            selected=selected,
        )
