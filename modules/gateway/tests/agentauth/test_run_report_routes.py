"""Authenticated shared-role reporting through the real route and binding store."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from src.agentauth.routes import require_agent_transport
from src.agentauth.run_report_routes import router
from src.orchestration.dispatch_pass import attempt_run_id
from src.orchestration.models import OrchestrationDecision, OrchestrationFlow, OrchestrationNode, OrchestrationPullRequestBinding
from src.orchestration.pr_bindings import PullRequestIdentity
from src.orchestration.pr_identity import PrIdentityError
from src.orchestration.run_reports import OrchestrationRunReport, RunReportError, prepare_run_report
from src.shared.models.organization import Organization

URL = "/internal/v1/agent/report"
PR = PullRequestIdentity(42, "PR_known", "org/repo", 52, "a" * 40)


async def test_task_board_is_scoped_monotonic_and_retained_after_failure(reports):
    board = {"generation": 1, "sequence": 2, "observed_at": "2026-10-30T10:00:00Z", "text": "- ☐ `test` T1 — Verify"}
    client, headers = reports.client, reports.headers
    assert (await client.post(URL + "/task-board", headers=headers, json=board)).status_code == 409
    async with reports.sessions() as session:
        row = await session.get(OrchestrationRunReport, reports.envelope["message_id"])
        row.worker_receipt = {"run_id": row.run_id, "attempt": 1}
        await session.commit()
    assert (await client.post(URL + "/task-board", headers=headers, json=board)).status_code == 200
    assert (await client.post(URL + "/task-board", headers=headers, json={**board, "sequence": 1, "text": "old"})).status_code == 200
    assert (await client.post(URL + "/task-board", headers=headers, json={**board, "run_id": "another"})).status_code == 422
    assert (await client.post(URL + "/task-board", headers={"X-Adp-Report-Credential": "bad"}, json=board)).status_code == 404
    assert (await client.post(URL + "/terminal", headers=headers, json={"outcome": "failed"})).status_code == 200
    assert (await client.post(URL + "/task-board", headers=headers, json={**board, "sequence": 3})).status_code == 409
    async with reports.sessions() as session:
        row = await session.get(OrchestrationRunReport, reports.envelope["message_id"])
        assert row.task_board_snapshot["text"] == board["text"]
        assert row.terminal_receipt["outcome"] == "failed"


@pytest.fixture
async def reports(db_session_factory, monkeypatch):
    monkeypatch.setenv("AGENT_AUTHORITY_ENABLED", "false")
    monkeypatch.setenv("AGENT_RUN_CREDENTIAL_KEY", "test-key-for-shared-role-reports")
    async with db_session_factory() as session:
        session.add(Organization(id="org", name="org", github_installation_ids=["123"]))
        flow = OrchestrationFlow(org_id="org", slug="flow", title="flow", state="running")
        session.add(flow)
        await session.flush()
        node = OrchestrationNode(
            org_id="org",
            flow_id=flow.id,
            epic_ref="e",
            wave_ref="w",
            node_ref="n",
            kind="story",
            state="running",
            title="story",
            issue_ref="50",
            attempts=1,
        )
        session.add(node)
        await session.flush()
        run_id = attempt_run_id(node.id, 1)
        envelope = {
            "message_id": run_id,
            "tenant_id": "org",
            "persona": "developer",
            "pr_binding_required": True,
            "orchestration": {"node_id": node.id, "flow_id": flow.id, "attempt": 1},
            "source_ref": {"repo": PR.repo, "installation_id": 123, "provider_repository_id": 42},
        }
        session.add(
            OrchestrationDecision(
                org_id="org",
                flow_id=flow.id,
                node_id=node.id,
                kind="node_dispatched",
                actor_id="engine",
                actor_role="engine",
                actor_kind="service",
                reason=json.dumps(
                    {"run_id": run_id, "attempt": 1, "repo": PR.repo, "issue": 50, "installation_id": 123, "pr_binding_required": True}
                ),
            )
        )
        await prepare_run_report(session, envelope)
        await session.commit()
    monkeypatch.setattr("src.shared.database.get_session_factory", lambda: db_session_factory)
    provider = AsyncMock(return_value=PR)
    monkeypatch.setattr("src.orchestration.pr_identity.resolve_pr_identity", provider)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_agent_transport] = lambda: None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://gateway.test") as client:
        yield SimpleNamespace(
            client=client,
            provider=provider,
            sessions=db_session_factory,
            node=node,
            envelope=envelope,
            headers={"X-Adp-Report-Credential": envelope["run_report"]["credential"]},
        )


async def test_non_operations_assignment_cannot_attach_report(reports, monkeypatch):
    monkeypatch.setenv("ADP_ENGINE_OPERATIONS_EXECUTOR", "true")
    endpoint = URL + "/operations"
    assert (await reports.client.post(endpoint, headers=reports.headers, json={"report": "Not an operation"})).status_code == 404
    async with reports.sessions() as session:
        row = await session.get(OrchestrationRunReport, reports.envelope["message_id"])
        assert row.operations_report_receipt is None


async def test_authority_off_lost_reply_readback_and_terminal(reports):
    r = reports
    first = await r.client.post(URL + "/pull-request", headers=r.headers, json=PR.__dict__)
    assert first.status_code == 200, first.text
    assert first.json()["binding_receipt"]["head_sha"] == PR.head_sha
    retry = await r.client.post(URL + "/pull-request", headers=r.headers, json=PR.__dict__)
    readback = await r.client.get(URL, headers=r.headers)
    assert retry.json()["binding_receipt"] == readback.json()["binding_receipt"]
    assert r.provider.await_count == 1
    done = await r.client.post(URL + "/terminal", headers=r.headers, json={"outcome": "complete"})
    assert done.json()["terminal_receipt"]["outcome"] == "complete"
    async with r.sessions() as session:
        assert len(list(await session.scalars(select(OrchestrationPullRequestBinding)))) == 1
        row = await session.get(OrchestrationRunReport, r.envelope["message_id"])
        assert "credential" not in json.dumps(row.dispatch_metadata)
        assert row.credential_hash != r.headers["X-Adp-Report-Credential"]


async def test_provider_outage_persists_candidate_for_new_worker(reports):
    r = reports
    r.provider.side_effect = PrIdentityError("unavailable")
    response = await r.client.post(URL + "/pull-request", headers=r.headers, json=PR.__dict__)
    assert response.json()["block_code"] == "pr_identity_unavailable"
    assert response.json()["candidate_pr"]["head_sha"] == PR.head_sha
    assert response.json()["retryable"] is True
    r.provider.side_effect = None
    recovered = await r.client.post(URL + "/pull-request/retry", headers=r.headers, json={})
    assert recovered.json()["binding_receipt"]["bound"] is True


@pytest.mark.parametrize(
    "change,code",
    [
        ({"head_sha": "b" * 40}, "head_moved"),
        ({"provider_pr_node_id": "PR_wrong"}, "incomplete_identity"),
        ({"provider_repository_id": 43}, "repository_mismatch"),
    ],
)
async def test_wrong_exact_evidence_stays_typed_block(reports, change, code):
    response = await reports.client.post(URL + "/pull-request", headers=reports.headers, json={**PR.__dict__, **change})
    assert response.json()["block_code"] == code
    assert response.json()["binding_receipt"] is None
    assert response.json()["retryable"] is False


async def test_no_self_asserted_run_or_tenant_auth(reports):
    r = reports
    assert (await r.client.get(URL, headers={"X-Agent-RunId": "run"})).status_code == 404
    assert (await r.client.post(URL + "/pull-request", headers=r.headers, json={**PR.__dict__, "run_id": "victim"})).status_code == 422
    assert (await r.client.post(URL + "/terminal", headers=r.headers, json={"outcome": "complete"})).status_code == 409
    async with r.sessions() as session:
        node = await session.get(OrchestrationNode, r.node.id)
        node.attempts = 2
        await session.commit()
    assert (await r.client.get(URL, headers=r.headers)).status_code == 404


async def test_required_developer_cannot_acknowledge_a_reviewer_artifact(reports):
    response = await reports.client.post(URL + "/pull-request", headers=reports.headers, json={**PR.__dict__, "reviewer_artifact": True})
    assert response.status_code == 409 and response.json()["detail"] == "implementation_binding_required"
    reports.provider.assert_not_awaited()
    async with reports.sessions() as session:
        row = await session.get(OrchestrationRunReport, reports.envelope["message_id"])
        assert row.candidate_pr is None and row.binding_receipt is None
        assert await session.scalar(select(OrchestrationPullRequestBinding)) is None


@pytest.mark.parametrize("persona,required", [("reviewer", True), ("agent-codex-reviewer", True), ("developer", False)])
async def test_reviewer_and_nonrequired_assignments_keep_artifact_reporting(reports, persona, required):
    async with reports.sessions() as session:
        row = await session.get(OrchestrationRunReport, reports.envelope["message_id"])
        row.persona = persona
        row.dispatch_metadata = {**row.dispatch_metadata, "persona": persona, "pr_binding_required": required}
        await session.commit()
    bound = await reports.client.post(URL + "/pull-request", headers=reports.headers, json={**PR.__dict__, "reviewer_artifact": True})
    assert bound.status_code == 200 and bound.json()["binding_receipt"]["role"] == "reviewer_artifact"
    assert bound.json()["binding_receipt"]["state"] == "active"
    assert (await reports.client.post(URL + "/terminal", headers=reports.headers, json={"outcome": "complete"})).status_code == 200


@pytest.mark.parametrize(
    "receipt",
    [None, {}, {"arbitrary": "value"}, [], "malformed", {"bound": True}],
)
async def test_malformed_binding_receipt_never_completes_developer(reports, receipt):
    async with reports.sessions() as session:
        row = await session.get(OrchestrationRunReport, reports.envelope["message_id"])
        row.binding_receipt = receipt
        await session.commit()
    response = await reports.client.post(URL + "/terminal", headers=reports.headers, json={"outcome": "complete"})
    assert response.status_code == 409 and response.json()["detail"] == "pr_binding_unacknowledged"
    # Failure reporting remains possible without claiming successful delivery.
    assert (await reports.client.post(URL + "/terminal", headers=reports.headers, json={"outcome": "failed"})).status_code == 200


@pytest.mark.parametrize(
    "change",
    [
        {"bound": False},
        {"run_id": "other-run"},
        {"attempt": 2},
        {"node_id": "other-node"},
        {"repo": "other/repo"},
        {"provider_repository_id": 99},
        {"provider_pr_node_id": ""},
        {"head_sha": "short"},
        {"role": "reviewer_artifact"},
        {"state": "superseded"},
    ],
)
async def test_terminal_requires_active_implementation_receipt_for_exact_assignment(reports, change):
    result = await reports.client.post(URL + "/pull-request", headers=reports.headers, json=PR.__dict__)
    assert result.status_code == 200
    async with reports.sessions() as session:
        row = await session.get(OrchestrationRunReport, reports.envelope["message_id"])
        row.binding_receipt = {**row.binding_receipt, **change}
        await session.commit()
    response = await reports.client.post(URL + "/terminal", headers=reports.headers, json={"outcome": "complete"})
    assert response.status_code == 409 and response.json()["detail"] == "pr_binding_unacknowledged"


async def test_report_token_reconstructs_after_dispatch_publish_crash(reports, monkeypatch):
    r = reports
    envelope = {k: v for k, v in r.envelope.items() if k != "run_report"}
    async with r.sessions() as session:
        await prepare_run_report(session, envelope)
    assert envelope["run_report"] == r.envelope["run_report"]
    monkeypatch.delenv("AGENT_RUN_CREDENTIAL_KEY")
    async with r.sessions() as session:
        with pytest.raises(RunReportError, match="report_signing_key_unavailable"):
            await prepare_run_report(session, envelope)


@pytest.mark.parametrize("condition", ["cancelled", "expired", "foreign_flow"])
async def test_cancel_expiry_and_tenant_scope_revoke_reports(reports, condition):
    from datetime import timedelta

    from src.shared.models.base import utcnow

    r = reports
    async with r.sessions() as session:
        row = await session.get(OrchestrationRunReport, r.envelope["message_id"])
        if condition == "expired":
            row.expires_at = utcnow() - timedelta(seconds=1)
        else:
            flow = await session.get(OrchestrationFlow, row.flow_id)
            if condition == "cancelled":
                flow.state = "cancelled"
            else:
                flow.org_id = "other"
        await session.commit()
    assert (await r.client.get(URL, headers=r.headers)).status_code == 404


async def test_operator_recovery_block_is_typed_and_complete_requires_review(reports):
    r = reports
    block = await r.client.post(URL + "/block", headers=r.headers, json={"code": "delivery_recovery_required"})
    assert block.json()["block_code"] == "delivery_recovery_required"
    assert block.json()["retryable"] is False
    async with r.sessions() as session:
        row = await session.get(OrchestrationRunReport, r.envelope["message_id"])
        row.dispatch_metadata = {**row.dispatch_metadata, "review_expect": {"head_sha": PR.head_sha}, "pr_binding_required": False}
        await session.commit()
    result = await r.client.post(URL + "/terminal", headers=r.headers, json={"outcome": "complete"})
    assert result.status_code == 409
    assert result.json()["detail"] == "review_result_unacknowledged"


async def test_pending_flow_can_accept_current_assignment_and_start_only_once(reports):
    r = reports
    async with r.sessions() as session:
        flow = await session.get(OrchestrationFlow, r.node.flow_id)
        flow.state = "pending"  # Live legacy Superplane shape.
        await session.commit()
    assert (await r.client.get(URL, headers=r.headers)).status_code == 200
    first = await r.client.post(URL + "/started", headers=r.headers, json={"ownership_nonce": "a" * 32})
    replay = await r.client.post(URL + "/started", headers=r.headers, json={"ownership_nonce": "a" * 32})
    rival = await r.client.post(URL + "/started", headers=r.headers, json={"ownership_nonce": "b" * 32})
    assert first.json()["worker_receipt"] == replay.json()["worker_receipt"]
    assert rival.status_code == 409


@pytest.mark.parametrize("block", ["execution_assignment_unverifiable", "delivery_recovery_required", "report_spool_unavailable"])
@pytest.mark.parametrize("existing_receipt", [False, True])
async def test_start_clears_only_resolved_assignment_or_new_delivery_recovery_block(reports, block, existing_receipt):
    body = {"ownership_nonce": "a" * 32}
    if existing_receipt:
        assert (await reports.client.post(URL + "/started", headers=reports.headers, json=body)).status_code == 200
    async with reports.sessions() as session:
        row = await session.get(OrchestrationRunReport, reports.envelope["message_id"])
        row.block_code, row.retryable = block, True
        await session.commit()
    response = await reports.client.post(URL + "/started", headers=reports.headers, json=body)
    assert response.status_code == 200
    assert response.json()["worker_receipt"]
    resolved = block == "execution_assignment_unverifiable" or (block == "delivery_recovery_required" and not existing_receipt)
    assert response.json()["block_code"] == (None if resolved else block)
    assert response.json()["retryable"] is not resolved


async def test_real_observer_requires_sql_handoff_and_ignores_advisory_completion(reports):
    from unittest.mock import MagicMock

    from src.orchestration.results import observe_results

    r = reports
    store = MagicMock()
    store.get.return_value = {"status": "complete"}
    async with r.sessions() as session:
        result = await observe_results(session, run_store=store)
        assert result.waiting == 1
        assert (await session.get(OrchestrationNode, r.node.id)).state == "running"
    store.get.assert_not_called()


async def test_real_observer_completes_after_authenticated_report_despite_ddb_outage(reports):
    from unittest.mock import MagicMock

    from src.orchestration.pr_bindings import MergeEvidence
    from src.orchestration.results import observe_results

    r = reports
    assert (await r.client.post(URL + "/pull-request", headers=r.headers, json=PR.__dict__)).json()["binding_receipt"]
    assert (await r.client.post(URL + "/terminal", headers=r.headers, json={"outcome": "complete"})).status_code == 200
    store = MagicMock()
    store.get.side_effect = RuntimeError("DDB unavailable")
    source = SimpleNamespace(
        bound_pull_request=AsyncMock(
            return_value=MergeEvidence(
                merged=True,
                head_sha=PR.head_sha,
                checks_successful=True,
                review_approved=True,
                merge_commit_sha="b" * 40,
                merged_at="2026-09-21T01:00:00Z",
                url="https://github.com/org/repo/pull/52",
                provider_repository_id=PR.provider_repository_id,
                provider_pr_node_id=PR.provider_pr_node_id,
            )
        )
    )
    async with r.sessions() as session:
        result = await observe_results(session, run_store=store, evidence=source)
        assert result.errors == 0
        assert (await session.get(OrchestrationNode, r.node.id)).state == "passed"
    store.get.assert_not_called()


async def test_real_observer_rejects_receipt_identity_disagreement(reports):
    from unittest.mock import MagicMock

    from src.orchestration.results import observe_results

    r = reports
    async with r.sessions() as session:
        row = await session.get(OrchestrationRunReport, r.envelope["message_id"])
        row.terminal_receipt = {
            "contract_version": 1,
            "run_id": row.run_id,
            "attempt": 2,
            "outcome": "complete",
            "recorded_at": "2026-09-21T01:00:00Z",
        }
        await session.commit()
        store = MagicMock()
        result = await observe_results(session, run_store=store)
        assert result.errors == 1
        assert (await session.get(OrchestrationNode, r.node.id)).state == "running"
        store.get.assert_not_called()


async def test_worker_cannot_start_after_governed_authority_expires(reports, monkeypatch):
    from src.orchestration.review_cycle import CycleBlockedError

    authorizer = AsyncMock(side_effect=CycleBlockedError("policy_expired"))
    monkeypatch.setattr(
        "src.orchestration.policy_admission.load_in_force_policy", AsyncMock(return_value=SimpleNamespace(policy=object(), refusal=None))
    )
    monkeypatch.setattr("src.orchestration.shared_policy.authorize_shared_model", authorizer)
    response = await reports.client.post(URL + "/started", headers=reports.headers, json={"ownership_nonce": "a" * 32})
    assert response.status_code == 409 and response.json()["detail"] == "policy_expired"
    readback = await reports.client.get(URL, headers=reports.headers)
    assert readback.json()["worker_receipt"] is None and readback.json()["block_code"] == "policy_expired"


async def test_terminal_failure_diagnostics_are_bounded_and_immutable(reports):
    r = reports
    failure = {"category": "authentication", "exit_code": 1}
    payload = {"outcome": "failed", "failure": failure}
    first = await r.client.post(URL + "/terminal", headers=r.headers, json=payload)
    assert first.status_code == 200, first.text
    assert first.json()["terminal_receipt"]["failure"] == failure
    retry = await r.client.post(URL + "/terminal", headers=r.headers, json=payload)
    assert retry.json()["terminal_receipt"] == first.json()["terminal_receipt"]
    conflict = await r.client.post(
        URL + "/terminal", headers=r.headers, json={"outcome": "failed", "failure": {"category": "unknown", "exit_code": 1}}
    )
    assert conflict.status_code == 409
    malformed = await r.client.post(URL + "/terminal", headers=r.headers, json={"outcome": "failed", "failure": {**failure, "raw_token": "secret"}})
    assert malformed.status_code == 422


async def test_success_cannot_carry_failure_metadata(reports):
    result = await reports.client.post(
        URL + "/terminal", headers=reports.headers, json={"outcome": "complete", "failure": {"category": "unknown", "exit_code": 0}}
    )
    assert result.status_code == 409
    assert result.json()["detail"] == "failure_requires_failed_outcome"


@pytest.mark.parametrize("merged", [False, True])
async def test_terminal_merge_gate_precedes_success_receipt(reports, monkeypatch, merged):
    from unittest.mock import AsyncMock

    from src.orchestration.run_reports import RunReportError

    await reports.client.post(URL + "/pull-request", headers=reports.headers, json=PR.__dict__)
    gate = AsyncMock(side_effect=None if merged else RunReportError("reviewer_merge_not_delivered"))
    monkeypatch.setattr("src.orchestration.review_assignment.require_reviewer_merge", gate)
    response = await reports.client.post(URL + "/terminal", headers=reports.headers, json={"outcome": "complete"})
    assert response.status_code == (200 if merged else 409)
    assert gate.call_args.kwargs["run_id"] == reports.envelope["message_id"]
    async with reports.sessions() as session:
        row = await session.get(OrchestrationRunReport, reports.envelope["message_id"])
        assert bool(row.terminal_receipt) is merged


# --- Gateway-held spool for protected worker identities (#7392) -------------


def _marker(reports, phase="executing", **extra):
    return {
        "contract_version": 1,
        "run_id": reports.envelope["message_id"],
        "attempt": 1,
        "repo": PR.repo,
        "phase": phase,
        "candidate_pr": None,
        **extra,
    }


def test_protected_dispatch_contract_selects_the_gateway_spool(monkeypatch):
    from src.orchestration.run_reports import report_contract

    credential = "adprpt1." + "x" * 43
    monkeypatch.setenv("AGENT_AUTHORITY_ENABLED", "true")
    assert report_contract(credential) == {"contract_version": 1, "credential": credential, "spool": "gateway"}
    monkeypatch.setenv("AGENT_AUTHORITY_ENABLED", "false")
    assert report_contract(credential) == {"contract_version": 1, "credential": credential}


async def test_spool_round_trip_mirrors_bucket_precondition_and_scope(reports):
    r = reports
    empty = await r.client.get(URL + "/spool", headers=r.headers)
    assert empty.status_code == 200 and empty.json()["spool_document"] is None
    created = await r.client.post(URL + "/spool", headers=r.headers, json={"document": _marker(r), "create": True})
    assert created.status_code == 200, created.text
    assert created.json()["spool_document"] == _marker(r) and created.json()["run_id"] == r.envelope["message_id"]
    rival = await r.client.post(URL + "/spool", headers=r.headers, json={"document": _marker(r), "create": True})
    assert rival.status_code == 409 and rival.json()["detail"] == "spool_exists"
    candidate = {"repo": PR.repo, "pr_number": 42, "head_sha": PR.head_sha}
    updated = await r.client.post(URL + "/spool", headers=r.headers, json={"document": _marker(r, "candidate", candidate_pr=candidate)})
    assert updated.status_code == 200 and updated.json()["spool_document"]["candidate_pr"] == candidate
    readback = await r.client.get(URL + "/spool", headers=r.headers)
    assert readback.json()["spool_document"]["phase"] == "candidate"
    snapshot = await r.client.get(URL, headers=r.headers)
    assert snapshot.json()["worker_receipt"] is None and snapshot.json()["terminal_receipt"] is None
    assert "spool_document" not in snapshot.json()
    async with r.sessions() as session:
        row = await session.get(OrchestrationRunReport, r.envelope["message_id"])
        assert row.spool_document["phase"] == "candidate" and row.worker_receipt is None


@pytest.mark.parametrize(
    "change",
    [
        {"run_id": "other"},
        {"attempt": 2},
        {"repo": "org/other"},
        {"phase": "done"},
        {"extra": True},
        {"phase": "failed"},
        {"phase": "failed", "ownership_nonce": "zz" * 16},
        {"phase": "failed", "ownership_nonce": "a" * 32, "failure": {"category": "bogus", "exit_code": 1}},
        {"phase": "review", "ownership_nonce": "a" * 32, "review_content": ""},
    ],
)
async def test_spool_refuses_markers_that_do_not_name_this_assignment(reports, change):
    r = reports
    refused = await r.client.post(URL + "/spool", headers=r.headers, json={"document": _marker(r) | change, "create": True})
    assert refused.status_code == 422 and refused.json()["detail"] == "report_spool_scope_mismatch"
    assert (await r.client.get(URL + "/spool", headers=r.headers)).json()["spool_document"] is None


@pytest.mark.parametrize(
    "document",
    [
        {"phase": "failed", "ownership_nonce": "a" * 32},
        {"phase": "failed", "ownership_nonce": "a" * 32, "failure": {"category": "deadline", "exit_code": 124}},
        {"phase": "review", "ownership_nonce": "a" * 32, "review_content": "## Review\nok"},
    ],
)
async def test_spool_accepts_every_marker_shape_the_worker_writes(reports, document):
    r = reports
    stored = await r.client.post(URL + "/spool", headers=r.headers, json={"document": _marker(r) | document})
    assert stored.status_code == 200, stored.text
    assert stored.json()["spool_document"] == _marker(r) | document


async def test_spool_requires_the_report_capability(reports):
    r = reports
    assert (await r.client.get(URL + "/spool")).status_code == 404
    assert (await r.client.get(URL + "/spool", headers={"X-Adp-Report-Credential": "adprpt1." + "y" * 43})).status_code == 404
    stolen = await r.client.post(URL + "/spool", headers={"X-Adp-Report-Credential": "adprpt1." + "y" * 43}, json={"document": _marker(r)})
    assert stolen.status_code == 404


# --- Unstarted assignments settle on the trusted startup fence (#7393) --------


def _fenced_failure(reports):
    return {
        "tenant_id": "org",
        "engine_node_id": reports.node.id,
        "engine_attempt": 1,
        "status": "failed",
        "status_source": "protected_execution",
        "terminal_outcome": "cancelled",
        "failure_reason": "worker_startup_deadline_exceeded",
        "persona": "developer",
    }


async def test_real_observer_settles_unstarted_assignment_once_the_startup_fence_exists(reports, monkeypatch):
    from unittest.mock import MagicMock

    from src.orchestration import results
    from src.orchestration.results import observe_results

    r = reports
    fence = AsyncMock(return_value=_fenced_failure(r))
    monkeypatch.setattr(results, "protected_failure_for_assignment", fence)
    store = MagicMock()
    async with r.sessions() as session:
        result = await observe_results(session, run_store=store)
        assert result.waiting == 0, result
        node = await session.get(OrchestrationNode, r.node.id)
        assert node.state == "failed"
        row = await session.get(OrchestrationRunReport, r.envelope["message_id"])
        assert row.block_code == "worker_startup_deadline_exceeded" and row.retryable is True
        assert row.worker_receipt is None and row.terminal_receipt is None
        decisions = list(await session.scalars(select(OrchestrationDecision).where(OrchestrationDecision.node_id == r.node.id)))
        assert any("startup deadline" in (decision.reason or "") for decision in decisions)
    fence.assert_awaited_once()
    store.get.assert_not_called()


async def test_real_observer_keeps_waiting_for_a_started_worker_even_if_the_claim_reads_cancelled(reports, monkeypatch):
    from unittest.mock import MagicMock

    from src.orchestration import results
    from src.orchestration.results import observe_results

    r = reports
    started = await r.client.post(URL + "/started", headers=r.headers, json={"ownership_nonce": "a" * 32})
    assert started.status_code == 200 and started.json()["worker_receipt"]
    fence = AsyncMock(return_value=_fenced_failure(r))
    monkeypatch.setattr(results, "protected_failure_for_assignment", fence)
    async with r.sessions() as session:
        result = await observe_results(session, run_store=MagicMock())
        assert result.waiting == 1
        assert (await session.get(OrchestrationNode, r.node.id)).state == "running"
        assert (await session.get(OrchestrationRunReport, r.envelope["message_id"])).block_code is None
    fence.assert_not_awaited()


async def test_real_observer_keeps_waiting_while_the_claim_is_still_pending(reports, monkeypatch):
    from unittest.mock import MagicMock

    from src.orchestration import results
    from src.orchestration.results import observe_results

    r = reports
    fence = AsyncMock(return_value=None)
    monkeypatch.setattr(results, "protected_failure_for_assignment", fence)
    async with r.sessions() as session:
        result = await observe_results(session, run_store=MagicMock())
        assert result.waiting == 1
        assert (await session.get(OrchestrationNode, r.node.id)).state == "running"
    fence.assert_awaited_once()


async def test_versioned_failure_survives_spool_terminal_and_idempotent_retry(reports):
    failure = {"version": 2, "category": "transport", "code": "accounting_unavailable", "stage": "model_request", "exit_code": 1}
    nonce = "a" * 32
    started = await reports.client.post(URL + "/started", headers=reports.headers, json={"ownership_nonce": nonce})
    assert started.status_code == 200
    document = {
        "contract_version": 1,
        "run_id": reports.envelope["message_id"],
        "attempt": 1,
        "repo": PR.repo,
        "phase": "failed",
        "candidate_pr": None,
        "ownership_nonce": nonce,
        "failure": failure,
    }
    stored = await reports.client.post(URL + "/spool", headers=reports.headers, json={"document": document})
    assert stored.status_code == 200, stored.text
    assert stored.json()["spool_document"]["failure"] == failure
    for _ in range(2):
        response = await reports.client.post(URL + "/terminal", headers=reports.headers, json={"outcome": "failed", "failure": failure})
        assert response.status_code == 200, response.text
        assert response.json()["terminal_receipt"]["failure"] == failure
    changed = {**failure, "code": "provider_throttled"}
    conflict = await reports.client.post(URL + "/terminal", headers=reports.headers, json={"outcome": "failed", "failure": changed})
    assert conflict.status_code == 409


@pytest.mark.parametrize(
    "change",
    [
        {"retryable": True},
        {"version": True},
        {"version": 3},
        {"exit_code": True},
        {"code": "private arbitrary payload"},
        {"stage": "merge"},
        {"category": "policy"},
    ],
)
async def test_failure_extension_cannot_carry_authority_or_unbounded_text(reports, change):
    failure = {"version": 2, "category": "transport", "code": "provider_throttled", "stage": "model_request", "exit_code": 1, **change}
    response = await reports.client.post(URL + "/terminal", headers=reports.headers, json={"outcome": "failed", "failure": failure})
    assert response.status_code == 422
