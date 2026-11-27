"""Original issue identity and response-lost inference publication regressions."""

import hashlib
import json
import uuid
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from src.internal.domain_serving_results import IssuePublisher, source_target
from src.products.models import Product, ProductProjectBinding, Project, ProjectRun
from src.shared.models.onboarding import TenantMembership
from src.shared.models.organization import Organization, TeamMembership, User
from src.shared.models.vault import ChannelTenantMap, InstallationOwnershipConflict, InstallationRevocation, UserCredential


def original():
    execution = {
        "invocation_id": {"S": "original-run"},
        "tenant_id": {"S": "tenant"},
        "repo": {"S": "example/models"},
        "issue_number": {"N": "27"},
        "installation_id": {"N": "5"},
        "provider_repository_id": {"N": "7"},
        "current_attempt": {"N": "1"},
        "status": {"S": "completed"},
    }
    grant = {
        "tenant_id": {"S": "tenant"},
        "authority_org_id": {"S": "tenant"},
        "authority_human_id": {"S": "owner"},
        "principal": {"S": "original-run#1"},
        "revoked": {"BOOL": False},
        "repo_scope": {"SS": ["example/models"]},
    }
    return execution, grant


def target():
    return source_target(*original(), tenant="tenant", run_id="original-run", owner_ids={"owner"})


@pytest.fixture
async def source_context(db_session, monkeypatch):
    from harness_jobs.identity import OperationRequest, encode_payload, payload_digest

    from src.internal import domain_current_identity, domain_registered_target, domain_serving_results
    from tests.internal.test_domain_registered_target import domain_row, receipt

    db_session.add_all(
        [
            Organization(id="tenant", name="Fixture", github_org_id="101"),
            Organization(id="other-tenant", name="Other", github_org_id="102"),
            User(id="owner", org_id="tenant", team_id="team", email="owner@example.invalid", cognito_sub="human"),
        ]
    )
    await db_session.flush()
    db_session.add(TeamMembership(user_id="owner", org_id="tenant", team_id="team"))
    member = TenantMembership(id="membership", user_id="owner", tenant_id="tenant", is_active=True)
    mapping = ChannelTenantMap(provider="github", provider_scope_id="101", org_id="tenant", installation_id="5", install_metadata=None)
    product = Product(
        tenant_id="tenant",
        id="product-a",
        name="Fixture",
        purpose="Test",
        intended_users=[],
        owner_user_id="owner",
        team_id="team",
        starting_point="new",
        created_by="owner",
    )
    db_session.add_all([member, mapping, product, Project(tenant_id="tenant", id="project-a", name="Fixture", owner_user_id="owner")])
    await db_session.flush()
    run = ProjectRun(
        tenant_id="tenant", run_id="original-run", product_id="product-a", project_id="project-a", owner_user_id="owner", relationship_revision=1
    )
    credential = UserCredential(
        id="credential-a",
        org_id="tenant",
        product_id="product-a",
        service="aws",
        credential_type="aws_role",
        label="fixture",
        secret_arn="private-fixture-reference",
        agent_consent=True,
    )
    db_session.add_all(
        [run, credential, ProductProjectBinding(tenant_id="tenant", product_id="product-a", project_id="project-a", is_base=True, provenance={})]
    )
    await db_session.commit()
    row = domain_row()
    row["adp_org_id"] = "tenant"
    workspace_id = "20000000-0000-0000-0000-000000000002"
    registered = receipt() | {"namespace": "sp-ws-" + uuid.UUID(workspace_id).hex}
    row["namespace_name"] = registered["namespace"]
    row["operation_request_json"] = json.dumps(registered)
    row["actual_state_json"]["external_registration"]["binding_digest"] = hashlib.sha256(
        domain_serving_results.canonical(registered).encode()
    ).hexdigest()
    parameters = {
        "product_run_id": "original-run",
        "provider_account_id": registered["aws_account_id"],
        "credential_id": "credential-a",
        "controller_deployment_id": "30000000-0000-0000-0000-000000000003",
        "allocation_id": "allocation",
        "registered_binding_sha256": hashlib.sha256(
            domain_serving_results.canonical({field: registered[field] for field in domain_registered_target.FIELDS}).encode()
        ).hexdigest(),
    }
    approved = OperationRequest("provision", "approved-key", parameters)
    operation = {
        "requester": "human",
        "workspace_id": workspace_id,
        "request_payload": encode_payload(approved),
        "plan_digest": payload_digest(approved),
    }
    execution, grant = original()
    grant["authority_reference_id"] = {"S": "original-authority"}
    records = {
        "EXEC#original-run": execution,
        "GRANT#original-run#1": grant,
        "AUTHORITY#original-authority": {"status": {"S": "active"}, "human_id": {"S": "owner"}},
    }

    def read(partition, key):
        assert partition == "TENANT#tenant"
        return deepcopy(records.get(key))

    class Cognito:
        def list_users(self, **kwargs):
            assert kwargs["Filter"] == 'sub = "human"'
            return {"Users": [{"Username": "human"}]}

        def admin_get_user(self, **kwargs):
            return {"Enabled": True, "UserAttributes": [{"Name": "sub", "Value": "human"}, {"Name": "custom:org_id", "Value": "tenant"}]}

    monkeypatch.setattr(domain_current_identity, "cognito_user_pool_id", lambda: "fixture-pool")
    monkeypatch.setattr(domain_current_identity, "aws_client", lambda service: Cognito())

    workspace_grants = [{"permissions": "workspace:read", "revoked_at": None}]

    class Domain:
        async def fetchrow(self, query, *args):
            return deepcopy(row)

        async def fetch(self, query, *args):
            assert args == (operation["workspace_id"], "10000000-0000-0000-0000-000000000001", "human")
            return deepcopy(workspace_grants)

    @asynccontextmanager
    async def connect(binding):
        yield Domain()

    monkeypatch.setattr(domain_registered_target, "domain_connect", connect)
    monkeypatch.setattr(domain_serving_results, "domain_connect", connect)
    return SimpleNamespace(
        db=db_session,
        store=SimpleNamespace(_read=read),
        operation=operation,
        binding=SimpleNamespace(org_id="10000000-0000-0000-0000-000000000001", adp_org_id="tenant"),
        mapping=mapping,
        member=member,
        product=product,
        credential=credential,
        run=run,
        records=records,
        workspace_row=row,
        workspace_grants=workspace_grants,
    )


