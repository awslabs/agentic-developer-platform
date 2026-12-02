"""GitLab AI-DLC broker scope, exact human trigger and publication retries."""

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from src.agentauth import gitlab_authoring as authoring
from src.agentauth.bootstrap import BootstrapRefusedError
from src.agentauth.routes import get_agent_runtime
from tests.agentauth.test_external_roots import post
from tests.agentauth.test_gitlab_product_execution import product_root, root_client, store, sts

AsyncClient = httpx.AsyncClient

__all__ = ["product_root", "root_client", "store", "sts"]


@pytest.fixture
def native(monkeypatch):
    issues, notes, calls = {}, {}, []

    def send(request):
        calls.append(request)
        parts = request.url.path.split("/")
        project = int(parts[4])
        assert request.headers["PRIVATE-TOKEN"] == f"project-{project}"
        payload = json.loads(request.content or b"{}")
        rows = issues.setdefault(project, [])
        if len(parts) == 6:
            if request.method == "POST":
                rows.append({"iid": len(rows) + 1, "project_id": project, "state": "opened", **payload})
                return httpx.Response(201, json=rows[-1])
            marker = request.url.params.get("search", "")
            return httpx.Response(200, json=[row for row in rows if marker in row.get("description", "")])
        iid = int(parts[6])
        if len(parts) == 7:
            return httpx.Response(200, json=next(row for row in rows if row["iid"] == iid))
        thread = notes.setdefault((project, iid), [])
        if len(parts) == 9:
            return httpx.Response(200, json=next(note for note in thread if note["id"] == int(parts[8])))
        if request.method == "POST":
            thread.append({"id": len(thread) + 1, **payload})
            return httpx.Response(201, json=thread[-1])
        return httpx.Response(200, json=thread)

    client = httpx.Client
    monkeypatch.setattr(authoring.httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(send), **kwargs))
    monkeypatch.setattr(authoring, "project_credential", lambda target: {"token": f"project-{target['project_id']}"})
    context = {"instance": "https://gitlab.example", "project_id": 7, "repo": "group/planning", "issue": 12, "subject": "42"}
    return context, issues, notes, calls


def test_cross_project_retry_retains_epic_and_story_with_distinct_credentials(native):
    context, issues, notes, calls = native
    target = {**context, "project_id": 8, "repo": "group/service"}
    epic_request = authoring.AuthoringRequest(operation="publish", key="epic", title="Epic", description="Reviewed epic")
    epic = authoring.provider(context, "publish", context, epic_request)
    request = authoring.AuthoringRequest(operation="publish", key="revision:api", title="Story", description="Reviewed story")
    child = authoring.provider(context, "publish", target, request)
    link = authoring.AuthoringRequest(operation="link", key="revision:api", parent=epic["number"], issue=child["number"])
    authoring.link_reference(context, target, link)
    authoring.link_reference(context, target, link)
    assert authoring.provider(context, "publish", context, epic_request) == epic
    assert authoring.provider(context, "publish", target, request) == child
    assert len(issues[7]) == len(issues[8]) == len(notes[(7, 1)]) == 1
    assert "project-" not in json.dumps([epic, child])
    assert not any(call.method == "PUT" for call in calls)
    issues[8][0]["description"] = "Changed by another actor\n" + authoring.issue_marker(context, "revision:api")
    with pytest.raises(BootstrapRefusedError, match="differs"):
        authoring.provider(context, "publish", target, request)
    issues[8][0]["description"] = "Removed marker"
    with pytest.raises(BootstrapRefusedError, match="owned"):
        authoring.link_reference(context, target, link)


@pytest.mark.parametrize("author,system", [("42", False), ("99", False), ("42", True)])
def test_context_reads_exact_native_human_trigger(native, author, system):
    context, issues, notes, calls = native
    context["trigger_note_id"] = 91
    issues[7] = [{"iid": 12, "project_id": 7, "title": "Intent", "description": "Task", "state": "opened"}]
    notes[(7, 12)] = [{"id": 91, "body": "Approve", "system": system, "author": {"id": int(author)}}]
    request = authoring.AuthoringRequest(operation="context")
    if author != "42" or system:
        with pytest.raises(BootstrapRefusedError, match="author"):
            authoring.provider(context, "context", context, request)
    else:
        result = authoring.provider(context, "context", context, request)
        assert result["trigger"]["id"] == 91
        assert "author" not in result["trigger"]


