"""Accepted predecessor receipts feed the real scheduler dispatch and its ledger."""

import asyncio
import base64
import copy
import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import tests.orchestration.test_policy_admission as policy_fixtures
from src.orchestration.deployment_manifest import DeploymentManifest, EntryStatus, ManifestEntry, WorkflowRef
from src.orchestration.deployment_workflow_provider import WorkflowProvider
from src.orchestration.dispatch_pass import publish_pending, run_dispatch_pass
from src.orchestration.merge_controller import MergeReceipt
from src.orchestration.models import (
    OrchestrationAcceptedPlan,
    OrchestrationAction,
    OrchestrationDecision,
    OrchestrationEnvironmentLease,
    OrchestrationExecution,
    OrchestrationNode,
    OrchestrationWorkClaim,
)
from src.orchestration.review_cycle import CycleBlockedError
from src.orchestration.state import NodeState
from src.orchestration.tick import run_tick
from tests.orchestration.test_policy_admission import (
    ORG_A,
    REPO,
    _config,
    _fixture,
    _make_node,
    _make_usage,
    _policy,
)

engine = policy_fixtures.engine
session = policy_fixtures.session
policy_budget_initializers = policy_fixtures.policy_budget_initializers
healthy_policy_reservations = policy_fixtures.healthy_policy_reservations
governed_work_ownership = policy_fixtures.governed_work_ownership

SOURCE = "b" * 40
FIRST = "a" * 40
BASELINE = "c" * 40
DEFINITION = "d" * 40


def _receipt(node, execution, operation_key, sha):
    before = datetime.now(UTC) - timedelta(minutes=5)
    return MergeReceipt(
        org_id=node.org_id,
        execution_id=execution.id,
        flow_id=node.flow_id,
        node_id=node.id,
        cycle=1,
        accepted_plan_version=1,
        claim_id=execution.claim_id,
        claim_generation=execution.claim_generation,
        repo=REPO,
        pr_number=41,
        provider_repository_id=12345,
        provider_pr_node_id="pr-node-41",
        reviewed_head_sha=sha,
        reviewed_base_sha=BASELINE,
        merge_sha=sha,
        review_ref="review-41",
        operation_key=operation_key,
        method="merge",
        eligibility_digest="f" * 64,
        eligibility_observed_at=before,
        merged_at=before + timedelta(minutes=1),
        observed_at=before + timedelta(minutes=2),
        adopted=False,
    )


async def _merged(session, flow, *, node_ref, sha):
    node = await _make_node(session, flow, node_ref=node_ref, state=NodeState.PASSED, attempts=1)
    execution = OrchestrationExecution(
        org_id=ORG_A,
        flow_id=flow.id,
        node_id=node.id,
        cycle=1,
        phase="delivering",
        status="concluded",
        accepted_plan_version=1,
        claim_id=f"claim-{node_ref}",
        claim_generation=1,
    )
    session.add(execution)
    await session.flush()
    key = f"merge:{node_ref}"
    receipt = _receipt(node, execution, key, sha)
    action = OrchestrationAction(
        org_id=ORG_A,
        execution_id=execution.id,
        operation_key=key,
        kind="merge_pull_request",
        status="succeeded",
        attempt=1,
        detail={"merge_receipt": receipt.model_dump(mode="json")},
    )
    session.add(action)
    session.add(
        OrchestrationDecision(
            org_id=ORG_A,
            flow_id=flow.id,
            node_id=node.id,
            kind="result_observed",
            actor_id="system:merge-controller",
            actor_kind="service",
            actor_role="engine",
            from_state="running",
            to_state="passed",
            reason=json.dumps({"attempt": 1, "merge_receipt": receipt.model_dump(mode="json")}),
        )
    )
    await _make_usage(session, node)
    await session.flush()
    return node, action