@pytest.mark.parametrize(
    "change", ["none", "revoked_installation", "disputed", "foreign_installation", "membership", "product", "consent", "run", "source"]
)
@pytest.mark.parametrize("workspace_mode", ["dedicated", "management"])
async def test_actual_gateway_ownership_and_product_rows_gate_original_source(source_context, change, workspace_mode):
    from src.internal.domain_serving_results import original_source

    context = source_context
    if workspace_mode == "management":
        from tests.internal.test_domain_registered_target import shared_row

        original_row = deepcopy(context.workspace_row)
        row = shared_row(context.operation["workspace_id"])
        for key in ("workspace_name", "namespace_name", "operation_request_json", "adp_org_id"):
            row[key] = original_row[key]
        row["org_id"] = context.binding.org_id
        row["membership"].update(org_id=context.binding.org_id, namespace=original_row["namespace_name"], namespace_uid="namespace-uid")
        row["registration"].update(
            org_id=context.binding.org_id,
            binding_digest=original_row["actual_state_json"]["external_registration"]["binding_digest"],
        )
        generation = hashlib.sha256(
            (
                "superplane-membership:v1:"
                + json.dumps([row["org_id"], row["workspace_id"], row["cluster_id"], row["operation_id"]], separators=(",", ":"))
            ).encode()
        ).hexdigest()
        row["membership"].update(generation=generation, credential_reference_id="membership:" + generation)
        row["platform_eligible"] = True
        row["actual_state_json"]["external_registration"]["management_namespace"] = True
        context.workspace_row.clear()
        context.workspace_row.update(row)
        context.workspace_grants.clear()
    if change == "revoked_installation":
        context.db.add(InstallationRevocation(installation_id="5", org_id="tenant"))
    elif change == "disputed":
        context.mapping.ownership_disputed = True
        context.db.add(InstallationOwnershipConflict(installation_id="5", org_id="tenant", source="channel_tenant_map"))
    elif change == "foreign_installation":
        context.mapping.org_id = "other-tenant"
    elif change == "membership":
        context.member.revoked_at = datetime.now(UTC)
    elif change == "product":
        context.product.archived_at = datetime.now(UTC)
    elif change == "consent":
        context.credential.agent_consent = False
    elif change == "run":
        context.run.owner_user_id = "other-owner"
    elif change == "source":
        context.records["EXEC#original-run"]["issue_number"] = {"N": "0"}
    await context.db.commit()
    if change == "none":
        assert context.mapping.install_metadata is None
        assert await original_source(context.db, context.store, context.binding, context.operation, "original-run") == target()
    else:
        with pytest.raises((HTTPException, ValueError)):
            await original_source(context.db, context.store, context.binding, context.operation, "original-run")


def test_completed_original_run_retains_only_its_issue_target():
    assert target() == {
        "run_id": "original-run",
        "repo": "example/models",
        "issue": 27,
        "installation_id": 5,
        "repository_id": 7,
    }