@pytest.mark.parametrize("product_root", ["aidlc"], indirect=True)
async def test_route_requires_current_root_product_membership(product_root, root_client, store, db_session, monkeypatch):
    from sqlalchemy import delete

    from src.shared.models.organization import TeamMembership

    document, _ = product_root
    document["envelope"].setdefault("payload", {}).setdefault("source", {})["note_id"] = 91
    assert (await post(root_client, document)).status_code == 200
    grant = store.live_grant(invocation_id="root-a", tenant_id="tenant", attempt=1, now=datetime.now(UTC))
    record = SimpleNamespace(tenant_id="tenant", invocation_id="root-a")
    runtime = SimpleNamespace(store=store, authenticate=Mock(return_value=(None, record, record, grant)))
    live = AsyncMock(return_value=(None, record, record, grant))
    monkeypatch.setattr("src.agentauth.run_services.live_context", live)

    @asynccontextmanager
    async def session():
        yield db_session

    monkeypatch.setattr(authoring, "get_session_factory", lambda: session)
    provider = []

    def publish(context, operation, target, request):
        provider.append(target)
        assert context["trigger_note_id"] == 91
        return {"issue": {}}

    monkeypatch.setattr(authoring, "provider", publish)
    app = FastAPI()
    app.include_router(authoring.router)
    app.dependency_overrides[get_agent_runtime] = lambda: runtime
    async with AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://gateway.test") as client:
        assert (await client.post("/gitlab/authoring", json={"operation": "context"})).status_code == 200
        # A second live_context call opens a separate Product-locking session:
        # PostgreSQL would block on this request's own publication transaction.
        assert live.await_count == 1
        runtime.authenticate.assert_called_once()
        assert (await client.post("/gitlab/authoring", json={"operation": "publish", "project_id": 999})).status_code == 409
        await db_session.execute(delete(TeamMembership).where(TeamMembership.user_id == "human"))
        await db_session.commit()
        assert (await client.post("/gitlab/authoring", json={"operation": "context"})).status_code == 409
    assert len(provider) == 1


def test_gitlab_profile_scope_uses_protected_project_binding():
    from src.agentauth.flow_authoring_context import launch_scope

    grant = SimpleNamespace(
        tenant_id="tenant", repo_scope={"group/repo"}, authority=SimpleNamespace(kind="gitlab_event", org_id="tenant", human_id="human")
    )
    binding = {
        "repo": "group/repo",
        "human_id": "human",
        "instance": "https://gitlab.example",
        "project_id": 7,
        "adp_project_id": "project",
        "product_id": "product",
        "relationship_revision": 2,
        "issue": 1,
    }
    execution = {"repo": {"S": "group/repo"}, "persona": {"S": "aidlc"}, "gitlab_binding": {"S": json.dumps(binding)}}
    scope = launch_scope(execution, grant)
    assert scope["admitted_project"] == {"product_id": "product", "project_id": "project", "relationship_revision": 2}
    assert scope["source"]["repository_id"] == 7
    execution["parent_principal"] = {"S": "parent"}
    with pytest.raises(BootstrapRefusedError):
        launch_scope(execution, grant)


