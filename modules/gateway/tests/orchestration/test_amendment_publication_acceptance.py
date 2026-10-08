"""Publication cannot authorize a draft invalidated before transactional acceptance."""

import asyncio
from datetime import timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.exc import DBAPIError

from src.orchestration import amendment_issue_publisher as publisher_module
from src.orchestration import amendment_review_routes
from src.orchestration.amend import amend_plan
from src.orchestration.compile import ProposalRejectedError
from src.orchestration.models import OrchestrationAcceptedPlan, OrchestrationAmendmentIssueBinding, OrchestrationNode, OrchestrationPendingAmendment
from src.orchestration.pending_amendments import accept_amendment, publish_for_acceptance, revise_amendment
from src.orchestration.proposal import LoopProposal
from src.orchestration.review_cycle import CycleBlockedError
from tests.migrations import conftest_postgres as postgres

from . import test_amendment_issue_publisher as publication
from . import test_pending_amendments_postgres as pending_postgres
from .test_amendment_proposals_postgres import proposal_app
from .test_amendment_review_routes import draft_route, policied_flow_with_unbound_draft, token_context
from .test_pending_amendments import ORG_A, amender

factory = pending_postgres.factory
pg_server = postgres.pg_server
pg_url = postgres.pg_url
github = publication.github
dual_factory = publication.factory


@pytest.fixture
async def published_draft(factory, github):
    async with factory() as session:
        flow_id, draft = await policied_flow_with_unbound_draft(session)
        stored = await session.get(OrchestrationPendingAmendment, draft.draft_id)
        body = {
            "expected_proposal_hash": stored.proposal_hash,
            "expected_base_plan_version": stored.base_plan_version,
            "expected_base_plan_hash": stored.base_plan_hash,
        }
        await publish_for_acceptance(session, draft_id=draft.draft_id, actor=amender(), flow_id=flow_id, publisher=github.provider, **body)
    return flow_id, draft, body


async def change_criteria(factory, flow_id, draft_id, criterion):
    async with factory() as session:
        stored = await session.get(OrchestrationPendingAmendment, draft_id)
        document = LoopProposal.model_validate(stored.proposal_document)
        next(node for node in document.nodes if node.proposal_identity).criteria = [criterion]
        revised = await revise_amendment(session, org_id=ORG_A, draft_id=draft_id, proposal=document, revised_by="other-human", flow_id=flow_id)
        await session.commit()
        return revised


@pytest.mark.parametrize("operation", ["create", "update"])
@pytest.mark.parametrize("status", [401, 403, 404, 410, 422, 429])
async def test_rejected_issue_write_can_retry_and_accept(dual_factory, github, monkeypatch, operation, status):
    async with dual_factory() as session:
        flow_id, draft = await policied_flow_with_unbound_draft(session)
        stored = await session.get(OrchestrationPendingAmendment, draft.draft_id)
        body = {
            "expected_proposal_hash": stored.proposal_hash,
            "expected_base_plan_version": stored.base_plan_version,
            "expected_base_plan_hash": stored.base_plan_hash,
        }
        if operation == "update":
            await publish_for_acceptance(session, draft_id=draft.draft_id, actor=amender(), flow_id=flow_id, publisher=github.provider, **body)

    draft = await change_criteria(dual_factory, flow_id, draft.draft_id, "recovered-criterion")
    body["expected_proposal_hash"] = draft.proposal_hash
    attempts = []
    write_issue = github.provider._write_issue

    async def record_attempt(binding, content, **kwargs):
        attempts.append(binding)
        if len(attempts) == 2:
            begin_write = binding.begin_write

            async def begin_with_stale_rejection():
                await begin_write()
                with pytest.raises(CycleBlockedError, match="amendment_issue_publication_conflict"):
                    await attempts[0].reject_write()

            binding.begin_write = begin_with_stale_rejection
        return await write_issue(binding, content, **kwargs)

    monkeypatch.setattr(github.provider, "_write_issue", record_attempt)
    github.write_status = status
    async with dual_factory() as session:
        with pytest.raises(CycleBlockedError, match="amendment_issue_provider_unavailable"):
            await publish_for_acceptance(session, draft_id=draft.draft_id, actor=amender(), flow_id=flow_id, publisher=github.provider, **body)
    rejected = (await publication.binding_rows(dual_factory))[0]
    assert rejected.state == "pending"
    assert publisher_module.write_identity(rejected.claim_token) != attempts[0].write_id
    assert (github.posts, github.patches) == (int(operation == "update"), 0)
    async with dual_factory() as session:
        with pytest.raises(ProposalRejectedError, match="missing_issue_binding"):
            await accept_amendment(session, draft_id=draft.draft_id, actor=amender(), flow_id=flow_id, **body)

    github.write_status = None
    async with dual_factory() as session:
        await publish_for_acceptance(session, draft_id=draft.draft_id, actor=amender(), flow_id=flow_id, publisher=github.provider, **body)
        await accept_amendment(session, draft_id=draft.draft_id, actor=amender(), flow_id=flow_id, **body)
        await session.commit()
        replay = await accept_amendment(session, draft_id=draft.draft_id, actor=amender(), flow_id=flow_id, **body)
        assert replay.replayed
        plan = await session.scalar(select(OrchestrationAcceptedPlan).where(OrchestrationAcceptedPlan.superseded_at.is_(None)))
        work = next(node for node in LoopProposal.model_validate(plan.plan_document).nodes if node.proposal_identity)
        content = publisher_module.issue_content(work)
        assert work.criteria == ["recovered-criterion"]
    with pytest.raises(CycleBlockedError, match="amendment_issue_publication_conflict"):
        await attempts[0].begin_write()
    with pytest.raises(CycleBlockedError, match="amendment_issue_publication_conflict"):
        await attempts[0].reject_write()
    async with dual_factory() as session:
        await publish_for_acceptance(session, draft_id=draft.draft_id, actor=amender(), flow_id=flow_id, publisher=github.provider, **body)
    rows = await publication.binding_rows(dual_factory)
    assert len(rows) == len(github.issues) == 1
    assert rows[0].id == rejected.id
    assert rows[0].state == "created" and rows[0].content_hash == publisher_module.content_hash(content)
    assert rows[0].claim_token != rejected.claim_token
    assert publisher_module.observed_content(github.issues[0])[0]["body"] == content["body"]
    assert rows[0].claim_token not in github.issues[0]["body"]
    assert (github.posts, github.patches) == (1, int(operation == "update"))