@pytest.mark.parametrize("invalid", [None, "missing_action", "changed_target", "changed_claim", "advanced_claim"])
async def test_restart_reconciles_same_release(session, engine, monkeypatch, governed_work_ownership, invalid):  # noqa: F811
    monkeypatch.setenv("ADP_ENGINE_OPERATIONS_EXECUTOR", "true")
    monkeypatch.setenv("ADP_SHARED_RUN_REPORTING_ENABLED", "true")
    monkeypatch.setenv("AGENT_RUN_CREDENTIAL_KEY", "test-only-operations-report-key")
    flow, node = await _fixture(
        session,
        policy=_policy(allowed_actions=["operate"], human_gates=[], environment_connection_ids=["conn-1"]),
    )
    plan = await session.scalar(select(OrchestrationAcceptedPlan).where(OrchestrationAcceptedPlan.flow_id == flow.id))
    approval = await session.scalar(select(OrchestrationDecision).where(OrchestrationDecision.flow_id == flow.id))
    plan.accepted_by_decision_id = approval.id
    first, _ = await _merged(session, flow, node_ref="build-1", sha=FIRST)
    second, _ = await _merged(session, flow, node_ref="build-2", sha=SOURCE)
    addresses = [f"{flow.slug}/{item.epic_ref}/{item.wave_ref}/{item.node_ref}" for item in (first, second)]
    plan.plan_document = {
        **plan.plan_document,
        "nodes": [
            *[{"address": address, "kind": "story", "title": item.title} for address, item in zip(addresses, (first, second), strict=True)],
            {
                "address": f"{flow.slug}/{node.epic_ref}/{node.wave_ref}/{node.node_ref}",
                "kind": "story",
                "title": node.title,
                "repository_identity": REPO,
                "executor": {"kind": "agent", "role": "operate", "persona": "operations"},
                "required_inputs": [
                    {"name": "workflow", "source": "deployment_workflow:gateway-deploy.yml"},
                    *[{"name": "build", "source": f"node:{address}"} for address in addresses],
                ],
                "evidence_expectations": ["runtime_verified:gateway-backend"],
                "operational_release_binding": {
                    "predecessors": [{"address": address, "receipt_kind": "verified_merge"} for address in addresses],
                    "build_prerequisites": addresses,
                    "repository": REPO,
                    "target": "env-1",
                    "component": "gateway-backend",
                    "workflows": ["gateway-deploy.yml"],
                    "default_branch": "main",
                },
            },
        ],
    }
    manifest = DeploymentManifest(
        schema_version=1,
        entries=(
            ManifestEntry(
                entry_id="env-1",
                status=EntryStatus.ENABLED,
                connection_id="conn-1",
                component_selectors=("gateway-backend",),
                workflow=WorkflowRef(path=".github/workflows/gateway-deploy.yml", definition_revision=DEFINITION),
                artifact_revision=BASELINE,
                resource_kind="eks-namespace",
                resource_id="cluster-dev/adp",
                verification_adapter="gateway-health-verification",
            ),
        ),
    )
    monkeypatch.setattr("src.orchestration.operations_release_resolution.load_packaged_manifest", lambda: manifest)

    async def contains(_binding, source, actual):
        if source == SOURCE and actual == FIRST:
            raise CycleBlockedError("not_an_ancestor")

    provider = SimpleNamespace(
        contains=AsyncMock(side_effect=contains),
        definition=AsyncMock(
            return_value=SimpleNamespace(
                approved_revision=DEFINITION,
                source_revision=SOURCE,
                dispatch_ref="main",
                dispatch_revision=SOURCE,
            )
        ),
    )
    monkeypatch.setattr("src.orchestration.operations_release_resolution.ReleaseProvider", lambda: provider)
    first_pass = await run_dispatch_pass(session, _config())
    assert first_pass.dispatched == 1 and len(first_pass.pending) == 1
    envelope = first_pass.pending[0].envelope
    deduplication_id = first_pass.pending[0].deduplication_id
    node_id, flow_id = node.id, flow.id
    action = await session.scalar(select(OrchestrationAction).where(OrchestrationAction.kind == "operations_release_binding"))
    execution = await session.scalar(select(OrchestrationExecution).where(OrchestrationExecution.node_id == node_id))
    claim = await session.get(OrchestrationWorkClaim, execution.claim_id)
    initial_claim_generation = claim.generation
    initial_leases = {lease.id for lease in (await session.scalars(select(OrchestrationEnvironmentLease))).all()}
    assert action.detail == envelope["orchestration"]["release_binding"]
    await session.commit()
    store = SimpleNamespace(_read=Mock(return_value=None))
    writer = SimpleNamespace(store=store, provision=lambda pending: pending.envelope)
    monkeypatch.setattr("src.agentauth.engine.get_engine_authority_writer", lambda: writer)
    client = SimpleNamespace(send_message=Mock(side_effect=TimeoutError("queue response lost")))
    publish_pending(first_pass, _config(), client=client)
    assert first_pass.publish_failed == 1 and client.send_message.call_count == 1
    provider.definition.side_effect = AssertionError("restart must not resolve latest main")
    provider.contains.side_effect = AssertionError("restart must not recheck latest main")
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as restarted:
        action = await restarted.get(OrchestrationAction, action.id)
        execution = await restarted.get(OrchestrationExecution, execution.id)
        if invalid == "missing_action":
            await restarted.delete(action)
        elif invalid == "changed_target":
            action.detail = {**action.detail, "target": "another-environment"}
        elif invalid == "changed_claim":
            execution.claim_generation += 1
        elif invalid == "advanced_claim":
            (await restarted.get(OrchestrationWorkClaim, claim.id)).generation += 1
        await restarted.commit()
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as restarted:
        recovered = await run_dispatch_pass(restarted, _config())
        assert recovered.dispatched == 0
        assert (len(recovered.pending) == 1) == (invalid is None)
        if invalid is None:
            assert recovered.pending[0].envelope == {key: value for key, value in envelope.items() if key != "run_report"}
            assert recovered.pending[0].deduplication_id == deduplication_id
            concurrent = await run_dispatch_pass(restarted, _config())
            assert len(concurrent.pending) == 1 and concurrent.pending[0].envelope == recovered.pending[0].envelope
            assert concurrent.pending[0].deduplication_id == deduplication_id
            barrier = Barrier(2, timeout=5)

            def provision_retry(pending):
                barrier.wait()
                return pending.envelope

            writer.provision = provision_retry
            client.send_message.side_effect = None
            await asyncio.gather(
                asyncio.to_thread(publish_pending, recovered, _config(), client=client),
                asyncio.to_thread(publish_pending, concurrent, _config(), client=client),
            )
            assert client.send_message.call_count == 3
            assert {call.kwargs["MessageDeduplicationId"] for call in client.send_message.call_args_list} == {deduplication_id}
        else:
            assert client.send_message.call_count == 1
        assert (await restarted.get(OrchestrationWorkClaim, claim.id)).generation == initial_claim_generation + (invalid == "advanced_claim")
        assert {lease.id for lease in (await restarted.scalars(select(OrchestrationEnvironmentLease))).all()} == initial_leases
        assert (await restarted.get(OrchestrationNode, node_id)).attempts == 1
        assert (await restarted.scalars(select(OrchestrationExecution).where(OrchestrationExecution.node_id == node_id))).all() == [
            await restarted.get(OrchestrationExecution, execution.id)
        ]
        assert (
            await restarted.scalars(
                select(OrchestrationDecision).where(
                    OrchestrationDecision.flow_id == flow_id,
                    OrchestrationDecision.kind == "node_dispatched",
                )
            )
        ).all()
        await restarted.commit()
    if invalid == "advanced_claim":
        store._read.assert_not_called()
    if invalid is None:
        store._read.return_value = {"status": {"S": "active"}, "workload_binding": {"S": "bound-worker"}}
        async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as restarted:
            started = await run_dispatch_pass(restarted, _config())
            assert started.pending == [] and started.dispatched == 0
            assert client.send_message.call_count == 3
            assert (await restarted.get(OrchestrationNode, node_id)).attempts == 1
    provider.definition.assert_awaited_once()


