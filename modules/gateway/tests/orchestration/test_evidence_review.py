"""A scoped human verdict cannot promote work or hide unresolved accounting."""

import copy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import select

from src.auth.dependencies import get_current_user
from src.budget.enforcement_settings import BudgetAccountingGap, flow_key
from src.orchestration.compile import ApprovalContext
from src.orchestration.evidence_review import (
    CONTRACT,
    KIND,
    EvidenceReviewError,
    EvidenceReviewRequest,
    digest,
    read_review,
    record_review,
)
from src.orchestration.evidence_review_routes import router
from src.orchestration.models import OrchestrationAcceptedPlan, OrchestrationDecision
from src.orchestration.state import ActorKind
from src.shared.database import get_db
from tests.orchestration.test_list_flows import _token_context, seed_flow, seed_node, session  # noqa: F401

SUBJECT = "https://github.example.org/team/project/issues/42"


@pytest.fixture
async def review(session):  # noqa: F811
    flow = await seed_flow(session, slug="reviewed-flow")
    node = await seed_node(session, flow, node_ref="unrelated", state="failed")
    document = {"execution_continuation": {"retained": True}, "execution_policy": {"limits": {"max_spend_usd": 3000}}}
    plan = OrchestrationAcceptedPlan(org_id=flow.org_id, flow_id=flow.id, version=3, plan_document=document, plan_hash=digest(document))
    gap = BudgetAccountingGap(request_id="unknown-cost", scope_key=flow_key(flow.org_id, flow.id))
    session.add_all([plan, gap])
    await session.flush()
    request = EvidenceReviewRequest(
        request_id=uuid4(),
        expected_plan_version=3,
        expected_plan_hash=plan.plan_hash,
        subjects=[{"reference": SUBJECT, "requirements_sha256": "a" * 64, "criterion_ids": ["AC-01", "AC-02"]}],
        packet_ref="https://evidence.example.org/immutable/packet.json",
        packet_sha256="b" * 64,
        criteria=[
            {
                "subject_reference": SUBJECT,
                "criterion_id": c,
                "result": "passed",
                "evidence_refs": ["https://evidence.example.org/immutable/report.json"],
            }
            for c in ["AC-01", "AC-02"]
        ],
        outcome="accepted",
        reason="Reviewed the exact scoped evidence packet and both criterion results.",
        delegation_note="Executed by the operator agent under explicitly delegated owner authority.",
    )
    actor = ApprovalContext(org_id=flow.org_id, actor_id="owner", actor_role="org_admin")
    return SimpleNamespace(db=session, flow=flow, node=node, plan=plan, gap=gap, request=request, actor=actor)


async def preview(ctx):
    return await record_review(ctx.db, flow_id=ctx.flow.id, actor=ctx.actor, request=ctx.request)


async def accept(ctx):
    result = await preview(ctx)
    ctx.request = ctx.request.model_copy(update={"expected_snapshot": result["snapshot"]})
    return await record_review(ctx.db, flow_id=ctx.flow.id, actor=ctx.actor, request=ctx.request, accept=True)


async def test_scoped_review_is_append_only_and_does_not_accept_other_work(review):
    c = review
    before = copy.deepcopy(c.plan.plan_document)
    state = (c.flow.state, c.node.state, c.node.attempts, c.plan.version, c.plan.plan_hash)
    result = await preview(c)
    assert result["wrote_nothing"] and not result["execution_changed"]
    assert not list(await c.db.scalars(select(OrchestrationDecision)))
    accepted = await accept(c)
    assert accepted["created"] and not accepted["execution_changed"]
    assert accepted["evidence_verification"] == "human_review"
    row = await c.db.get(OrchestrationDecision, accepted["decision_id"])
    assert row.kind == KIND and row.actor_id == "owner" and row.actor_kind == "human"
    assert row.node_id is None and row.from_state is None and row.to_state is None
    assert c.plan.plan_document == before
    assert state == (c.flow.state, c.node.state, c.node.attempts, c.plan.version, c.plan.plan_hash)
    assert c.gap.resolved_at is None
    readback = await read_review(c.db, org_id=c.actor.org_id, flow_id=c.flow.id, decision_id=row.id)
    assert readback["review"]["request"]["delegation_note"] == c.request.delegation_note
    assert readback["review"]["contract"] == CONTRACT
    # An exact response-lost retry remains a read even after the plan moves.
    c.plan.version += 1
    await c.db.flush()
    replay = await record_review(c.db, flow_id=c.flow.id, actor=c.actor, request=c.request, accept=True)
    assert replay["decision_id"] == row.id and not replay["created"]
    assert len(list(await c.db.scalars(select(OrchestrationDecision)))) == 1


@pytest.mark.parametrize("change", ["packet", "reason", "scope"])
async def test_same_request_id_cannot_rewrite_an_existing_review(review, change):
    await accept(review)
    updates = {
        "packet": {"packet_sha256": "c" * 64},
        "reason": {"reason": "A different review cannot replace the old acceptance."},
        "scope": {"criteria": review.request.criteria[:1]},
    }[change]
    review.request = review.request.model_copy(update=updates)
    with pytest.raises(EvidenceReviewError, match="review_request_changed"):
        await record_review(review.db, flow_id=review.flow.id, actor=review.actor, request=review.request, accept=True)