async def test_acceptance_requires_matching_published_content(factory, published_draft):
    flow_id, draft, body = published_draft
    revised = await change_criteria(factory, flow_id, draft.draft_id, "criteria-b")
    body["expected_proposal_hash"] = revised.proposal_hash
    async with factory() as session:
        with pytest.raises(ProposalRejectedError, match="missing_issue_binding"):
            await accept_amendment(session, draft_id=revised.draft_id, actor=amender(), flow_id=flow_id, **body)
        assert await session.scalar(select(func.count()).select_from(OrchestrationAcceptedPlan)) == 1


async def test_acceptance_locks_synchronized_bindings_until_commit(factory, published_draft):
    flow_id, draft, body = published_draft
    async with factory() as accepting, factory() as concurrent:
        await accept_amendment(accepting, draft_id=draft.draft_id, actor=amender(), flow_id=flow_id, **body)
        with pytest.raises(DBAPIError) as error:
            await concurrent.scalar(select(OrchestrationAmendmentIssueBinding).with_for_update(nowait=True))
        assert error.value.orig.sqlstate == "55P03"
        await concurrent.rollback()
        await accepting.commit()
        assert await concurrent.scalar(select(OrchestrationAmendmentIssueBinding).with_for_update(nowait=True)) is not None


@pytest.mark.parametrize("pause_at", ["provider_response", "before_claim"])
async def test_edit_during_publication_cannot_accept_or_overwrite_unsynchronized_content(factory, github, published_draft, monkeypatch, pause_at):
    flow_id, draft, body = published_draft
    first = await change_criteria(factory, flow_id, draft.draft_id, "criteria-a")
    first_body = {**body, "expected_proposal_hash": first.proposal_hash}
    entered, resume = asyncio.Event(), asyncio.Event()

    async def publish_with_provider(session, **kwargs):
        return await publish_for_acceptance(session, **kwargs, publisher=github.provider)

    async def pause_once():
        if not entered.is_set():
            entered.set()
            await asyncio.wait_for(resume.wait(), timeout=10)

    monkeypatch.setattr(amendment_review_routes, "publish_for_acceptance", publish_with_provider)
    if pause_at == "provider_response":
        update_issue = github.provider.update_issue

        async def delayed_update(binding, number, content):
            issue = await update_issue(binding, number, content)
            await pause_once()
            return issue

        monkeypatch.setattr(github.provider, "update_issue", delayed_update)
    else:
        publish_one = publisher_module._publish_one

        async def delayed_claim(*args, **kwargs):
            await pause_once()
            return await publish_one(*args, **kwargs)

        monkeypatch.setattr(publisher_module, "_publish_one", delayed_claim)

    app = proposal_app(factory, token_context(ORG_A))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        pending = asyncio.create_task(client.post(draft_route(flow_id, first.draft_id, "accept"), json=first_body))
        try:
            await asyncio.wait_for(entered.wait(), timeout=10)
            second = await change_criteria(factory, flow_id, first.draft_id, "criteria-b")
            second_body = {**body, "expected_proposal_hash": second.proposal_hash}
            response = await client.post(draft_route(flow_id, second.draft_id, "accept"), json=second_body)
            assert response.status_code == (409 if pause_at == "provider_response" else 200), response.text
            if pause_at == "provider_response":
                assert response.json()["detail"]["code"] == "amendment_issue_publication_in_progress"
        finally:
            resume.set()
            stale = await asyncio.wait_for(pending, timeout=10)
        assert stale.status_code == 409, stale.text
        assert stale.json()["detail"]["code"] == "draft_not_pending"
        accepted = await client.post(draft_route(flow_id, second.draft_id, "accept"), json=second_body)
        assert accepted.status_code == 200, accepted.text

    async with factory() as session:
        plan = await session.scalar(select(OrchestrationAcceptedPlan).where(OrchestrationAcceptedPlan.superseded_at.is_(None)))
        work = next(node for node in LoopProposal.model_validate(plan.plan_document).nodes if node.proposal_identity)
        row = await session.scalar(select(OrchestrationAmendmentIssueBinding))
        content = publisher_module.issue_content(work)
        assert work.criteria == ["criteria-b"]
        assert row.state == "created"
        assert row.content_hash == publisher_module.content_hash(content)
        assert publisher_module.observed_content(github.issues[0])[0]["body"] == content["body"]
    assert (github.posts, github.patches) == (1, 2 if pause_at == "provider_response" else 1)


