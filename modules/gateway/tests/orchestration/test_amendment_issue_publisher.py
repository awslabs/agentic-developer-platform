"""Retry-safe amendment issue publication (#5329) through the real binding table.

Only the provider HTTP layer is faked (a transport-level GitHub that honours `since`,
records every POST/PATCH and stamps the publishing app). Everything else — the binding
rows, the claim compare-and-swap, reconciliation — is the production path against
file-backed SQLite and PostgreSQL databases, so two sessions genuinely race.
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from src.orchestration import amendment_issue_publisher as publisher_module
from src.orchestration.amendment_issue_publisher import (
    MAX_ISSUES_PER_REQUEST,
    AmendmentIssuePublisher,
    apply_publications,
    issue_content,
    plan_publications,
    publish_unbound_work,
)
from src.orchestration.models import OrchestrationAmendmentIssueBinding
from src.orchestration.proposal import LoopProposal, ProposedNode
from src.orchestration.review_cycle import CycleBlockedError
from src.shared.models.base import Base
from tests.migrations import conftest_postgres as postgres

pg_server = postgres.pg_server
pg_url = postgres.pg_url

ORG = "org-alpha"
REPO = "aws-e/adp"
APP_ID = 900
PERMITTED = frozenset({REPO})
EXISTING = {"delivery/epic/wave/existing-eval"}


def proposal(*, title="Implement cleanup checker", criteria=("cleanup-complete",), extra=0) -> LoopProposal:
    nodes = [
        ProposedNode(address="delivery/epic/wave/existing-eval", kind="eval", title="Existing eval"),
        ProposedNode(
            address="delivery/epic/wave/checker",
            kind="story",
            title=title,
            proposal_identity="delivery:cleanup-checker",
            repository_identity=REPO,
            criteria=list(criteria),
            required_inputs=[{"name": "live account", "source": "environment:prod"}],
            evidence_expectations=["verified-merge"],
        ),
    ]
    nodes.extend(
        ProposedNode(
            address=f"delivery/epic/wave/extra-{index}",
            kind="story",
            title=f"Extra {index}",
            proposal_identity=f"delivery:extra-{index}",
            repository_identity=REPO,
        )
        for index in range(extra)
    )
    return LoopProposal(flow_slug="delivery", title="Delivery", org_id=ORG, spec_revision="test", nodes=nodes, edges=[])


class Crash(BaseException):
    """A process death: no `except Exception` handler runs."""


class FakeGitHub(httpx.AsyncBaseTransport):
    """Enough of the issues API to exercise reconciliation honestly."""

    def __init__(self):
        self.issues: list[dict] = []
        self.posts = 0
        self.patches = 0
        self.listings = 0
        self.post_delay = 0.0
        self.crash_after_post = False
        self.timeout_after_post = None
        self.timeout_after_patch = False
        self.write_status = None
        self.read_status = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method in {"POST", "PATCH"} and self.write_status is not None:
            return httpx.Response(self.write_status, json={"message": "Issue write refused"})
        if request.method == "GET" and path.startswith(f"/repos/{REPO}/issues") and self.read_status is not None:
            return httpx.Response(self.read_status, json={"message": "Issue read refused"})
        if path == f"/repos/{REPO}":
            return httpx.Response(200, json={"id": 99, "full_name": REPO})
        if path == f"/repos/{REPO}/issues" and request.method == "GET":
            self.listings += 1
            since = datetime.fromisoformat(request.url.params["since"])
            page = int(request.url.params["page"])
            rows = [row for row in self.issues if datetime.fromisoformat(row["updated_at"]) >= since]
            return httpx.Response(200, json=rows[(page - 1) * 100 : page * 100])
        if path == f"/repos/{REPO}/issues" and request.method == "POST":
            await asyncio.sleep(self.post_delay)
            self.posts += 1
            payload = json.loads(request.content)
            number = 7000 + len(self.issues)
            row = {
                "number": number,
                "node_id": f"I_{number}",
                "title": payload["title"],
                "body": payload["body"],
                "state": "open",
                "html_url": f"https://github.com/{REPO}/issues/{number}",
                "performed_via_github_app": {"id": APP_ID},
                "updated_at": datetime.now(UTC).isoformat(),
            }
            self.issues.append(row)
            if self.crash_after_post:
                raise Crash("process died after the provider created the issue")
            if self.posts == self.timeout_after_post:
                raise httpx.ReadTimeout("provider created the issue but its response was lost", request=request)
            return httpx.Response(201, json=row)
        if request.method == "GET" and path.startswith(f"/repos/{REPO}/issues/"):
            number = int(path.rsplit("/", 1)[1])
            return httpx.Response(200, json=next(row for row in self.issues if row["number"] == number))
        if request.method == "PATCH":
            self.patches += 1
            number = int(path.rsplit("/", 1)[1])
            row = next(row for row in self.issues if row["number"] == number)
            payload = json.loads(request.content)
            row.update(title=payload["title"], body=payload["body"], updated_at=datetime.now(UTC).isoformat())
            if self.timeout_after_patch:
                raise httpx.ReadTimeout("provider updated the issue but its response was lost", request=request)
            return httpx.Response(200, json=row)
        raise AssertionError(f"unexpected {request.method} {request.url}")


@pytest.fixture(params=["sqlite", "postgres"])
async def factory(tmp_path, request):
    if request.param == "postgres":
        engine = create_async_engine(postgres.to_async_url(request.getfixturevalue("pg_url")))
    else:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'publish.db'}", poolclass=NullPool, connect_args={"timeout": 30})

        @event.listens_for(engine.sync_engine, "connect")
        def _disable_pysqlite_implicit_begin(dbapi_connection, _record):
            dbapi_connection.isolation_level = None

        @event.listens_for(engine.sync_engine, "begin")
        def _emit_explicit_begin(connection):
            connection.exec_driver_sql("BEGIN IMMEDIATE")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def github(monkeypatch):
    fake = FakeGitHub()
    monkeypatch.setattr("src.orchestration.dispatch_pass.resolve_installation_id", AsyncMock(return_value=55))
    monkeypatch.setattr("src.orchestration.work_admission.resolve_repository_id", AsyncMock(return_value=99))
    monkeypatch.setattr("src.orchestration.evaluation_issue_provider.resolve_tenant_app_credentials", AsyncMock(return_value=(str(APP_ID), "key")))
    monkeypatch.setattr(
        "src.orchestration.evaluation_issue_provider.mint_installation_token_with_expiry",
        AsyncMock(return_value=("scoped-token", (datetime.now(UTC) + timedelta(minutes=10)).isoformat())),
    )
    async with httpx.AsyncClient(transport=fake) as client:
        fake.provider = AmendmentIssuePublisher(client=client)
        yield fake


async def publish(factory, github, document=None, *, permitted=PERMITTED):
    async with factory() as session:
        return await publish_unbound_work(
            session,
            org_id=ORG,
            proposal=document or proposal(),
            existing_addresses=EXISTING,
            permitted=permitted,
            publisher=github.provider,
        )


async def binding_rows(factory):
    async with factory() as session:
        return list(await session.scalars(sa.select(OrchestrationAmendmentIssueBinding)))


async def test_publication_records_a_binding_and_retries_reuse_it(factory, github):
    first = await publish(factory, github)
    second = await publish(factory, github)

    assert [plan.issue_number for plan in first] == [plan.issue_number for plan in second] == [7000]
    assert github.posts == 1
    rows = await binding_rows(factory)
    assert [(row.state, row.issue_number, row.provider_repository_id) for row in rows] == [("created", 7000, 99)]
    assert rows[0].claim_token not in github.issues[0]["body"]
    assert publisher_module.observed_content(github.issues[0])[1] == publisher_module.write_identity(rows[0].claim_token)


async def test_content_drift_after_publication_updates_the_same_issue(factory, github):
    """The old reconciler demanded an exact title/body match and failed every retry."""
    await publish(factory, github)

    drifted = proposal(title="Implement the cleanup checker (renamed)", criteria=("cleanup-complete", "no-orphans"))
    result = await publish(factory, github, drifted)

    assert [plan.issue_number for plan in result] == [7000]
    assert (github.posts, github.patches) == (1, 1)
    assert github.issues[0]["title"] == "Implement the cleanup checker (renamed)"
    assert "no-orphans" in github.issues[0]["body"]
    await publish(factory, github, drifted)
    assert github.patches == 1, "recorded content is not rewritten again"


@pytest.mark.parametrize("operation", ["create", "update"])
@pytest.mark.parametrize("status", [400, 408, 409, 418, 500, 502, 503])
async def test_unclassified_write_failures_still_require_observed_completion(factory, github, monkeypatch, operation, status):
    if operation == "update":
        await publish(factory, github)
    document = proposal(criteria=("revised-criterion",))
    github.write_status = status
    with pytest.raises(CycleBlockedError, match="amendment_issue_provider_unavailable"):
        await publish(factory, github, document)
    before = (await binding_rows(factory))[0]
    assert before.state == "writing"

    github.write_status = None
    recovered_at = publisher_module._now() + publisher_module.CLAIM_LEASE + timedelta(seconds=1)
    monkeypatch.setattr(publisher_module, "_now", lambda: recovered_at)
    for _attempt in range(2):
        with pytest.raises(CycleBlockedError, match="amendment_issue_write_uncertain"):
            await publish(factory, github, document)
    after = (await binding_rows(factory))[0]
    assert (after.state, after.claim_token) == ("writing", before.claim_token)
    assert (github.posts, github.patches) == (int(operation == "update"), 0)


@pytest.mark.parametrize("operation", ["create", "update"])
async def test_rejected_recovery_read_cannot_release_an_uncertain_write(factory, github, monkeypatch, operation):
    if operation == "update":
        await publish(factory, github)
        github.timeout_after_patch = True
    else:
        github.timeout_after_post = 1
    document = proposal(criteria=("recovered-criterion",))
    with pytest.raises(CycleBlockedError, match="amendment_issue_provider_unavailable"):
        await publish(factory, github, document)
    before = (await binding_rows(factory))[0]
    assert before.state == "writing"

    recovered_at = publisher_module._now() + publisher_module.CLAIM_LEASE + timedelta(seconds=1)
    monkeypatch.setattr(publisher_module, "_now", lambda: recovered_at)
    github.read_status = 403
    with pytest.raises(CycleBlockedError, match="amendment_issue_provider_unavailable"):
        await publish(factory, github, document)
    after = (await binding_rows(factory))[0]
    assert (after.state, after.claim_token) == ("writing", before.claim_token)

    github.read_status = None
    assert [plan.issue_number for plan in await publish(factory, github, document)] == [7000]
    assert [row.state for row in await binding_rows(factory)] == ["created"]
    assert (github.posts, github.patches) == (1, int(operation == "update"))


async def test_crash_after_provider_create_reconciles_on_restart_without_a_second_issue(factory, github):
    github.crash_after_post = True
    with pytest.raises(Crash):
        await publish(factory, github)
    github.crash_after_post = False
    assert github.posts == 1
    assert [row.state for row in await binding_rows(factory)] == ["writing"]

    # Within the lease a dead claimant is indistinguishable from a slow one.
    with pytest.raises(CycleBlockedError, match="amendment_issue_publication_in_progress"):
        await publish(factory, github)
    assert github.posts == 1

    async with factory() as session:
        await session.execute(sa.update(OrchestrationAmendmentIssueBinding).values(claimed_at=datetime.now(UTC) - timedelta(minutes=10)))
        await session.commit()

    restarted = await publish(factory, github)

    assert [plan.issue_number for plan in restarted] == [7000]
    assert github.posts == 1
    assert [(row.state, row.issue_number) for row in await binding_rows(factory)] == [("created", 7000)]


async def test_concurrent_retries_create_exactly_one_issue(factory, github):
    github.post_delay = 0.2
    outcomes = await asyncio.gather(publish(factory, github), publish(factory, github), return_exceptions=True)

    assert github.posts == 1
    succeeded = [outcome for outcome in outcomes if not isinstance(outcome, BaseException)]
    refused = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
    assert succeeded and all(plans[0].issue_number == 7000 for plans in succeeded)
    assert all(isinstance(error, CycleBlockedError) and str(error) == "amendment_issue_publication_in_progress" for error in refused), refused
    assert len(await binding_rows(factory)) == 1
    assert [plan.issue_number for plan in await publish(factory, github)] == [7000]
    assert github.posts == 1


async def test_partial_publication_with_lost_response_recovers_without_duplicate_issues(factory, github, monkeypatch):
    document = proposal(extra=2)
    github.timeout_after_post = 2

    with pytest.raises(CycleBlockedError, match="amendment_issue_provider_unavailable"):
        await publish(factory, github, document)

    rows = await binding_rows(factory)
    assert sorted(row.state for row in rows) == ["created", "writing"]
    assert github.posts == 2
    with pytest.raises(CycleBlockedError, match="amendment_issue_publication_in_progress"):
        await publish(factory, github, document)
    assert github.posts == 2

    recovered_at = datetime.now(UTC) + publisher_module.SETTLE_AFTER_FAILURE + timedelta(seconds=1)
    monkeypatch.setattr(publisher_module, "_now", lambda: recovered_at)
    recovered = await publish(factory, github, document)
    repeated = await publish(factory, github, document)

    assert [plan.issue_number for plan in recovered] == [plan.issue_number for plan in repeated] == [7000, 7001, 7002]
    assert (github.posts, github.patches) == (3, 0)
    assert len(await binding_rows(factory)) == 3


async def test_lost_update_response_retries_the_recorded_issue(factory, github, monkeypatch):
    await publish(factory, github)
    changed = proposal(title="Updated cleanup checker")
    github.timeout_after_patch = True

    with pytest.raises(CycleBlockedError, match="amendment_issue_provider_unavailable"):
        await publish(factory, github, changed)

    github.timeout_after_patch = False
    with pytest.raises(CycleBlockedError, match="amendment_issue_publication_in_progress"):
        await publish(factory, github)
    recovered_at = publisher_module._now() + publisher_module.SETTLE_AFTER_FAILURE + timedelta(seconds=1)
    monkeypatch.setattr(publisher_module, "_now", lambda: recovered_at)
    result = await publish(factory, github, changed)
    await publish(factory, github, changed)

    assert [plan.issue_number for plan in result] == [7000]
    assert (github.posts, github.patches) == (1, 1)
    assert len(await binding_rows(factory)) == 1


async def test_concurrent_updates_serialize_content_and_recorded_hash(factory, github, monkeypatch):
    await publish(factory, github)
    first = proposal(criteria=("criteria-a",))
    second = proposal(criteria=("criteria-b",))
    entered, resume = asyncio.Event(), asyncio.Event()
    update_issue = github.provider.update_issue

    async def delayed_update(binding, number, content):
        issue = await update_issue(binding, number, content)
        if not entered.is_set():
            entered.set()
            await asyncio.wait_for(resume.wait(), timeout=10)
        return issue

    monkeypatch.setattr(github.provider, "update_issue", delayed_update)
    pending = asyncio.create_task(publish(factory, github, first))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        for document in (second, first, proposal()):
            with pytest.raises(CycleBlockedError, match="amendment_issue_publication_in_progress"):
                await publish(factory, github, document)
        row = (await binding_rows(factory))[0]
        assert (row.state, row.issue_number) == ("writing", 7000)
        assert github.patches == 1
    finally:
        resume.set()
        await asyncio.wait_for(pending, timeout=10)

    for document in (second, first):
        await publish(factory, github, document)
        row = (await binding_rows(factory))[0]
        content = issue_content(document.nodes[1])
        assert row.state == "created"
        assert row.content_hash == publisher_module.content_hash(content)
        assert publisher_module.observed_content(github.issues[0])[0]["body"] == content["body"]
    assert (github.posts, github.patches, github.listings) == (1, 3, 0)


@pytest.mark.parametrize("pause_at", ["before_mutation", "after_mutation"])
@pytest.mark.parametrize("operation", ["create", "update"])
async def test_expired_update_cannot_complete_another_claim(factory, github, monkeypatch, pause_at, operation):
    if operation == "update":
        await publish(factory, github)
    first = proposal(criteria=("criteria-a",))
    second = proposal(criteria=("criteria-b",))
    entered, resume = asyncio.Event(), asyncio.Event()
    method_name = f"{operation}_issue"
    write_issue = getattr(github.provider, method_name)

    async def delayed_write(*args, **kwargs):
        pause = not entered.is_set()
        if pause and pause_at == "before_mutation":
            entered.set()
            await asyncio.wait_for(resume.wait(), timeout=10)
        issue = await write_issue(*args, **kwargs)
        if pause and pause_at == "after_mutation":
            entered.set()
            await asyncio.wait_for(resume.wait(), timeout=10)
        return issue

    monkeypatch.setattr(github.provider, method_name, delayed_write)
    pending = asyncio.create_task(publish(factory, github, first))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        recovered_at = publisher_module._now() + publisher_module.CLAIM_LEASE + timedelta(seconds=1)
        monkeypatch.setattr(publisher_module, "_now", lambda: recovered_at)
        await publish(factory, github, second)
    finally:
        resume.set()
        with pytest.raises(CycleBlockedError, match="amendment_issue_publication_conflict"):
            await asyncio.wait_for(pending, timeout=10)
    row = (await binding_rows(factory))[0]
    content = issue_content(second.nodes[1])
    assert row.state == "created"
    assert row.content_hash == publisher_module.content_hash(content)
    assert publisher_module.observed_content(github.issues[0])[0]["body"] == content["body"]
    await publish(factory, github, second)
    assert github.posts == 1
    assert github.patches == int(operation == "update") + int(pause_at == "after_mutation")
    assert github.listings == int(operation == "create")


@pytest.mark.parametrize("operation", ["create", "update"])
async def test_uncertain_write_cannot_be_reassigned_before_it_is_observed(factory, github, monkeypatch, operation):
    if operation == "update":
        await publish(factory, github)
    first = proposal(criteria=("criteria-a",))
    second = proposal(criteria=("criteria-b",))
    entered, resume = asyncio.Event(), asyncio.Event()
    request = github.provider.request

    async def delayed_request(binding, method, path, **kwargs):
        if method == ("POST" if operation == "create" else "PATCH") and not entered.is_set():
            entered.set()
            await asyncio.wait_for(resume.wait(), timeout=10)
        return await request(binding, method, path, **kwargs)

    monkeypatch.setattr(github.provider, "request", delayed_request)
    pending = asyncio.create_task(publish(factory, github, first))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        recovered_at = publisher_module._now() + publisher_module.CLAIM_LEASE + timedelta(seconds=1)
        monkeypatch.setattr(publisher_module, "_now", lambda: recovered_at)
        for document in (second, proposal()):
            with pytest.raises(CycleBlockedError, match="amendment_issue_write_uncertain"):
                await publish(factory, github, document)
        assert (await binding_rows(factory))[0].state == "writing"
        assert (github.posts, github.patches) == (int(operation == "update"), 0)
    finally:
        resume.set()
        await asyncio.wait_for(pending, timeout=10)
    await publish(factory, github, second)
    row = (await binding_rows(factory))[0]
    assert row.state == "created"
    assert row.content_hash == publisher_module.content_hash(issue_content(second.nodes[1]))
    assert "criteria-b" in github.issues[0]["body"] and "criteria-a" not in github.issues[0]["body"]
    assert (github.posts, github.patches) == (1, 1 + int(operation == "update"))


@pytest.mark.parametrize("refusal", ["ambiguous", "listing_incomplete"])
async def test_uncertain_reconciliation_refuses_to_create_again(factory, github, monkeypatch, refusal):
    github.crash_after_post = True
    with pytest.raises(Crash):
        await publish(factory, github)
    github.crash_after_post = False
    original = github.issues[0]
    if refusal == "ambiguous":
        github.issues.append({**original, "number": 7001, "html_url": f"https://github.com/{REPO}/issues/7001"})
    else:
        monkeypatch.setattr(publisher_module, "LISTING_PAGES", 1)
        github.issues.extend({**original, "number": number, "body": "Unrelated issue"} for number in range(7100, 7199))
    recovered_at = datetime.now(UTC) + publisher_module.CLAIM_LEASE + timedelta(seconds=1)
    monkeypatch.setattr(publisher_module, "_now", lambda: recovered_at)

    with pytest.raises(CycleBlockedError, match=f"amendment_issue_{refusal}"):
        await publish(factory, github)

    assert (github.posts, github.patches) == (1, 0)
    assert [row.state for row in await binding_rows(factory)] == ["writing"]
    github.issues = [original]
    recovered_at += publisher_module.SETTLE_AFTER_FAILURE + timedelta(seconds=1)
    result = await publish(factory, github)
    assert [plan.issue_number for plan in result] == [7000]
    assert github.posts == 1


async def test_recorded_issue_outside_any_listing_window_is_reused_without_listing(factory, github):
    await publish(factory, github)
    github.issues[0]["updated_at"] = (datetime.now(UTC) - timedelta(days=90)).isoformat()
    github.listings = 0

    again = await publish(factory, github)

    assert [plan.issue_number for plan in again] == [7000]
    assert (github.listings, github.posts) == (0, 1)


async def test_recovery_reconciles_by_marker_and_app_identity_only(factory, github):
    """A stale pending row, an issue by another app carrying the marker, and ours."""
    created = datetime.now(UTC) - timedelta(days=30)
    async with factory() as session:
        session.add(
            OrchestrationAmendmentIssueBinding(
                org_id=ORG,
                repository=REPO,
                proposal_identity="delivery:cleanup-checker",
                state="pending",
                claim_token="dead",
                claimed_at=created,
                content_hash="0" * 64,
                created_at=created,
            )
        )
        await session.commit()
    marker = issue_content(proposal().nodes[1])["marker"]
    for number, app in ((6998, 1), (6999, APP_ID)):
        github.issues.append(
            {
                "number": number,
                "title": "A title that no longer matches",
                "body": marker + "\n\nstale body",
                "html_url": f"https://github.com/{REPO}/issues/{number}",
                "performed_via_github_app": {"id": app},
                "updated_at": (created + timedelta(minutes=1)).isoformat(),
            }
        )

    result = await publish(factory, github)

    assert [plan.issue_number for plan in result] == [6999]
    assert github.posts == 0
    assert github.patches == 1, "reconciled content is refreshed in place"


async def test_unpermitted_repository_is_refused_before_any_provider_call(factory, github):
    with pytest.raises(CycleBlockedError, match="amendment_issue_repository_not_permitted"):
        await publish(factory, github, permitted=frozenset({"aws-e/other"}))
    assert github.posts == 0
    assert await binding_rows(factory) == []


async def test_one_request_may_create_at_most_the_cap(factory, github):
    async with factory() as session:
        plans, violations = await plan_publications(
            session, org_id=ORG, proposal=proposal(extra=MAX_ISSUES_PER_REQUEST), existing_addresses=EXISTING, permitted=PERMITTED
        )
        assert len(plans) == MAX_ISSUES_PER_REQUEST + 1
        assert [violation.rule for violation in violations] == ["amendment_issue_limit_exceeded"]
        _, violations = await plan_publications(
            session, org_id=ORG, proposal=proposal(extra=MAX_ISSUES_PER_REQUEST - 1), existing_addresses=EXISTING, permitted=PERMITTED
        )
        assert violations == []
    with pytest.raises(CycleBlockedError, match="amendment_issue_limit_exceeded"):
        await publish(factory, github, proposal(extra=MAX_ISSUES_PER_REQUEST))
    assert github.posts == 0
    assert MAX_ISSUES_PER_REQUEST == 20


async def test_recorded_bindings_apply_deterministically(factory, github):
    await publish(factory, github)
    async with factory() as session:
        plans, _ = await plan_publications(session, org_id=ORG, proposal=proposal(), existing_addresses=EXISTING, permitted=PERMITTED)
    bound = apply_publications(proposal(), plans)

    assert [plan.action for plan in plans] == ["reuse"]
    assert (bound.nodes[1].issue_ref, bound.nodes[1].provider_repository_id) == ("7000", 99)
    assert apply_publications(proposal(), plans) == bound


def test_public_issue_body_omits_required_input_sources():
    content = issue_content(proposal().nodes[1])

    assert "environment:prod" not in content["body"]
    assert "credentials are intentionally omitted" in content["body"]


def test_claim_lease_exceeds_the_provider_timeout():
    assert publisher_module.CLAIM_LEASE > timedelta(seconds=15)