@pytest.mark.parametrize("change", ["plan", "packet", "actor", "role", "no_preview"])
async def test_preview_binds_plan_packet_and_authenticated_reviewer(review, change):
    result = await preview(review)
    review.request = review.request.model_copy(update={"expected_snapshot": result["snapshot"]})
    if change == "plan":
        review.plan.version += 1
        await review.db.flush()
    elif change == "packet":
        review.request = review.request.model_copy(update={"packet_sha256": "c" * 64})
    elif change == "actor":
        review.actor = replace(review.actor, actor_id="another-human")
    elif change == "role":
        review.actor = replace(review.actor, actor_role="platform_admin")
    else:
        review.request = review.request.model_copy(update={"expected_snapshot": None})
    with pytest.raises(EvidenceReviewError, match="accepted_plan_changed|review_snapshot_changed"):
        await record_review(review.db, flow_id=review.flow.id, actor=review.actor, request=review.request, accept=True)
    assert not list(await review.db.scalars(select(OrchestrationDecision)))


@pytest.mark.parametrize("change", ["tenant", "service", "member", "tampered_plan"])
async def test_unqualified_review_cannot_write_a_decision(review, change):
    if change == "tenant":
        review.actor = replace(review.actor, org_id="other-tenant")
    elif change == "service":
        review.actor = replace(review.actor, actor_kind=ActorKind.SERVICE)
    elif change == "member":
        review.actor = replace(review.actor, actor_role="member")
    else:
        review.plan.plan_document = {"different": "document"}
        await review.db.flush()
    with pytest.raises(EvidenceReviewError):
        await preview(review)
    assert not list(await review.db.scalars(select(OrchestrationDecision)))


@pytest.mark.parametrize("change", ["missing", "extra", "duplicate", "blocked", "failed", "not_run", "credentials", "actor_override"])
async def test_scope_and_packet_contract_refuses_incomplete_or_unsafe_inputs(review, change):
    body = review.request.model_dump(mode="json")
    if change == "missing":
        body["criteria"].pop()
    elif change == "extra":
        body["criteria"][0]["criterion_id"] = "undeclared"
    elif change == "duplicate":
        body["subjects"][0]["criterion_ids"].append("AC-01")
    elif change in {"failed", "blocked", "not_run"}:
        body["criteria"][0]["result"] = change
    elif change == "credentials":
        body["packet_ref"] = "https://evidence.example.org/packet?token=secret"
    else:
        body["actor_id"] = "different-owner"
    with pytest.raises(ValidationError):
        EvidenceReviewRequest.model_validate(body)


async def test_rejected_review_is_retained_without_changing_execution(review):
    body = review.request.model_dump(mode="json")
    body["outcome"] = "changes_requested"
    body["criteria"][0]["result"] = "failed"
    review.request = EvidenceReviewRequest.model_validate(body)
    result = await accept(review)
    assert result["review"]["request"]["outcome"] == "changes_requested"
    assert review.node.state == "failed" and review.gap.resolved_at is None


async def test_readback_is_tenant_and_flow_scoped(review):
    result = await accept(review)
    for org, flow in [("other", review.flow.id), (review.flow.org_id, "other")]:
        with pytest.raises(EvidenceReviewError, match="review_not_found"):
            await read_review(review.db, org_id=org, flow_id=flow, decision_id=result["decision_id"])


async def test_normal_compiler_plan_keeps_its_canonical_identity(review):
    from src.orchestration.compile import plan_hash
    from src.orchestration.proposal import LoopProposal

    proposal = LoopProposal(
        flow_slug=review.flow.slug, org_id=review.flow.org_id, title="Example flow", spec_revision="v1", description="Presentation provenance"
    )
    review.plan.plan_document = proposal.model_dump(mode="json")
    review.plan.plan_hash = plan_hash(proposal)
    assert digest(review.plan.plan_document) != review.plan.plan_hash
    review.request = review.request.model_copy(update={"expected_plan_hash": review.plan.plan_hash})
    await review.db.flush()
    result = await accept(review)
    assert result["created"] and not result["execution_changed"]


@pytest.mark.parametrize("denial", ["permission", "nonhuman", None])
async def test_http_authority_preview_accept_and_readback(review, monkeypatch, denial):
    from src.admin.access_control import AccessControl
    from src.agentauth.bootstrap import BootstrapRefusedError

    permission = AsyncMock(side_effect=HTTPException(403, "Denied") if denial == "permission" else None)
    monkeypatch.setattr(AccessControl, "check_permission", permission)
    human = AsyncMock(
        side_effect=BootstrapRefusedError("human_required") if denial == "nonhuman" else None,
        return_value=SimpleNamespace(tenant_id=review.actor.org_id, user_id=review.actor.actor_id),
    )
    monkeypatch.setattr("src.agentauth.human_control.authorize_human_session", human)
    monkeypatch.setattr("src.orchestration.routes._resolve_actor_role", AsyncMock(return_value="org_admin"))
    app = FastAPI()
    app.include_router(router, prefix="/orchestration")
    app.dependency_overrides[get_current_user] = lambda: _token_context(review.flow.org_id)
    app.dependency_overrides[get_db] = lambda: review.db
    path = f"/orchestration/flows/{review.flow.id}/evidence-reviews"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        body = review.request.model_dump(mode="json")
        prepared = await client.post(path + "/preview", json=body)
        if denial:
            assert prepared.status_code == 403
            assert not list(await review.db.scalars(select(OrchestrationDecision)))
            if denial == "permission":
                human.assert_not_awaited()
            return
        assert prepared.status_code == 200, prepared.text
        body["expected_snapshot"] = prepared.json()["snapshot"]
        accepted = await client.post(path + "/accept", json=body)
        assert accepted.status_code == 200, accepted.text
        observed = await client.get(path + "/" + accepted.json()["decision_id"])
        assert observed.status_code == 200 and observed.json()["review"] == accepted.json()["review"]