@pytest.mark.parametrize("pause_at", ["claimed", "writing"])
async def test_expired_publisher_cannot_corrupt_accepted_content(dual_factory, github, monkeypatch, pause_at):
    async with dual_factory() as session:
        flow_id, draft = await policied_flow_with_unbound_draft(session)
        stored = await session.get(OrchestrationPendingAmendment, draft.draft_id)
        body = {
            "expected_proposal_hash": stored.proposal_hash,
            "expected_base_plan_version": stored.base_plan_version,
            "expected_base_plan_hash": stored.base_plan_hash,
        }
        await publish_for_acceptance(session, draft_id=draft.draft_id, actor=amender(), flow_id=flow_id, publisher=github.provider, **body)
    first = await change_criteria(dual_factory, flow_id, draft.draft_id, "criteria-a")

    async def publish_revision(revision):
        async with dual_factory() as session:
            return await publish_for_acceptance(
                session,
                draft_id=revision.draft_id,
                actor=amender(),
                flow_id=flow_id,
                publisher=github.provider,
                **{**body, "expected_proposal_hash": revision.proposal_hash},
            )

    entered, resume = asyncio.Event(), asyncio.Event()
    if pause_at == "claimed":
        update_issue = github.provider.update_issue

        async def delayed_update(binding, number, content):
            if not entered.is_set():
                entered.set()
                await asyncio.wait_for(resume.wait(), timeout=10)
            return await update_issue(binding, number, content)

        monkeypatch.setattr(github.provider, "update_issue", delayed_update)
    else:
        request = github.provider.request

        async def delayed_request(binding, method, path, **kwargs):
            if method == "PATCH" and not entered.is_set():
                entered.set()
                await asyncio.wait_for(resume.wait(), timeout=10)
            return await request(binding, method, path, **kwargs)

        monkeypatch.setattr(github.provider, "request", delayed_request)

    pending = asyncio.create_task(publish_revision(first))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        recovered_at = publisher_module._now() + publisher_module.CLAIM_LEASE + timedelta(seconds=1)
        monkeypatch.setattr(publisher_module, "_now", lambda: recovered_at)
        second = await change_criteria(dual_factory, flow_id, first.draft_id, "criteria-b")
        second_body = {**body, "expected_proposal_hash": second.proposal_hash}
        if pause_at == "writing":
            with pytest.raises(CycleBlockedError, match="amendment_issue_write_uncertain"):
                await publish_revision(second)
            async with dual_factory() as session:
                with pytest.raises(ProposalRejectedError, match="missing_issue_binding"):
                    await accept_amendment(session, draft_id=second.draft_id, actor=amender(), flow_id=flow_id, **second_body)
        else:
            await publish_revision(second)
            async with dual_factory() as session:
                await accept_amendment(session, draft_id=second.draft_id, actor=amender(), flow_id=flow_id, **second_body)
                await session.commit()
    finally:
        resume.set()
        if pause_at == "claimed":
            with pytest.raises(CycleBlockedError, match="amendment_issue_publication_conflict"):
                await asyncio.wait_for(pending, timeout=10)
        else:
            await asyncio.wait_for(pending, timeout=10)

    await publish_revision(second)
    async with dual_factory() as session:
        await accept_amendment(session, draft_id=second.draft_id, actor=amender(), flow_id=flow_id, **second_body)
        await session.commit()
        replay = await accept_amendment(session, draft_id=second.draft_id, actor=amender(), flow_id=flow_id, **second_body)
        assert replay.replayed
        row = await session.scalar(select(OrchestrationAmendmentIssueBinding))
        plan = await session.scalar(select(OrchestrationAcceptedPlan).where(OrchestrationAcceptedPlan.superseded_at.is_(None)))
        work = next(node for node in LoopProposal.model_validate(plan.plan_document).nodes if node.proposal_identity)
        assert work.criteria == ["criteria-b"]
        content = publisher_module.issue_content(work)
        assert row.state == "created" and row.content_hash == publisher_module.content_hash(content)
        assert publisher_module.observed_content(github.issues[0])[0]["body"] == content["body"]
    assert (github.posts, github.patches) == (1, 1 if pause_at == "claimed" else 2)