@pytest.mark.parametrize(
    ("start_pending", "invalid"),
    [
        (False, None),
        (True, None),
        (False, "wrong_action_kind"),
        (False, "missing_ancestry"),
        (False, "bounded_release_reads"),
        (False, "release_timeout"),
        (False, "skewed_merge_time"),
        (False, "missing_baseline"),
        (False, "non_predecessor"),
        (False, "wrong_target"),
        (False, "wrong_connection"),
        (False, "stale_receipt"),
        (False, "replayed_receipt"),
        (False, "wrong_component"),
        (False, "changed_definition"),
        (False, "changed_workflow_without_authority"),
        (False, "byte_equivalent_workflow"),
        (False, "changed_workflow_with_authority"),
        (False, "unreadable_manifest"),
        (False, "foreign_tenant"),
        (False, "foreign_flow"),
    ],
)
async def test_future_release_dispatch(session, monkeypatch, governed_work_ownership, start_pending, invalid):  # noqa: F811
    monkeypatch.setenv("ADP_ENGINE_OPERATIONS_EXECUTOR", "true")
    monkeypatch.setenv("ADP_SHARED_RUN_REPORTING_ENABLED", "true")
    monkeypatch.setenv("AGENT_RUN_CREDENTIAL_KEY", "test-only-operations-report-key")
    flow, node = await _fixture(
        session,
        policy=_policy(allowed_actions=["operate"], human_gates=[], environment_connection_ids=["conn-1"]),
        node_kwargs={"state": NodeState.PENDING} if start_pending else None,
    )
    plan = await session.scalar(select(OrchestrationAcceptedPlan).where(OrchestrationAcceptedPlan.flow_id == flow.id))
    approval = await session.scalar(select(OrchestrationDecision).where(OrchestrationDecision.flow_id == flow.id))
    plan.accepted_by_decision_id = approval.id
    older = []
    if invalid == "bounded_release_reads":
        older = [await _merged(session, flow, node_ref=f"older-{i}", sha=f"{i:040x}") for i in range(1, 12)]
    if invalid == "skewed_merge_time":
        second, second_action = await _merged(session, flow, node_ref="build-2", sha=SOURCE)
        first, first_action = await _merged(session, flow, node_ref="build-1", sha=FIRST)
    else:
        first, first_action = await _merged(session, flow, node_ref="build-1", sha=FIRST)
        second, second_action = await _merged(session, flow, node_ref="build-2", sha=SOURCE)
    predecessors = [item for item, _ in older] + [first, second]
    addresses = [f"{flow.slug}/{item.epic_ref}/{item.wave_ref}/{item.node_ref}" for item in predecessors]
    plan.plan_document = {
        **plan.plan_document,
        "nodes": [
            *[
                {"address": address, "kind": "story", "title": predecessor.title}
                for address, predecessor in zip(addresses, predecessors, strict=True)
            ],
            {
                "address": f"{flow.slug}/{node.epic_ref}/{node.wave_ref}/{node.node_ref}",
                "kind": "story",
                "title": node.title,
                "repository_identity": REPO,
                "executor": {"kind": "agent", "role": "operate", "persona": "operations"},
                "required_inputs": [
                    {"name": "workflow", "source": "deployment_workflow:gateway-deploy.yml"},
                    *[{"name": "build", "source": f"node:{address}"} for address in addresses],
                ],
                "evidence_expectations": ["runtime_verified:gateway-backend"],
                "operational_release_binding": {
                    "predecessors": [{"address": address, "receipt_kind": "verified_merge"} for address in addresses],
                    "build_prerequisites": addresses,
                    "repository": REPO,
                    "target": "env-1",
                    "component": "gateway-backend",
                    "workflows": ["gateway-deploy.yml"],
                    "default_branch": "main",
                },
            },
        ],
    }
    manifest = DeploymentManifest(
        schema_version=1,
        entries=(
            ManifestEntry(
                entry_id="env-1",
                status=EntryStatus.ENABLED,
                connection_id="conn-1",
                component_selectors=("gateway-backend",),
                workflow=WorkflowRef(path=".github/workflows/gateway-deploy.yml", definition_revision=DEFINITION),
                artifact_revision=BASELINE,
                resource_kind="eks-namespace",
                resource_id="cluster-dev/adp",
                verification_adapter="gateway-health-verification",
            ),
        ),
    )
    monkeypatch.setattr("src.orchestration.operations_release_resolution.load_packaged_manifest", lambda: manifest)

    async def contains(_binding, source, actual):
        if source == SOURCE and actual != SOURCE:
            raise CycleBlockedError("not_an_ancestor")

    provider = SimpleNamespace(
        contains=AsyncMock(side_effect=contains),
        definition=AsyncMock(
            return_value=SimpleNamespace(approved_revision=DEFINITION, source_revision=SOURCE, dispatch_ref="main", dispatch_revision=SOURCE)
        ),
    )
    monkeypatch.setattr("src.orchestration.operations_release_resolution.ReleaseProvider", lambda: provider)
    await session.flush()
    if start_pending:
        original_receipt = second_action.detail
        second_action.detail = {}
        await session.flush()
        blocked = await run_tick(session)
        assert node.state == NodeState.PENDING.value
        assert blocked.blocked[node.id] == [f"required_input:build:node:{addresses[1]}"]
        assert not provider.contains.await_args_list
        assert plan.plan_document["nodes"][-1]["operational_release_binding"]["build_prerequisites"] == addresses
        second_action.detail = original_receipt
        await session.flush()
        released = await run_tick(session)
        assert released.transitions_effected == 1
        assert node.state == NodeState.READY.value
    if invalid == "wrong_action_kind":
        second_action.kind = "operations_repair_merge"
    elif invalid == "missing_baseline":

        async def missing_baseline(_binding, source, actual):
            if source == BASELINE or (source == SOURCE and actual != SOURCE):
                raise CycleBlockedError("not_an_ancestor")

        provider.contains.side_effect = missing_baseline
    elif invalid == "release_timeout":

        async def never_returns(*_args, **_kwargs):
            await asyncio.Event().wait()

        monkeypatch.setattr("src.orchestration.dispatch_pass.OPERATIONS_RELEASE_TIMEOUT_SECONDS", 0.02, raising=False)
        provider.contains.side_effect = never_returns
    elif invalid == "missing_ancestry":

        async def missing_ancestry(_binding, source, actual):
            if (source, actual) in {(FIRST, SOURCE), (SOURCE, FIRST)}:
                raise CycleBlockedError("not_an_ancestor")

        provider.contains.side_effect = missing_ancestry
    elif invalid == "non_predecessor":
        unrelated, _ = await _merged(session, flow, node_ref="unrelated", sha="e" * 40)
        unrelated_address = f"{flow.slug}/{unrelated.epic_ref}/{unrelated.wave_ref}/{unrelated.node_ref}"
        document = copy.deepcopy(plan.plan_document)
        operating = document["nodes"][-1]
        operating["operational_release_binding"]["predecessors"][1]["address"] = unrelated_address
        operating["operational_release_binding"]["build_prerequisites"][1] = unrelated_address
        operating["required_inputs"][2]["source"] = f"node:{unrelated_address}"
        plan.plan_document = document
        assert unrelated_address not in {item["address"] for item in document["nodes"]}
    elif invalid in {"wrong_target", "wrong_component"}:
        document = copy.deepcopy(plan.plan_document)
        operating = document["nodes"][-1]
        if invalid == "wrong_target":
            operating["operational_release_binding"]["target"] = "unapproved-environment"
        else:
            operating["evidence_expectations"] = ["runtime_verified:other-component"]
        plan.plan_document = document
    elif invalid == "wrong_connection":
        other_manifest = DeploymentManifest(
            schema_version=manifest.schema_version,
            entries=(replace(manifest.entries[0], connection_id="outside-accepted-scope"),),
        )
        monkeypatch.setattr("src.orchestration.operations_release_resolution.load_packaged_manifest", lambda: other_manifest)
    elif invalid in {"foreign_tenant", "foreign_flow", "stale_receipt", "replayed_receipt"}:
        receipt = copy.deepcopy(first_action.detail["merge_receipt"] if invalid == "replayed_receipt" else second_action.detail["merge_receipt"])
        if invalid in {"foreign_tenant", "foreign_flow"}:
            receipt["org_id" if invalid == "foreign_tenant" else "flow_id"] = "foreign-scope"
        elif invalid == "stale_receipt":
            receipt["claim_generation"] += 1
        second_action.detail = {"merge_receipt": receipt}
        session.add(
            OrchestrationDecision(
                org_id=ORG_A,
                flow_id=flow.id,
                node_id=second.id,
                kind="result_observed",
                actor_id="system:merge-controller",
                actor_kind="service",
                actor_role="engine",
                from_state="running",
                to_state="passed",
                reason=json.dumps({"attempt": 1, "merge_receipt": receipt}),
            )
        )
    elif invalid == "changed_definition":
        provider.definition.side_effect = CycleBlockedError("deployment_workflow_revision_mismatch")
    elif invalid in {"changed_workflow_without_authority", "byte_equivalent_workflow", "changed_workflow_with_authority"}:
        if invalid == "changed_workflow_with_authority":
            document = copy.deepcopy(plan.plan_document)
            document["nodes"][-1]["operational_release_binding"]["definition_predecessor"] = addresses[1]
            plan.plan_document = document
        workflow_reader = WorkflowProvider()

        async def repository_read(binding, method, path, **kwargs):
            assert binding.repo == REPO and method == "GET"
            if path == f"/repos/{REPO}":
                payload = {"id": 12345, "default_branch": "main"}
            elif path == f"/repos/{REPO}/branches/main":
                payload = {"commit": {"sha": SOURCE}}
            else:
                assert path == f"/repos/{REPO}/contents/.github/workflows/gateway-deploy.yml"
                revision = kwargs["params"]["ref"]
                assert revision in {DEFINITION, SOURCE}
                changed = invalid != "byte_equivalent_workflow" and revision == SOURCE
                content = b"name: changed\non:\n  workflow_dispatch: {}\n" if changed else b"name: original\non:\n  workflow_dispatch: {}\n"
                payload = {
                    "type": "file",
                    "encoding": "base64",
                    "size": len(content),
                    "content": base64.b64encode(content).decode(),
                    "sha": hashlib.sha1(b"blob " + str(len(content)).encode() + b"\0" + content, usedforsecurity=False).hexdigest(),
                }
            return SimpleNamespace(json=lambda: payload)

        workflow_reader.request = AsyncMock(side_effect=repository_read)
        provider.definition.side_effect = workflow_reader.definition
    elif invalid == "unreadable_manifest":
        from src.orchestration.deployment_manifest import ManifestError

        def unreadable():
            raise ManifestError("invalid_manifest_entry", "broken")

        monkeypatch.setattr("src.orchestration.operations_release_resolution.load_packaged_manifest", unreadable)
    await session.flush()
    from src.orchestration.accepted_node import accepted_node_contract

    contract = await accepted_node_contract(session, node)
    assert contract.environment_connection_ids == frozenset({"conn-1"}), contract.environment_connection_ids
    assert contract.repository_ids == frozenset({REPO}), contract.repository_ids
    report = await run_dispatch_pass(session, _config())
    if invalid not in {None, "byte_equivalent_workflow", "changed_workflow_with_authority", "bounded_release_reads", "skewed_merge_time"}:
        assert report.dispatched == 0 and report.admission_refused == 1 and report.pending == []
        client = SimpleNamespace(send_message=Mock())
        publish_pending(report, _config(), client=client)
        client.send_message.assert_not_called()
        node_id = node.id
        await session.commit()
        session.expire_all()
        refusals = (await session.scalars(select(OrchestrationDecision).where(OrchestrationDecision.kind == "transition_rejected"))).all()
        assert len(refusals) == 1 and json.loads(refusals[0].rejection_reason)["block_code"] == "operations_release_unverified"
        assert not (await session.scalars(select(OrchestrationAction).where(OrchestrationAction.kind == "operations_release_binding"))).all()
        assert not (await session.scalars(select(OrchestrationExecution).where(OrchestrationExecution.node_id == node_id))).all()
        assert not (await session.scalars(select(OrchestrationEnvironmentLease))).all()
        assert not (await session.scalars(select(OrchestrationDecision).where(OrchestrationDecision.kind == "node_dispatched"))).all()
        await session.refresh(node)
        assert node.state == NodeState.READY.value and node.attempts == 0
        if invalid in {"foreign_tenant", "foreign_flow", "non_predecessor", "stale_receipt", "replayed_receipt", "wrong_connection"}:
            assert provider.contains.await_count == 0
            assert provider.definition.await_count == 0
        if invalid == "release_timeout":
            assert json.loads(refusals[0].rejection_reason)["detail"] == "operations_release_verification_timed_out"
        if invalid == "missing_ancestry":
            assert any(call.args[1:] == (FIRST, SOURCE) for call in provider.contains.await_args_list)
            assert any(call.args[1:] == (SOURCE, FIRST) for call in provider.contains.await_args_list)
            assert provider.definition.await_count == 0
        if invalid == "changed_workflow_without_authority":
            assert provider.definition.await_count == 1
            assert {call.kwargs["params"]["ref"] for call in workflow_reader.request.await_args_list if "params" in call.kwargs} == {
                DEFINITION,
                SOURCE,
            }
        return
    assert report.dispatched == 1, report.per_org
    envelope = report.pending[0].envelope
    assert envelope["orchestration"]["deployment_revisions"] == {
        "source_revision": SOURCE,
        "definition_revision": SOURCE if invalid == "changed_workflow_with_authority" else DEFINITION,
        "default_branch": "main",
    }
    if invalid in {"byte_equivalent_workflow", "changed_workflow_with_authority"}:
        assert provider.definition.await_count == 1
        assert provider.definition.await_args.args[1].definition_revision == (SOURCE if invalid == "changed_workflow_with_authority" else DEFINITION)
    resolution = envelope["orchestration"]["release_binding"]
    assert {item["action_id"] for item in resolution["receipts"]} == {first_action.id, second_action.id, *(action.id for _, action in older)}
    assert (resolution["target"], resolution["connection_id"], resolution["resource_id"]) == ("env-1", "conn-1", "cluster-dev/adp")
    await session.commit()
    session.expire_all()
    row = await session.scalar(select(OrchestrationAction).where(OrchestrationAction.kind == "operations_release_binding"))
    assert row is not None and row.detail == resolution
    assert any(call.args[1:] == (FIRST, SOURCE) for call in provider.contains.await_args_list)
    assert any(call.args[1:] == (BASELINE, SOURCE) for call in provider.contains.await_args_list)

    if invalid == "bounded_release_reads":
        assert provider.contains.await_count == len(predecessors)
        assert all(call.args[2] == SOURCE for call in provider.contains.await_args_list)


