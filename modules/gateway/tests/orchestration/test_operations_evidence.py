"""An operations report cannot satisfy runtime expectations without engine receipts."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from src.agentauth.routes import require_agent_transport
from src.agentauth.run_report_routes import router
from src.orchestration.dispatch_pass import attempt_run_id
from src.orchestration.models import OrchestrationAction, OrchestrationDecision, OrchestrationExecution, OrchestrationNode
from src.orchestration.operations_evidence import observed_operations_evidence
from src.orchestration.results import _story_evidence, binding_required, observe_results
from src.orchestration.run_reports import OrchestrationRunReport, prepare_run_report, record_terminal
from tests.orchestration.test_dispatch_pass import ORG_A as ORG
from tests.orchestration.test_report_dispatch import engine, prepare, reporting, session, session_factory  # noqa: F401


async def test_report_only_prose_holds_without_runtime_receipt(session, monkeypatch):  # noqa: F811
    monkeypatch.setenv("ADP_ENGINE_OPERATIONS_EXECUTOR", "true")
    node = await prepare(session)
    node.state = "running"
    node.attempts = 1
    await session.flush()
    execution = OrchestrationExecution(
        org_id=ORG,
        flow_id=node.flow_id,
        node_id=node.id,
        cycle=1,
        phase="delivering",
        status="active",
        accepted_plan_version=1,
        claim_id="accepted-claim",
        claim_generation=1,
    )
    session.add(execution)
    await session.flush()
    session.add(
        OrchestrationAction(
            org_id=ORG,
            execution_id=execution.id,
            operation_key="unverified-worker-claim",
            kind="deployment_verification",
            status="succeeded",
            attempt=1,
            detail={"runtime_verified": True, "deployment_receipt": {"components": [{"component": "tools-facade"}]}},
        )
    )
    await session.flush()
    run_id = "operations-attempt"
    metadata = {
        "message_id": run_id,
        "tenant_id": ORG,
        "persona": "operations",
        "source_ref": {"repo": "aws-e/adp", "installation_id": 42, "provider_repository_id": 123},
        "orchestration": {
            "node_id": node.id,
            "flow_id": node.flow_id,
            "attempt": 1,
            "executor_role": "operate",
            "deployment_revisions": {"source_revision": "a" * 40, "definition_revision": "b" * 40, "default_branch": "main"},
        },
        "handoff_expect": {"accepted_plan_version": 1, "execution_id": execution.id, "claim_id": "accepted-claim", "claim_generation": 1},
    }
    report = await prepare_run_report(session, metadata)
    record_terminal(report, "complete")
    report.operations_report_receipt = {"recorded": True, "run_id": run_id, "report": "Deployed tools-facade"}
    expected = SimpleNamespace(
        node=SimpleNamespace(
            executor=SimpleNamespace(role="operate", persona="operations"),
            evidence_expectations=["runtime_verified:tools-facade"],
            repository_identity="aws-e/adp",
            required_inputs=[
                SimpleNamespace(source=prefix + value)
                for prefix, value in (
                    ("deployment_workflow:", "deploy.yml"),
                    ("deployment_source_revision:", "a" * 40),
                    ("deployment_definition_revision:", "b" * 40),
                    ("deployment_branch:", "main"),
                )
            ],
        ),
        plan_version=1,
    )
    monkeypatch.setattr("src.orchestration.operations_evidence.accepted_node_contract", AsyncMock(return_value=expected))
    dispatch = {"run_id": run_id, "attempt": 1, "conclusion_authority": "evidence", "repo": "aws-e/adp"}
    assert not binding_required(dispatch)
    assert await observed_operations_evidence(session, node, dispatch) == (None, "evidence_missing")
    source = SimpleNamespace(merged_story=AsyncMock(side_effect=AssertionError("merge cannot prove runtime")))
    assert await _story_evidence(session, node=node, dispatch=dispatch, source=source, installation_id=42) == (None, "evidence_missing")
    source.merged_story.assert_not_awaited()
    expected.node.evidence_expectations.append("verified-merge")
    assert await _story_evidence(session, node=node, dispatch=dispatch, source=source, installation_id=42) == (None, "operations_assignment_changed")
    source.merged_story.assert_not_awaited()
    monkeypatch.setenv("ADP_ENGINE_OPERATIONS_EXECUTOR", "false")
    assert binding_required(dispatch)


async def test_receipt_backed_result_records_ids_after_authenticated_report(session, session_factory, monkeypatch):  # noqa: F811
    monkeypatch.setenv("ADP_ENGINE_OPERATIONS_EXECUTOR", "true")
    node = await prepare(session)
    node.state, node.attempts = "running", 1
    execution = OrchestrationExecution(
        org_id=ORG,
        flow_id=node.flow_id,
        node_id=node.id,
        cycle=1,
        phase="delivering",
        status="active",
        accepted_plan_version=1,
        claim_id="accepted-claim",
        claim_generation=1,
    )
    session.add(execution)
    await session.flush()
    run_id = attempt_run_id(node.id, 1)
    metadata = {
        "message_id": run_id,
        "tenant_id": ORG,
        "persona": "operations",
        "source_ref": {"repo": "aws-e/adp", "installation_id": 42, "provider_repository_id": 123},
        "orchestration": {
            "node_id": node.id,
            "flow_id": node.flow_id,
            "attempt": 1,
            "executor_role": "operate",
            "deployment_revisions": {"source_revision": "a" * 40, "definition_revision": "b" * 40, "default_branch": "main"},
        },
        "handoff_expect": {"accepted_plan_version": 1, "execution_id": execution.id, "claim_id": "accepted-claim", "claim_generation": 1},
    }
    await prepare_run_report(session, metadata)
    dispatch = {
        "run_id": run_id,
        "attempt": 1,
        "arrived_at": datetime.now(UTC).isoformat(),
        "repo": "aws-e/adp",
        "conclusion_authority": "evidence",
        "issue": 4196,
    }
    session.add(
        OrchestrationDecision(
            org_id=ORG,
            flow_id=node.flow_id,
            node_id=node.id,
            kind="node_dispatched",
            actor_id="engine",
            actor_role="engine",
            actor_kind="service",
            reason=json.dumps(dispatch),
        )
    )
    contract = SimpleNamespace(
        node=SimpleNamespace(
            executor=SimpleNamespace(role="operate", persona="operations"),
            evidence_expectations=["runtime_verified:tools-facade"],
            repository_identity="aws-e/adp",
            required_inputs=[
                SimpleNamespace(source=prefix + value)
                for prefix, value in (
                    ("deployment_workflow:", "deploy.yml"),
                    ("deployment_source_revision:", "a" * 40),
                    ("deployment_definition_revision:", "b" * 40),
                    ("deployment_branch:", "main"),
                )
            ],
        ),
        plan_version=1,
    )
    monkeypatch.setattr("src.orchestration.accepted_node.accepted_node_contract", AsyncMock(return_value=contract))
    monkeypatch.setattr("src.orchestration.operations_evidence.accepted_node_contract", AsyncMock(return_value=contract))
    monkeypatch.setattr("src.shared.database.get_session_factory", lambda: session_factory)
    await session.commit()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_agent_transport] = lambda: None
    headers = {"X-Adp-Report-Credential": metadata["run_report"]["credential"]}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://gateway.test") as client:
        endpoint = "/internal/v1/agent/report"
        assert (await client.post(endpoint + "/operations", headers=headers, json={"report": "💡" * 4001})).status_code == 422
        assert (await client.post(endpoint + "/terminal", headers=headers, json={"outcome": "complete"})).status_code == 409
        attached = await client.post(endpoint + "/operations", headers=headers, json={"report": "Observed gateway-backend"})
        assert attached.status_code == 200, attached.text
        receipt_id = attached.json()["operations_report_receipt"]["receipt_id"]
        assert "report" not in attached.json()["operations_report_receipt"]
        assert (await client.post(endpoint + "/operations", headers=headers, json={"report": "Observed gateway-backend"})).status_code == 200
        assert (await client.post(endpoint + "/operations", headers=headers, json={"report": "A different report"})).status_code == 409
        assert (await client.post(endpoint + "/terminal", headers=headers, json={"outcome": "complete"})).status_code == 200
    await session.rollback()
    observation = await observe_results(session)
    assert (await session.get(OrchestrationNode, node.id)).state == "awaiting_merge"
    assert observation.reasons[node.id] == "evidence_missing"
    hold = await session.scalar(
        select(OrchestrationDecision).where(
            OrchestrationDecision.node_id == node.id,
            OrchestrationDecision.kind == "result_observed",
            OrchestrationDecision.to_state == "awaiting_merge",
        )
    )
    assert json.loads(hold.reason)["hold_reason"] == "evidence_missing"
    workflow = OrchestrationAction(
        org_id=ORG,
        execution_id=execution.id,
        operation_key="workflow-run-1",
        kind="deployment_workflow",
        status="succeeded",
        attempt=1,
        detail={"runtime_verified": True},
    )
    session.add(workflow)
    await session.flush()
    now = datetime.now(UTC)
    receipt = {
        "org_id": ORG,
        "execution_id": execution.id,
        "node_id": node.id,
        "flow_id": node.flow_id,
        "cycle": 1,
        "accepted_plan_version": 1,
        "claim_id": "accepted-claim",
        "claim_generation": 1,
        "operation_key": "runtime-receipt-1",
        "repo": "aws-e/adp",
        "source_revision": "a" * 40,
        "actual_revision": "a" * 40,
        "merge_operation_key": "merge-1",
        "workflow_operation_keys": [workflow.operation_key],
        "manifest_entry_ids": ["tools-facade"],
        "targets": [{"component": "tools-facade"}],
        "delivery_complete": True,
        "observed_at": now.isoformat(),
        "valid_until": (now + timedelta(hours=1)).isoformat(),
        "components": [
            {
                "component": "tools-facade",
                "actual_revision": "a" * 40,
                "artifact_hash": "f" * 64,
                "image_digest": "sha256:" + "f" * 64,
                "healthy": True,
                "evidence_ref": "github/actions/runs/1/artifacts/1",
                "observed_at": now.isoformat(),
                "pod_uids": ["test-pod"],
            }
        ],
    }
    receipt_action = OrchestrationAction(
        org_id=ORG,
        execution_id=execution.id,
        operation_key="runtime-receipt-1",
        kind="deployment_verification",
        status="succeeded",
        attempt=1,
        detail={"deployment_receipt": receipt},
    )
    session.add(receipt_action)
    await session.flush()
    evidence_ids = sorted([receipt_id, str(receipt_action.id)])
    await observe_results(session)
    assert (await session.get(OrchestrationNode, node.id)).state == "passed"
    decision = await session.scalar(
        select(OrchestrationDecision).where(
            OrchestrationDecision.node_id == node.id,
            OrchestrationDecision.kind == "result_observed",
            OrchestrationDecision.to_state == "passed",
        )
    )
    assert json.loads(decision.reason)["evidence_ids"] == evidence_ids
    from src.orchestration.deployment_workflow_provider import WorkflowContext
    from src.orchestration.operations_workflow_evidence import record_correlated_workflow

    monkeypatch.setattr("src.orchestration.operations_workflow_evidence.accepted_node_contract", AsyncMock(return_value=contract))
    await session.delete(receipt_action)
    await session.flush()
    raw_run = {"id": 42, "run_attempt": 1, "path": ".github/workflows/deploy.yml"}
    context = WorkflowContext(
        schema_version=1,
        repository_id=123,
        run_id=42,
        run_attempt=1,
        workflow_path=raw_run["path"],
        workflow_revision="b" * 40,
        source_revision="a" * 40,
        account_id="123456789012",
        region="us-east-1",
        resource_kind="test-target",
        resource_id="fictional-target",
        inputs={},
        correlation=run_id,
    )
    issued = SimpleNamespace(node_id=node.id, plan_version=1, workflow_allowlist={"deploy.yml"})
    binding = SimpleNamespace(repo="aws-e/adp", org_id=ORG, provider_repository_id=123)
    protected = {
        "invocation_id": {"S": run_id},
        "persona": {"S": "operations"},
        "source_revision": {"S": "a" * 40},
        "definition_revision": {"S": "b" * 40},
        "default_branch": {"S": "main"},
    }
    arguments = dict(execution=protected, binding=binding, issued=issued, raw_run=raw_run, context=context, artifact_id=99, digest="f" * 64)
    workflow_evidence_id = await record_correlated_workflow(session, **arguments)
    assert workflow_evidence_id is not None
    assert await record_correlated_workflow(session, **arguments) == workflow_evidence_id
    assert (
        await record_correlated_workflow(
            session, **{**arguments, "binding": SimpleNamespace(repo="other/repo", org_id=ORG, provider_repository_id=123)}
        )
        is None
    )
    assert (
        await record_correlated_workflow(
            session, **{**arguments, "binding": SimpleNamespace(repo="aws-e/adp", org_id=ORG, provider_repository_id=456)}
        )
        is None
    )
    report = await session.get(OrchestrationRunReport, run_id)
    report.dispatch_metadata["handoff_expect"]["claim_generation"] = 2
    assert await record_correlated_workflow(session, **arguments) is None
    report.dispatch_metadata["handoff_expect"]["claim_generation"] = 1
    assert await record_correlated_workflow(session, **{**arguments, "context": context.model_copy(update={"correlation": "wrong"})}) is None
    observation = {}
    source = SimpleNamespace(merged_story=AsyncMock(side_effect=AssertionError("merge cannot prove runtime")))
    assert await _story_evidence(session, node=node, dispatch=dispatch, source=source, installation_id=42, observation=observation) == (run_id, "")
    assert observation["evidence_ids"] == sorted([receipt_id, str(workflow_evidence_id)])
    source.merged_story.assert_not_awaited()


def test_operational_expectations_change_preview_only_when_accepted(monkeypatch):
    from src.orchestration.executor_assignment import ExecutorAssignment
    from src.orchestration.preview import ConclusionAuthority, derive_nodes
    from src.orchestration.proposal import validate_proposal
    from tests.orchestration.test_proposal import make_proposal

    monkeypatch.setenv("ADP_ENGINE_OPERATIONS_EXECUTOR", "true")
    proposal = make_proposal()
    story = proposal.nodes[0]
    story.executor = ExecutorAssignment(kind="agent", role="operate", persona="operations")
    story.evidence_expectations = ["runtime_verified:tools-facade"]
    assert not any(item.rule == "evidence_expectation_unsupported" for item in validate_proposal(proposal))
    assert derive_nodes(proposal)[story.address].concluded_by is ConclusionAuthority.EVIDENCE
    story.evidence_expectations.append("verified-merge")
    assert any(item.rule == "evidence_expectation_unsupported" for item in validate_proposal(proposal))
    story.evidence_expectations.pop()
    story.executor = ExecutorAssignment(kind="agent", role="develop", persona="developer")
    assert any(item.rule == "evidence_expectation_unsupported" for item in validate_proposal(proposal))
    assert derive_nodes(proposal)[story.address].concluded_by is ConclusionAuthority.MERGED_PULL_REQUEST
    story.evidence_expectations = []
    assert derive_nodes(proposal)[story.address].concluded_by is ConclusionAuthority.MERGED_PULL_REQUEST


async def test_three_repair_merges_advance_pins_durably_without_changing_accepted_plan(session):  # noqa: F811
    from src.orchestration.operations_repair import record_repair_merge, repair_revisions

    node = await prepare(session)
    node.state, node.attempts = "running", 1
    row = OrchestrationExecution(
        org_id=ORG,
        flow_id=node.flow_id,
        node_id=node.id,
        cycle=1,
        phase="delivering",
        status="active",
        accepted_plan_version=1,
        claim_id="claim",
        claim_generation=1,
    )
    session.add(row)
    await session.flush()
    assignment = SimpleNamespace(
        tenant_id=ORG, node_id=node.id, accepted_plan_version=1, attempt=1, claim_generation=1, invocation_id="ops-run", repository="example/service"
    )
    original = {"source_revision": "a" * 40, "definition_revision": "b" * 40, "default_branch": "main"}
    for number, letter in enumerate("cde", 1):
        args = dict(pull_number=number, head=str(number) * 40, merged={"merged": True, "sha": letter * 40})
        await record_repair_merge(session, assignment, **args)
        await session.commit()
        # A lost response/re-entry observes the same merge, never a second journal entry.
        await record_repair_merge(session, assignment, **args)
        pins = await repair_revisions(session, node_id=node.id, org_id=ORG, plan_version=1, cycle=1, pins=original)
        assert pins == {**original, "source_revision": letter * 40, "definition_revision": letter * 40}
    rows = (await session.scalars(select(OrchestrationAction).where(OrchestrationAction.execution_id == row.id))).all()
    assert len(rows) == 3
    assert original["source_revision"] == "a" * 40
    assert await repair_revisions(session, node_id=node.id, org_id=ORG, plan_version=2, cycle=1, pins=original) == original
    assignment.claim_generation = 2
    import pytest

    from src.agentauth.github_operations import OperationRefusedError

    with pytest.raises(OperationRefusedError):
        await record_repair_merge(session, assignment, pull_number=4, head="4" * 40, merged={"merged": True, "sha": "f" * 40})