@pytest.mark.parametrize("change", ["edit", "base", "execution"])
async def test_changed_state_after_publication_refuses_acceptance(factory, github, monkeypatch, change):
    async with factory() as session:
        flow_id, draft = await policied_flow_with_unbound_draft(session)
        base = await session.scalar(select(OrchestrationAcceptedPlan).where(OrchestrationAcceptedPlan.flow_id == flow_id))
        body = {
            "expected_proposal_hash": draft.proposal_hash,
            "expected_base_plan_version": base.version,
            "expected_base_plan_hash": base.plan_hash,
        }
        original_document = base.plan_document

    async def publish_then_change(session, **kwargs):
        published = await publish_for_acceptance(session, **kwargs, publisher=github.provider)
        async with factory() as concurrent:
            if change == "edit":
                stored = await concurrent.get(OrchestrationPendingAmendment, draft.draft_id)
                proposal = LoopProposal.model_validate({**stored.proposal_document, "title": "Revised after review"})
                await revise_amendment(
                    concurrent, org_id=ORG_A, draft_id=draft.draft_id, proposal=proposal, revised_by="other-human", flow_id=flow_id
                )
            elif change == "base":
                proposal = LoopProposal.model_validate({**original_document, "title": "Another accepted plan"})
                proposal.execution_policy = proposal.execution_policy.model_copy(
                    update={"policy_id": None, "policy_hash": None, "principal_id": None}
                )
                await amend_plan(concurrent, flow_id, proposal, amender())
            else:
                await concurrent.execute(
                    update(OrchestrationNode)
                    .where(OrchestrationNode.flow_id == flow_id, OrchestrationNode.node_ref == "eval")
                    .values(state="running")
                )
            await concurrent.commit()
        return published

    monkeypatch.setattr(amendment_review_routes, "publish_for_acceptance", publish_then_change)
    app = proposal_app(factory, token_context(ORG_A))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(draft_route(flow_id, draft.draft_id, "accept"), json=body)

    assert response.status_code == (422 if change == "execution" else 409), response.text
    detail = response.json()["detail"]
    if change == "execution":
        assert "amendment_started_node_prerequisites" in {item["rule"] for item in detail["violations"]}
    else:
        assert detail["code"] == ("draft_not_pending" if change == "edit" else "stale_base")
    async with factory() as session:
        stored = await session.get(OrchestrationPendingAmendment, draft.draft_id)
        assert stored.accepted_plan_version is None
        assert await session.scalar(select(func.count()).select_from(OrchestrationAcceptedPlan)) == (2 if change == "base" else 1)
        assert await session.scalar(select(func.count()).select_from(OrchestrationNode).where(OrchestrationNode.node_ref == "story-b")) == 0
        bindings = list(await session.scalars(select(OrchestrationAmendmentIssueBinding)))
        assert [(row.state, row.issue_number) for row in bindings] == [("created", 7000)]
    assert github.posts == 1
