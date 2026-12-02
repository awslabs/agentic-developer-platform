"""Owner reconciliation preserves a lost worker and settles its successful run."""

# ruff: noqa: F811
import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from src.orchestration import external_completion as completion
from src.orchestration.deployment_manifest import PhysicalTarget, TargetEvidence
from src.orchestration.environment_leases import LeaseHolder, acquire_lease, foundation_release_scope
from src.orchestration.models import OrchestrationAction, OrchestrationDecision, OrchestrationEnvironmentLease
from tests.orchestration.test_external_completion import (  # noqa: F401
    arrange,
    engine,
    governed_work_ownership,
    healthy_policy_reservations,
    policy_budget_initializers,
    session,
)


async def lost(session, monkeypatch, *, native=False):
    values = await arrange(session, monkeypatch, grouped=native)
    fixture, execution, claim, report, request, actor, provider, run, jobs = values
    node = fixture.node
    report.terminal_receipt = None
    report.worker_receipt = {"recorded_at": datetime.now(UTC).isoformat()}
    report.block_code, report.retryable = "delivery_recovery_required", False
    node.state = "failed"
    execution.status = execution.phase = "concluded"
    claim.release_reason = "abandoned"
    failure = OrchestrationDecision(
        org_id=node.org_id,
        flow_id=node.flow_id,
        node_id=node.id,
        kind="result_observed",
        actor_id="system:orchestration-results",
        actor_kind="service",
        actor_role="engine",
        from_state="running",
        to_state="failed",
        reason=json.dumps({"attempt": node.attempts, "run_id": report.run_id, "failed_execution_id": execution.id}),
    )
    session.add(failure)
    await session.flush()
    action = lease = None
    if native:
        manifest = fixture.manifest
        entry = manifest.entries[0]
        monkeypatch.setattr("src.orchestration.external_completion_release.load_packaged_manifest", lambda: manifest)
        assert report.dispatch_metadata["orchestration"]["release_binding"]["mutation_role_arn"] == entry.mutation_role_arn
        physical = PhysicalTarget(
            "aws",
            "000000000000",
            "us-east-1",
            entry.resource_kind,
            entry.resource_id,
            TargetEvidence("registered-aws-role:conn-1", datetime.now(UTC).isoformat()),
        )
        shared, owner = foundation_release_scope(
            node=node,
            flow=fixture.flow,
            entry=entry,
            component="gateway-backend",
            target=physical,
            environment="dev",
            source_revision=request.source_revision,
        )
        action = OrchestrationAction(
            org_id=node.org_id,
            execution_id=execution.id,
            kind="operations_native_release_dispatch",
            operation_key="native-release:owner-reconciliation",
            status="prepared",
            attempt=1,
            detail={
                "dispatch_started": True,
                "correlation": report.run_id,
                "repo": report.repo,
                "provider_repository_id": report.provider_repository_id,
                "workflow": "gateway-deploy.yml",
                "source_revision": request.source_revision,
                "dispatch_revision": request.workflow_revision,
                "definition_revision": request.workflow_revision,
                "release_job": {"run_id": str(request.workflow_run_id), "run_attempt": "1"},
                "shared_release": {
                    "target": asdict(physical),
                    "target_key": shared.canonical_key,
                    "owner": owner,
                    "generation": claim.generation,
                    "manifest_entry_id": entry.entry_id,
                    "environment": "dev",
                    "source_revision": request.source_revision,
                    "mutation_role_arn": entry.mutation_role_arn,
                },
            },
        )
        session.add(action)
        acquired = await acquire_lease(
            session,
            target=shared,
            holder=LeaseHolder(node.org_id, owner, claim.generation),
            manifest_entry_id=entry.entry_id,
            release_ref=request.source_revision,
        )
        assert acquired.applied
        lease = await session.scalar(
            select(OrchestrationEnvironmentLease).where(OrchestrationEnvironmentLease.canonical_target_key == shared.canonical_key)
        )
        run.update(conclusion="success", event="workflow_dispatch")
        for job in jobs:
            job["conclusion"] = "success"
        await session.flush()
    return (*values[:4], request, *values[5:], failure, action, lease)