@pytest.mark.parametrize(
    "change",
    [
        "missing_issue",
        "missing_repo_id",
        "foreign_run",
        "foreign_tenant",
        "revoked",
        "cancelled",
        "foreign_owner",
        "foreign_repo",
        "attempt",
        "provider",
    ],
)
def test_missing_or_changed_assignment_never_selects_another_destination(change):
    execution, grant = original()
    if change == "missing_issue":
        del execution["issue_number"]
    elif change == "missing_repo_id":
        del execution["provider_repository_id"]
    elif change == "foreign_run":
        execution["invocation_id"] = {"S": "other-run"}
    elif change == "foreign_tenant":
        execution["tenant_id"] = {"S": "other-tenant"}
    elif change == "revoked":
        grant["revoked"] = {"BOOL": True}
    elif change == "cancelled":
        execution["status"] = {"S": "cancelled"}
    elif change == "foreign_owner":
        grant["authority_human_id"] = {"S": "other-human"}
    elif change == "foreign_repo":
        grant["repo_scope"] = {"SS": ["example/other"]}
    elif change == "attempt":
        grant["principal"] = {"S": "original-run#2"}
    elif change == "provider":
        execution["provider"] = {"S": "gitlab"}
    with pytest.raises(HTTPException):
        source_target(execution, grant, tenant="tenant", run_id="original-run", owner_ids={"owner"})


@pytest.mark.parametrize("loss", ["before_post", "after_post", "none"])
async def test_new_reporter_reconciles_failed_or_response_lost_publication(loss):
    comments, calls, authorizations = [], [], []
    body = "<!-- adp-superplane-inference:v1:fixed -->\nVerified inference."
    fail = loss != "none"

    def transport(request):
        nonlocal fail
        calls.append((request.method, request.url.path))
        assert request.url.host == "api.github.com"
        if request.url.path == "/repos/example/models":
            return httpx.Response(200, json={"id": 7, "full_name": "example/models"})
        if request.url.path == "/repos/example/models/issues/27":
            return httpx.Response(200, json={"number": 27})
        assert request.url.path == "/repos/example/models/issues/27/comments"
        if request.method == "GET":
            return httpx.Response(200, json=deepcopy(comments))
        assert request.method == "POST"
        if fail and loss == "before_post":
            fail = False
            raise httpx.ConnectError("fixture transport unavailable", request=request)
        comments.append({"id": 31, "body": body, "user": {"type": "Bot"}, "performed_via_github_app": {"id": 11}})
        if fail:
            fail = False
            raise httpx.ReadError("fixture response lost", request=request)
        return httpx.Response(201, json=comments[-1])

    async def authorize():
        authorizations.append(True)

    async with httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(transport)) as client:
        if loss != "none":
            with pytest.raises(httpx.TransportError):
                await IssuePublisher().send(client, target(), body, {}, 11, authorize=authorize)
        receipt = await IssuePublisher().send(client, target(), body, {}, 11, authorize=authorize)
        assert receipt["comment_id"] == 31
        assert receipt["target"] == target()
        assert await IssuePublisher().send(client, target(), body, {}, 11, authorize=authorize) == receipt
    assert len(comments) == 1
    assert len(authorizations) == len(calls)
    assert sum(method == "POST" for method, _ in calls) == (2 if loss == "before_post" else 1)


@pytest.mark.parametrize("fault", ["repository", "issue", "revoked", "forged_comment", "incomplete_pages"])
async def test_publication_refuses_changed_target_or_unbounded_reconciliation(fault):
    posts, checks = [], []
    body = "<!-- adp-superplane-inference:v1:fixed -->\nVerified inference."

    def transport(request):
        if request.url.path == "/repos/example/models":
            return httpx.Response(200, json={"id": 99 if fault == "repository" else 7, "full_name": "example/models"})
        if request.url.path == "/repos/example/models/issues/27":
            return httpx.Response(200, json={"number": 99 if fault == "issue" else 27})
        if request.method == "GET":
            if fault == "forged_comment":
                return httpx.Response(
                    200, json=[{"id": 31, "body": body + "changed", "user": {"type": "Bot"}, "performed_via_github_app": {"id": 11}}]
                )
            return httpx.Response(200, json=[], headers={"Link": '<https://api.github.com/next>; rel="next"'})
        posts.append(request)
        raise AssertionError("publication must not occur")

    async def authorize():
        checks.append(True)
        if fault == "revoked" and len(checks) > 1:
            raise HTTPException(403, "fixture revoked")

    async with httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(transport)) as client:
        with pytest.raises((HTTPException, ValueError)):
            await IssuePublisher().send(client, target(), body, {}, 11, authorize=authorize)
    assert not posts