def test_host_proposal_matches_real_engine_schema_and_gitlab_adapter(monkeypatch):
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4] / "modules/agent-factory/agent-worker-image"))
    from lib.gitlab_aidlc import proposal

    from src.orchestration.gitlab_flow import acceptance_violations
    from src.orchestration.proposal import LoopProposal, validate_proposal

    context = {
        "instance": "https://gitlab.example",
        "repository_id": 1,
        "repository": "group/planning",
        "product_id": "product",
        "project_id": "project",
        "issue": {"iid": 7, "title": "Feature"},
        "repositories": [{"repository": "group/service", "project_id": 2, "instance": "https://gitlab.example"}],
    }
    expiry = datetime.now(UTC) + timedelta(hours=2)
    plan = {
        "stories": [{"key": "api", "title": "API", "repository": "group/service", "depends_on": []}],
        "execution_bounds": {"max_spend_usd": "25", "expires_at": expiry.isoformat()},
    }
    document = LoopProposal.model_validate(proposal(context, plan, {"api": {"number": 21}, "eval": {"number": 22}}, {"number": 20}, "tenant"))
    assert validate_proposal(document) == []
    assert acceptance_violations(document) == []
    policy = document.proposed_execution_policy
    assert policy.limits.max_spend_usd == Decimal("25")
    assert policy.expires_at == expiry
    assert policy.repository_ids == ["group/planning", "group/service"]
    evaluation = next(node for node in document.nodes if node.kind == "eval")
    assert evaluation.issue_ref == "22"
    assert evaluation.repository_identity == "group/planning"
    assert evaluation.provider_repository_id == 1
    assert evaluation.repository_connection.model_dump(mode="json") == {
        "provider": "gitlab",
        "instance": "https://gitlab.example",
        "project_id": 1,
    }
    assert policy.evaluation_acceptance == {evaluation.address: "human"}


def test_closed_publication_is_not_reused_for_a_new_flow(native):
    context, issues, _, _ = native
    request = authoring.AuthoringRequest(operation="publish", key="story", title="Story", description="Reviewed")
    authoring.provider(context, "publish", context, request)
    issues[7][0]["state"] = "closed"
    with pytest.raises(BootstrapRefusedError, match="closed"):
        authoring.provider(context, "publish", context, request)
    assert len(issues[7]) == 1


@pytest.mark.parametrize("revoked", [False, True])
async def test_live_authority_recheck_does_not_reenter_locked_product(monkeypatch, revoked):
    """Exercise real live_context with two sessions contending for one row lock."""
    import asyncio

    lock = asyncio.Lock()
    record = SimpleNamespace(tenant_id="tenant", invocation_id="run")
    grant = SimpleNamespace(authority=SimpleNamespace(kind="gitlab_event"))
    result = (None, record, record, grant)
    auth_calls = 0

    def authenticate(*_):
        nonlocal auth_calls
        auth_calls += 1
        if revoked and auth_calls == 3:
            raise BootstrapRefusedError("revoked before publication")
        return result

    async def validate_flow(*_):
        async with lock:
            pass

    runtime = SimpleNamespace(
        authenticate=authenticate, validate_flow=validate_flow, store=SimpleNamespace(_read=lambda *_: {"persona": {"S": "aidlc"}})
    )
    context = {
        "tenant_id": "tenant",
        "instance": "https://gitlab.example",
        "product_id": "product",
        "adp_project_id": "project",
        "project_id": 7,
        "subject": "42",
    }
    binding = SimpleNamespace(
        source="gitlab",
        tenant_id="tenant",
        instance=context["instance"],
        product_id="product",
        adp_project_id="project",
        project_id=7,
        personas={"aidlc"},
        model_dump=lambda **_: {},
    )

    @asynccontextmanager
    async def session():
        try:
            yield SimpleNamespace(commit=AsyncMock())
        finally:
            if lock.locked():
                lock.release()

    async def validate_execution(*_):
        await lock.acquire()
        return context

    monkeypatch.setattr(authoring, "get_session_factory", lambda: session)
    monkeypatch.setattr(authoring, "validate_execution", validate_execution)
    monkeypatch.setattr(authoring, "resolve_product", AsyncMock())
    monkeypatch.setattr(authoring, "root_bindings", lambda: [binding])
    publish = Mock(return_value={"url": "https://gitlab.example/note"})
    monkeypatch.setattr(authoring, "provider", publish)
    app = FastAPI()
    app.include_router(authoring.router)
    app.dependency_overrides[get_agent_runtime] = lambda: runtime
    async with AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://gateway.test") as client:
        response = await asyncio.wait_for(
            client.post(
                "/gitlab/authoring", json={"operation": "note"}, headers={"X-Adp-Run-Credential": "credential", "X-Adp-Workload-Token": "pod"}
            ),
            timeout=2,
        )
    assert response.status_code == (409 if revoked else 200)
    assert publish.call_count == (0 if revoked else 1)
    assert not lock.locked()