@pytest.mark.parametrize("cancel", [False, True])
async def test_ancestry_reads_are_bounded_and_drained(cancel):
    from src.orchestration.operations_release_resolution import _contains_all

    entered = asyncio.Event()
    release = asyncio.Event()
    active = set()
    observed = []
    peak = 0

    async def contains(_binding, source, _candidate):
        nonlocal peak
        task = asyncio.current_task()
        active.add(task)
        observed.append(source)
        peak = max(peak, len(active))
        if len(active) == 4:
            entered.set()
        try:
            await release.wait()
        finally:
            active.remove(task)

    proof = asyncio.create_task(_contains_all(SimpleNamespace(contains=contains), None, set(range(13)), 99))
    await asyncio.wait_for(entered.wait(), timeout=2)
    assert peak == 4 and len(observed) == 4
    if cancel:
        proof.cancel()
        with pytest.raises(asyncio.CancelledError):
            await proof
    else:
        release.set()
        await proof
        assert set(observed) == set(range(13))
    assert not active and peak == 4


async def test_refused_ancestry_drains_sibling_reads():
    from src.orchestration.operations_release_resolution import _contains_all

    entered = asyncio.Event()
    active = set()

    async def contains(_binding, source, _candidate):
        task = asyncio.current_task()
        active.add(task)
        if len(active) == 4:
            entered.set()
        try:
            await entered.wait()
            if source == 0:
                raise CycleBlockedError("deployment_repository_identity_mismatch")
            await asyncio.Event().wait()
        finally:
            active.remove(task)

    with pytest.raises(CycleBlockedError, match="deployment_repository_identity_mismatch"):
        await asyncio.wait_for(_contains_all(SimpleNamespace(contains=contains), None, set(range(13)), 99), timeout=2)
    assert not active