@pytest.mark.parametrize("native", [False, True])
async def test_owner_completes_verified_work_without_fabricating_worker_exit(session, monkeypatch, governed_work_ownership, native):
    fixture, execution, claim, report, request, actor, provider, _, _, failure, action, lease = await lost(session, monkeypatch, native=native)
    preview = await completion.complete_external(session, flow_id=fixture.flow.id, actor=actor, request=request, provider=provider)
    assert fixture.node.state == "failed" and report.terminal_receipt is None
    if native:
        assert action.status == "prepared" and lease.state == "held"
    request = request.model_copy(update={"expected_snapshot": preview["snapshot"]})
    result = await completion.complete_external(session, flow_id=fixture.flow.id, actor=actor, request=request, provider=provider, accept=True)
    assert result["accepted"] and fixture.node.state == "passed" and fixture.node.attempts == 1
    assert report.terminal_receipt is None and report.block_code == "delivery_recovery_required"
    assert claim.state == "released" and claim.release_reason == "abandoned"
    decision = await session.get(OrchestrationDecision, result["decision_id"])
    record = json.loads(decision.reason)
    assert record["worker_outcome"] is None and record["worker_exit_evidence"]["decision_id"] == failure.id
    if native:
        assert action.status == "succeeded" and lease.state == "free"
        assert action.receipt_ref == f"external-completion:{decision.id}"
        assert record["native_release_action_id"] == action.id
    again = await completion.complete_external(session, flow_id=fixture.flow.id, actor=actor, request=request, provider=provider, accept=True)
    assert not again["created"] and again["decision_id"] == result["decision_id"]


@pytest.mark.parametrize("changed", ["actor", "failure_scope", "missing_failure", "no_worker", "claim_generation", "pending_execution", "block"])
async def test_missing_terminal_requires_the_exact_settled_worker_loss(session, monkeypatch, governed_work_ownership, changed):
    fixture, execution, claim, report, request, actor, provider, _, _, failure, _, _ = await lost(session, monkeypatch)
    if changed in {"actor", "failure_scope"}:
        session.add(
            OrchestrationDecision(
                org_id=failure.org_id,
                flow_id=failure.flow_id,
                node_id=failure.node_id,
                kind=failure.kind,
                actor_id=failure.actor_id,
                actor_role=failure.actor_role,
                actor_kind="human" if changed == "actor" else "service",
                from_state="running",
                to_state="failed",
                reason=failure.reason
                if changed == "actor"
                else json.dumps({"attempt": 2, "run_id": report.run_id, "failed_execution_id": execution.id}),
                created_at=failure.created_at + timedelta(seconds=1),
            )
        )
    elif changed == "missing_failure":
        await session.delete(failure)
    elif changed == "no_worker":
        report.worker_receipt = None
    elif changed == "claim_generation":
        claim.generation += 1
    elif changed == "pending_execution":
        execution.pending_action_key = "unfinished-action"
    else:
        report.block_code = "different_failure"
    await session.flush()
    with pytest.raises(completion.ExternalCompletionError, match="worker_exit_unverified"):
        await completion.complete_external(session, flow_id=fixture.flow.id, actor=actor, request=request, provider=provider)
    assert fixture.node.state == "failed" and report.terminal_receipt is None


@pytest.mark.parametrize("changed", ["run", "source", "workflow_failed", "job_active", "lease_owner", "publication", "another_effect"])
async def test_native_completion_cannot_settle_changed_or_unverified_effects(session, monkeypatch, governed_work_ownership, changed):
    fixture, execution, _, report, request, actor, provider, run, jobs, _, action, lease = await lost(session, monkeypatch, native=True)
    if changed == "run":
        request = request.model_copy(update={"workflow_run_id": 100})
    elif changed == "source":
        action.detail = {**action.detail, "source_revision": "f" * 40}
    elif changed == "workflow_failed":
        run["conclusion"] = "failure"
    elif changed == "job_active":
        jobs[-1]["status"] = "in_progress"
    elif changed == "lease_owner":
        lease.owner_action_id = "another-owner"
    elif changed == "publication":
        lease.publication_pending_digest = "e" * 64
    else:
        session.add(
            OrchestrationAction(
                org_id=fixture.node.org_id, execution_id=execution.id, kind="other_effect", operation_key="other", status="unknown", attempt=1
            )
        )
    await session.flush()
    with pytest.raises(completion.ExternalCompletionError):
        await completion.complete_external(session, flow_id=fixture.flow.id, actor=actor, request=request, provider=provider)
    assert fixture.node.state == "failed" and report.terminal_receipt is None and action.status == "prepared" and lease.state == "held"


async def test_native_lease_change_after_preview_refuses_acceptance(session, monkeypatch, governed_work_ownership):
    fixture, _, _, report, request, actor, provider, _, _, _, action, lease = await lost(session, monkeypatch, native=True)
    preview = await completion.complete_external(session, flow_id=fixture.flow.id, actor=actor, request=request, provider=provider)
    lease.revision += 1
    await session.flush()
    with pytest.raises(completion.ExternalCompletionError, match="completion_snapshot_changed"):
        await completion.complete_external(
            session,
            flow_id=fixture.flow.id,
            actor=actor,
            provider=provider,
            accept=True,
            request=request.model_copy(update={"expected_snapshot": preview["snapshot"]}),
        )
    assert fixture.node.state == "failed" and report.terminal_receipt is None and action.status == "prepared" and lease.state == "held"
