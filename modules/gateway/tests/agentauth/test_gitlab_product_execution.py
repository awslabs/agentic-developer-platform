"""Real DB/DynamoDB admission, attribution and revocation for GitLab developers."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import boto3
import pytest
from sqlalchemy import delete

from src.agentauth.bootstrap import BootstrapRefusedError
from src.agentauth.gitlab_execution import GITLAB_PERSONAS, validate_execution
from src.gitlab.home_models import ProductGitlabHome
from src.gitlab.homes import desired_members, membership_digest
from src.products.models import Product, ProductProjectBinding, Project, ProjectRun
from src.shared.models.organization import Team, TeamMembership
from tests.agentauth.test_external_roots import body, post
from tests.agentauth.test_external_roots import root_client as root_client_fixture
from tests.agentauth.test_external_roots import store as store_fixture
from tests.agentauth.test_external_roots import sts as sts_fixture
from tests.agentauth.test_model_identity import PROOF, call
from tests.agentauth.test_model_identity import context as model_context_fixture

root_client = root_client_fixture
store = store_fixture
sts = sts_fixture
model_context = model_context_fixture


@pytest.fixture
async def product_root(root_client, db_session, monkeypatch, request):
    persona = getattr(request, "param", "agent-codex-developer")
    # These fixtures exercise Product admission/cancellation after model setup.
    # Missing/default/evidence failures have their own readiness boundary tests.
    monkeypatch.setattr("src.agentauth.gitlab_model_readiness.require_gitlab_model_ready", AsyncMock(return_value=None))
    monkeypatch.setenv("FEATURE_GITLAB_ENABLED", "true")
    db_session.add(Team(id="team", org_id="tenant", department_id="department", name="Development"))
    db_session.add(TeamMembership(user_id="human", org_id="tenant", team_id="team", role="member", is_primary=True))
    product = Product(
        id="product",
        tenant_id="tenant",
        name="Product",
        purpose="Build software",
        intended_users=[],
        owner_user_id="human",
        team_id="team",
        starting_point="new",
        created_by="human",
    )
    db_session.add(product)
    db_session.add(Project(id="project", tenant_id="tenant", name="Project", owner_user_id="human"))
    db_session.add(ProductProjectBinding(tenant_id="tenant", product_id="product", project_id="project", is_base=True, provenance={}))
    await db_session.commit()
    members = await desired_members(db_session, product)
    assert set(members) == {"human"}
    db_session.add(
        ProductGitlabHome(
            tenant_id="tenant",
            product_id="product",
            instance_url="https://gitlab.example",
            group_id=4,
            full_path="group",
            status="ready",
            members={"human": 42},
            membership_digest=membership_digest(members),
            checked_at=datetime.now(UTC),
        )
    )
    await db_session.commit()
    bindings = json.loads(__import__("os").environ["ADP_MODEL_ROOT_BINDINGS"])
    bindings[1].update(
        product_id="product",
        adp_project_id="project",
        agent_user_id=99,
        personas=[persona],
        credential_secret_arn="arn:aws:secretsmanager:us-east-1:123456789012:secret:gitlab-project-7-AbCdEf",
    )
    if persona == "agent-codex-operations":
        bindings[1]["operations"] = {
            "issue": 12,
            "ref": "main",
            "base_sha": "a" * 40,
            "paths": ["docs/fixture.txt"],
            "acceptance_jobs": ["test"],
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        }
    monkeypatch.setenv("ADP_MODEL_ROOT_BINDINGS", json.dumps(bindings))
    table = boto3.resource("dynamodb", region_name="us-east-1").create_table(
        TableName="gitlab-events",
        BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "event_id", "KeyType": "HASH"}, {"AttributeName": "arrived_at", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "event_id", "AttributeType": "S"}, {"AttributeName": "arrived_at", "AttributeType": "S"}],
    )
    monkeypatch.setenv("WEBHOOK_EVENTS_TABLE", table.name)
    document = body("gitlab")
    document["envelope"].update(persona=persona, source_ref={"repo": "group/repo", "issue": 12})
    return document, table


@pytest.mark.parametrize("product_root", sorted(GITLAB_PERSONAS), indirect=True)
async def test_admission_is_product_attributed_idempotent_and_revocable(product_root, root_client, store, db_session):
    document, table = product_root
    response = await post(root_client, document)
    assert response.status_code == 200, response.text
    envelope = response.json()["envelope"]
    assert (envelope["tenant_id"], envelope["product_id"], envelope["project_id"]) == ("tenant", "product", "project")
    attribution = await db_session.get(ProjectRun, ("tenant", "root-a"))
    assert (attribution.product_id, attribution.project_id, attribution.owner_user_id) == ("product", "project", "human")
    rows = table.scan()["Items"]
    assert len(rows) == 1
    assert rows[0]["source_url"] == "https://gitlab.example/group/repo/-/issues/12"
    assert rows[0]["channel"] == "gitlab" and rows[0]["user_id"] == "human"
    assert (await post(root_client, document)).json()["envelope"] == envelope
    assert len(table.scan()["Items"]) == 1
    execution = store._read("TENANT#tenant", "EXEC#root-a")
    grant = store.live_grant(invocation_id="root-a", tenant_id="tenant", attempt=1, now=datetime.now(UTC))
    assert (await validate_execution(db_session, execution, grant))["product_id"] == "product"
    await db_session.execute(delete(TeamMembership).where(TeamMembership.user_id == "human"))
    await db_session.commit()
    with pytest.raises(BootstrapRefusedError):
        await validate_execution(db_session, execution, grant)


async def test_automation_adoption_preserves_signed_run_but_obeys_current_controls(product_root, root_client, store, db_session, monkeypatch):
    from src.agentauth.root_bindings import root_bindings
    from src.gitlab.home_models import ProductGitlabAutomation

    document, _ = product_root
    assert (await post(root_client, document)).status_code == 200
    old = next(binding for binding in root_bindings() if binding.source == "gitlab")
    current = old.model_copy(update={"managed": True, "credential_secret_arn": old.credential_secret_arn + "-automatic"})
    monkeypatch.setenv("ADP_GITLAB_AUTOMATION_TABLE", "fixture-table")
    monkeypatch.setattr("src.gitlab.automation_registry.registered_roots", lambda static: [current])
    config = ProductGitlabAutomation(
        tenant_id="tenant", product_id="product", default_project_id="project", enabled=True, personas=sorted(current.personas), updated_by="human"
    )
    db_session.add(config)
    await db_session.commit()
    execution = store._read("TENANT#tenant", "EXEC#root-a")
    grant = store.live_grant(invocation_id="root-a", tenant_id="tenant", attempt=1, now=datetime.now(UTC))
    assert (await validate_execution(db_session, execution, grant))["credential_secret_arn"] == old.credential_secret_arn
    config.enabled = False
    await db_session.commit()
    with pytest.raises(BootstrapRefusedError):
        await validate_execution(db_session, execution, grant)


@pytest.mark.parametrize("change", ["foreign_repo", "foreign_human", "viewer", "archived", "unbound"])
async def test_unauthorized_product_event_never_creates_authority(product_root, root_client, store, db_session, change):
    document, table = product_root
    if change == "foreign_repo":
        document["envelope"]["source_ref"]["repo"] = "other/repo"
    elif change == "foreign_human":
        document["subject"] = "77"
    elif change == "viewer":
        from sqlalchemy import update

        await db_session.execute(update(TeamMembership).values(role="viewer"))
    elif change == "archived":
        (await db_session.get(Product, ("tenant", "product"))).archived_at = datetime.now(UTC)
    elif change == "unbound":
        await db_session.execute(delete(ProductProjectBinding))
    await db_session.commit()
    assert (await post(root_client, document)).status_code == 403
    assert store._read("INVOCATION#root-a", "DISPATCH") is None
    assert table.scan()["Items"] == []


async def test_gitlab_lifecycle_does_not_alias_github_claim_keys(product_root, root_client, store, monkeypatch):
    from src.orchestration.work_admission import worker_checkpoint

    document, _ = product_root
    assert (await post(root_client, document)).status_code == 200
    monkeypatch.setenv("ADP_WORK_CLAIMS_ENABLED", "true")

    def no_github_claim_session():
        raise AssertionError("GitLab numeric project IDs must not address GitHub claims")

    monkeypatch.setattr("src.shared.database.get_session_factory", no_github_claim_session)
    await worker_checkpoint(org_id="tenant", invocation_id="root-a", store=store)
    await worker_checkpoint(org_id="tenant", invocation_id="root-a", terminal=True, store=store)


@pytest.mark.parametrize("product_root", sorted(GITLAB_PERSONAS), indirect=True)
async def test_product_root_reaches_model_with_human_budget_and_revocation(product_root, root_client, store, db_session, monkeypatch, model_context):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from src.agentauth.routes import AgentRuntime

    document, _ = product_root
    assert (await post(root_client, document)).status_code == 200
    grant = store.live_grant(invocation_id="root-a", tenant_id="tenant", attempt=1, now=datetime.now(UTC))
    caller = SimpleNamespace(tenant_id="tenant", invocation_id="root-a")
    runtime = AgentRuntime(store=store, workloads=None)

    def authenticate(credential, workload):
        if (credential, workload) != ("credential", "pod"):
            raise BootstrapRefusedError("invalid worker")
        return None, caller, caller, grant

    @asynccontextmanager
    async def session():
        yield db_session

    monkeypatch.setattr(runtime, "authenticate", authenticate)
    monkeypatch.setattr("src.agentauth.routes.get_agent_runtime", lambda: runtime)
    monkeypatch.setattr("src.shared.database.get_session_factory", lambda: session)
    sent, consumed = await call(model_context, PROOF, path="/openai/v1/responses")
    assert sent[0]["status"] == 200
    assert len(consumed) == 2
    binding = model_context._protected_run_binding
    assert (binding.run_id, binding.tenant_id, binding.root_human_id, binding.is_human_rooted) == ("root-a", "tenant", "human", True)
    assert binding.flow_id is None

    await db_session.execute(delete(TeamMembership).where(TeamMembership.user_id == "human"))
    await db_session.commit()
    model_context._protected_run_binding = None
    sent, consumed = await call(model_context, PROOF, path="/openai/v1/responses")
    assert sent[0]["status"] == 403
    assert consumed == []
    assert model_context._protected_run_binding is None


@pytest.mark.parametrize("product_root", ["agent-codex-reviewer"], indirect=True)
async def test_mr_admission_binds_protected_revision_and_activity(product_root, root_client, store, monkeypatch):
    document, table = product_root
    document["envelope"]["source_ref"]["pr"] = 12
    bound = {
        "number": 12,
        "head_ref": "agent/codex-issue-3-run",
        "base_ref": "main",
        "expected_head_sha": "a" * 40,
        "html_url": "https://gitlab.example/group/repo/-/merge_requests/12",
    }
    monkeypatch.setattr("src.agentauth.gitlab_execution.review_target", lambda context, number: bound)
    response = await post(root_client, document)
    assert response.status_code == 200, response.text
    assert response.json()["envelope"]["source_ref"]["sha"] == "a" * 40
    assert table.scan()["Items"][0]["source_url"] == bound["html_url"]
    execution = store._read("TENANT#tenant", "EXEC#root-a")
    assert json.loads(execution["gitlab_binding"]["S"])["review"] == bound


def test_live_mr_binding_rejects_foreign_projects_and_selects_read_only_for_human_branches(monkeypatch):
    import httpx

    from src.agentauth import gitlab_execution as module

    context = {"instance": "https://gitlab.example", "project_id": 7, "repo": "group/repo"}
    mr = {
        "iid": 12,
        "project_id": 7,
        "source_project_id": 7,
        "target_project_id": 7,
        "source_branch": "agent/codex-issue-3-run",
        "target_branch": "release/one",
        "sha": "a" * 40,
        "state": "opened",
    }
    calls = []

    def transport(request):
        calls.append(str(request.url))
        assert request.headers["PRIVATE-TOKEN"] == "fixture"
        if "/repository/branches/" in str(request.url):
            return httpx.Response(200, json={"name": "release/one", "commit": {"id": "b" * 40}})
        return httpx.Response(200, json=mr)

    client = httpx.Client
    monkeypatch.setattr(module, "project_credential", lambda c: {"token": "fixture"})
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(transport), **kwargs))
    assert module.review_target(context, 12)["expected_head_sha"] == "a" * 40
    mr["source_project_id"] = 8
    with pytest.raises(BootstrapRefusedError):
        module.review_target(context, 12)
    mr.update(source_project_id=7, source_branch="human/repair")
    assert module.review_target(context, 12)["review_only"] == {"base_sha": "b" * 40, "merged": False, "merge_sha": None}
    assert calls[-1].endswith("/repository/branches/release%2Fone")
    mr["state"] = "closed"
    with pytest.raises(BootstrapRefusedError):
        module.review_target(context, 12)
