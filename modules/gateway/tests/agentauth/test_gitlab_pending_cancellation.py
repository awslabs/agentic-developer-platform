"""Real atomic cancellation/bootstrap races; no live AWS or paid worker."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import boto3
import pytest
from botocore.exceptions import EndpointConnectionError
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.activity import project_routes
from src.activity.control_service import ControlError
from src.activity.service import ActivityService
from src.agentauth.bootstrap import BootstrapRefusedError, envelope_digest
from src.agentauth.external_roots import provision_root
from src.agentauth.gitlab_pending_cancellation import GitlabPendingCancellation, authorize_scope
from src.agentauth.workload import VerifiedPod
from tests.agentauth.test_bootstrap_routes import store as store_fixture

store = store_fixture

BODY = {"command_id": "d74a0f6a-f587-45cd-bd9c-303f0a6b2176", "reason": "Stop the owned test"}
POD = VerifiedPod("pod-uid", "worker", "adp-agents", "adp-agent", "10.1.1.1")


@pytest.fixture
def pending(store, monkeypatch, request):
    monkeypatch.setenv("WEBHOOK_EVENTS_TABLE", "events-test")
    store.client.create_table(
        TableName="events-test",
        BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "event_id", "KeyType": "HASH"}, {"AttributeName": "arrived_at", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "event_id", "AttributeType": "S"}, {"AttributeName": "arrived_at", "AttributeType": "S"}],
    )
    now = datetime.now(UTC)
    envelope = {
        "message_id": "native-run",
        "tenant_id": "tenant",
        "arrived_at": now.isoformat(),
        "persona": "agent-codex-developer",
        "source_ref": {"repo": "group/repo", "issue": 1},
    }
    if getattr(request, "param", None) is not None:
        envelope["repository_context"] = request.param
    context = {
        "source": "gitlab",
        "tenant_id": "tenant",
        "human_id": "human",
        "repo": "group/repo",
        "instance": "https://gitlab.example.test",
        "project_id": 2,
        "issue": 1,
        "persona": envelope["persona"],
        "product_id": "product",
        "adp_project_id": "project",
        "relationship_revision": 1,
        "subject": "12",
    }

    def provision():
        provision_root(store, envelope, source="gitlab", human_id="human", team_id="team", now=now, gitlab_context=context)

    provision()
    service = GitlabPendingCancellation(store, "events-test")

    def capture():
        return service.capture("tenant", "native-run", "human")

    return SimpleNamespace(store=store, service=service, capture=capture, envelope=envelope, context=context, provision=provision)


def cancel(pending, before=lambda: None, body=None):
    return pending.service.cancel(pending.capture(), body or BODY, before_commit=before)


def test_atomic_terminal_receipt_idempotency_and_late_bootstrap_refused(pending):
    before = pending.capture()
    receipt = cancel(pending)
    after = pending.capture()
    assert after["execution"]["status"] == {"S": "cancelled"}
    assert after["event"]["status"] == {"S": "aborted"}
    assert after["event"]["completed_at"] == {"S": receipt["completed_at"]}
    assert after["event"]["status_updated_at"] == {"S": receipt["completed_at"]}
    assert receipt["status"] == "cancelled_before_bootstrap" and receipt["bootstrap_fenced"] is True
    assert receipt["runtime_authority_issued"] is receipt["queue_settled"] is receipt["workload_absence_verified"] is False
    assert cancel(pending) == receipt
    assert {k: before[k] for k in ("grant", "authority", "dispatch")} == {k: after[k] for k in ("grant", "authority", "dispatch")}
    assert pending.store._read("TENANT#tenant", "REG#native-run#1") is None
    with pytest.raises(BootstrapRefusedError):
        pending.store.bind(invocation_id="native-run", digest=envelope_digest(pending.envelope), pod=POD, now=datetime.now(UTC))
    assert pending.store._read("POD#pod-uid", "BINDING") is None
    with pytest.raises(BootstrapRefusedError, match="cancelled"):
        pending.provision()


@pytest.mark.parametrize("body", [{**BODY, "reason": "changed"}, {**BODY, "command_id": "11db7198-b77c-4a69-9d81-2d59e6f26b62"}])
def test_conflicting_replays_do_not_rewrite_terminal(pending, body):
    receipt = cancel(pending)
    with pytest.raises(BootstrapRefusedError):
        cancel(pending, body=body)
    assert pending.capture()["receipt"] == receipt


def test_bootstrap_wins_concurrent_transaction_cancellation_refuses(pending):
    def race():
        pending.store.bind(invocation_id="native-run", digest=envelope_digest(pending.envelope), pod=POD, now=datetime.now(UTC))

    with pytest.raises(BootstrapRefusedError):
        cancel(pending, before=race)
    execution = pending.store._read("TENANT#tenant", "EXEC#native-run")
    assert execution["status"] == {"S": "active"} and "abort_command_id" not in execution
    event = boto3.resource("dynamodb", region_name="us-east-1").Table("events-test").scan()["Items"][0]
    assert event["status"] == "queued" and "completed_at" not in event


def test_authoritative_owner_not_worker_editable_activity_or_admin(pending):
    for tenant, human in (("tenant", "other"), ("other", "human")):
        with pytest.raises((BootstrapRefusedError, ControlError)):
            pending.service.capture(tenant, "native-run", human)
    assert pending.capture()["execution"]["status"] == {"S": "pending"}


@pytest.mark.parametrize(
    "change",
    [
        {"workload_binding": {"S": "other"}},
        {"bootstrap_authority_issued_at": {"S": "now"}},
        {"current_attempt": {"N": "2"}},
        {"current_credential_epoch": {"N": "2"}},
        {"parent_principal": {"S": "parent#1"}},
        {"gitlab_binding": {"S": "null"}},
        {"gitlab_binding": {"S": "[]"}},
        {"gitlab_binding": {"S": "invalid"}},
    ],
)
def test_unverifiable_protected_execution_is_refused(pending, change):
    row = pending.capture()["execution"]
    pending.store.client.put_item(TableName=pending.store.table, Item={**row, **change})
    with pytest.raises((BootstrapRefusedError, ControlError)):
        pending.capture()


@pytest.mark.parametrize("field", ["human_id", "product_id", "adp_project_id", "relationship_revision"])
def test_protected_binding_cannot_diverge_from_immutable_dispatch(pending, field):
    row = pending.capture()["execution"]
    context = {**pending.context, field: "other"}
    row["gitlab_binding"] = {"S": json.dumps(context)}
    pending.store.client.put_item(TableName=pending.store.table, Item=row)
    with pytest.raises((BootstrapRefusedError, ControlError)):
        pending.capture()


@pytest.mark.parametrize("version", [0, False, 1])
def test_even_falsy_claim_version_is_not_a_no_claim_root(pending, version):
    row = pending.capture()["execution"]
    row["gitlab_binding"] = {"S": json.dumps({**pending.context, "work_claim_version": version})}
    pending.store.client.put_item(TableName=pending.store.table, Item=row)
    with pytest.raises(BootstrapRefusedError):
        pending.capture()


def test_registration_racing_after_capture_rolls_back_both_updates(pending):
    def race():
        pending.store.client.put_item(TableName=pending.store.table, Item={"pk": {"S": "TENANT#tenant"}, "sk": {"S": "REG#native-run#1"}})

    with pytest.raises(BootstrapRefusedError):
        cancel(pending, before=race)
    row = pending.store._read("TENANT#tenant", "EXEC#native-run")
    assert row["status"] == {"S": "pending"} and "abort_command_id" not in row


def test_lost_success_response_recovers_only_exact_durable_command(pending, monkeypatch):
    original = pending.store.client.transact_write_items

    def ambiguous(**kwargs):
        original(**kwargs)
        raise EndpointConnectionError(endpoint_url="https://dynamodb.example.test")

    monkeypatch.setattr(pending.store.client, "transact_write_items", ambiguous)
    receipt = cancel(pending)
    assert receipt == pending.capture()["receipt"]


def test_replay_reauthorizes_before_returning_receipt(pending):
    cancel(pending)

    def revoked():
        raise BootstrapRefusedError("current membership revoked")

    with pytest.raises(BootstrapRefusedError, match="revoked"):
        cancel(pending, before=revoked)


def test_expired_exact_admission_can_be_stopped_without_issuing_authority(pending):
    # Keep the protected original grant digest consistent with the initial
    # admission, as a naturally expired root would be.
    capture = pending.capture()
    expiry = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    for key in ("grant", "authority"):
        capture[key]["expires_at"] = {"S": expiry}
        pending.store.client.put_item(TableName=pending.store.table, Item=capture[key])
    capture["dispatch"]["grant_digest"] = {"S": envelope_digest(capture["grant"])}
    pending.store.client.put_item(TableName=pending.store.table, Item=capture["dispatch"])
    assert cancel(pending)["runtime_authority_issued"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["product_id", "project_id", "owner_user_id", "relationship_revision", "parent_run_id"])
async def test_current_project_scope_must_match_immutable_run(pending, monkeypatch, field):
    from src.products import budget_routes

    monkeypatch.setattr(budget_routes, "accessible_project", AsyncMock(return_value=(SimpleNamespace(id="product"), None, None, None)))
    run = SimpleNamespace(product_id="product", project_id="project", owner_user_id="human", relationship_revision=1, parent_run_id=None)
    db = SimpleNamespace(get=AsyncMock(return_value=run))
    actor, session = object(), SimpleNamespace(tenant_id="tenant", user_id="human")
    await authorize_scope(db, actor, session, pending.capture())
    setattr(run, field, "changed")
    with pytest.raises(BootstrapRefusedError):
        await authorize_scope(db, actor, session, pending.capture())


@pytest.fixture
async def owner_http(pending, db_session_factory, monkeypatch):
    from src.activity import routes
    from src.activity.control_service import ControlService
    from src.auth.dependencies import get_current_user
    from src.products.models import Product, ProductProjectBinding, Project, ProjectRun
    from src.shared.database import get_db
    from src.shared.models.organization import Organization, Team, TeamMembership, User
    from src.shared.schemas.auth import TokenContext

    async with db_session_factory() as db:
        db.add(Organization(id="tenant", name="Tenant"))
        await db.commit()
        db.add_all(
            [User(id=uid, cognito_sub="sub-" + uid, org_id="tenant", team_id="team", email=uid + "@example.test") for uid in ("human", "other")]
        )
        db.add(Team(id="team", org_id="tenant", department_id="department", name="Development"))
        db.add(
            Product(
                tenant_id="tenant",
                id="product",
                team_id="team",
                name="Product",
                purpose="test",
                intended_users=[],
                owner_user_id="human",
                starting_point="new",
                created_by="human",
            )
        )
        db.add(Project(tenant_id="tenant", id="project", name="Project", owner_user_id="human"))
        await db.commit()
        db.add_all([TeamMembership(user_id=uid, org_id="tenant", team_id="team", role="member", is_primary=True) for uid in ("human", "other")])
        db.add(ProductProjectBinding(tenant_id="tenant", product_id="product", project_id="project", is_base=True, provenance={}))
        db.add(
            ProjectRun(
                tenant_id="tenant", run_id="native-run", product_id="product", project_id="project", owner_user_id="human", relationship_revision=1
            )
        )
        await db.commit()
    monkeypatch.setenv("AGENT_AUTHORITY_ENABLED", "true")
    monkeypatch.setenv("AGENT_AUTHORITY_TABLE", pending.store.table)
    monkeypatch.setenv("FEATURE_AGENT_CONTROL_ENABLED", "true")
    monkeypatch.setattr("src.shared.database.get_session_factory", lambda: db_session_factory)
    user = TokenContext(
        user_id="sub-human", org_id="tenant", team_id="", department_id="", account_type="human", expires_at=datetime.now(UTC) + timedelta(minutes=10)
    )

    async def database():
        async with db_session_factory() as db:
            yield db

    app = FastAPI()
    app.include_router(routes.router)
    app.include_router(project_routes.router)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = database
    table = boto3.resource("dynamodb", region_name="us-east-1").Table("events-test")
    app.dependency_overrides[routes.get_control_service] = lambda: ControlService(table=table, authority_store=pending.store)
    app.dependency_overrides[project_routes.get_service] = lambda: ActivityService(table_name="events-test")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://gateway.example.test") as client:
        yield SimpleNamespace(client=client, user=user, table=table, app=app)


PATH = "/activity/invocations/native-run/agent/abort"


async def test_http_real_identity_project_and_durable_readback(owner_http, pending):
    first = await owner_http.client.post(PATH, json=BODY)
    assert first.status_code == 200, first.text
    assert first.json()["command_status"] == "applied" and first.json()["state"] == "terminal"
    receipt = first.json()["cancellation"]
    assert receipt == pending.capture()["receipt"]
    assert (await owner_http.client.post(PATH, json=BODY)).json() == first.json()
    path = PATH.removesuffix("abort") + "cancellation/" + BODY["command_id"]
    read = await owner_http.client.get(path)
    assert read.status_code == 200 and read.json() == receipt
    assert read.headers["cache-control"] == "no-store"
    assert (await owner_http.client.get(PATH.removesuffix("abort") + "state")).json()["state"] == "terminal"
    owner_http.user.user_id = "sub-other"
    assert (await owner_http.client.get(path)).status_code == 404


@pytest.mark.parametrize("legacy_timestamp", [None, "missing", "stale"])
async def test_cancelled_project_activity_preserves_receipt_timestamp_without_replay(owner_http, pending, monkeypatch, legacy_timestamp):
    response = await owner_http.client.post(PATH, json=BODY)
    assert response.status_code == 200, response.text
    receipt = response.json()["cancellation"]
    row = owner_http.table.scan()["Items"][0]
    if legacy_timestamp == "missing":
        row.pop("status_updated_at", None)
    elif legacy_timestamp == "stale":
        row["status_updated_at"] = row["arrived_at"]
    owner_http.table.put_item(Item=row)
    before = pending.capture()
    # A retained cancellation must become readable after an upgrade without
    # replaying the POST, rewriting storage, or enabling worker admission.
    monkeypatch.setenv("FEATURE_AGENT_CONTROL_ENABLED", "false")
    monkeypatch.setenv("AGENT_AUTHORITY_ENABLED", "false")
    write = Mock(side_effect=AssertionError("reading cancellation must not rewrite it"))
    monkeypatch.setattr(pending.store.client, "transact_write_items", write)
    path = "/v1/products/product/projects/project/agent-invocations/native-run"
    result = await owner_http.client.get(path)
    assert result.status_code == 200, result.text
    item = result.json()
    assert item["status"] == "aborted" and item["liveness"] == "exited"
    assert item["completed_at"] == receipt["completed_at"]
    assert item["invoked_at"] == receipt["arrived_at"]
    assert item["viewer_is_run_owner"] is True and item["root_human_id"] == receipt["human_id"]
    assert (item["product_id"], item["project_id"], item["correlation_id"]) == ("product", "project", receipt["run_id"])
    assert result.headers["cache-control"] == "no-store"
    read = await owner_http.client.get(PATH.removesuffix("abort") + "cancellation/" + BODY["command_id"])
    assert read.status_code == 200 and read.json() == receipt
    assert pending.capture() == before
    assert owner_http.table.scan()["Items"] == [row]
    write.assert_not_called()
    assert (await owner_http.client.get(path.replace("projects/project/", "projects/other/"))).status_code == 404
    owner_http.user.org_id = "foreign"
    assert (await owner_http.client.get(path)).status_code == 403


@pytest.mark.parametrize(
    "changes",
    [
        {"user_id": "sub-other", "is_admin": True, "attributed_user_id": "human", "attributed_org_id": "tenant"},
        {"org_id": "foreign"},
        {"account_type": "service"},
        {"auth_source": "iam"},
        {"expires_at": datetime.now(UTC) - timedelta(minutes=1)},
    ],
)
async def test_http_foreign_admin_service_iam_and_expired_cannot_cancel(owner_http, pending, monkeypatch, changes):
    monkeypatch.setenv("FEATURE_AGENT_CONTROL_ENABLED", "false")
    monkeypatch.setenv("AGENT_AUTHORITY_ENABLED", "false")
    for key, value in changes.items():
        setattr(owner_http.user, key, value)
    response = await owner_http.client.post(PATH, json=BODY)
    assert response.status_code in {404, 409}
    assert pending.capture()["execution"]["status"] == {"S": "pending"}


async def test_worker_writable_activity_forgery_never_authorizes(owner_http, pending, monkeypatch):
    monkeypatch.setenv("FEATURE_AGENT_CONTROL_ENABLED", "false")
    monkeypatch.setenv("AGENT_AUTHORITY_ENABLED", "false")
    row = owner_http.table.scan()["Items"][0]
    row.update(user_id="other", root_human_id="other", actor_user_id="other")
    owner_http.table.put_item(Item=row)
    owner_http.user.user_id, owner_http.user.is_admin = "sub-other", True
    response = await owner_http.client.post(PATH, json=BODY)
    assert response.status_code == 404
    assert pending.store._read("TENANT#tenant", "EXEC#native-run")["status"] == {"S": "pending"}


@pytest.mark.parametrize("flags", [("false", "false"), ("false", "true"), ("true", "false"), (None, None), ("malformed", "malformed")])
async def test_retained_pending_stop_and_receipt_do_not_activate_runtime(owner_http, pending, monkeypatch, flags):
    from src.activity.control_service import ControlService
    from src.agentauth.bootstrap import BootstrapStore

    for flag, value in zip(("FEATURE_AGENT_CONTROL_ENABLED", "AGENT_AUTHORITY_ENABLED"), flags, strict=True):
        if value is None:
            monkeypatch.delenv(flag, raising=False)
        else:
            monkeypatch.setenv(flag, value)
    forbidden = Mock(side_effect=AssertionError("stop-only recovery must not admit or issue runtime authority"))
    for operation in ("provision_pending", "live_grant", "bind"):
        monkeypatch.setattr(BootstrapStore, operation, forbidden)
    forward = AsyncMock(side_effect=AssertionError("stop-only recovery must not forward to a worker"))
    monkeypatch.setattr(ControlService, "command", forward)
    response = await owner_http.client.post(PATH, json=BODY)
    assert response.status_code == 200, response.text
    assert response.json()["cancellation"] == pending.capture()["receipt"]
    assert (await owner_http.client.post(PATH, json=BODY)).json() == response.json()
    read = await owner_http.client.get(PATH.removesuffix("abort") + "cancellation/" + BODY["command_id"])
    assert read.status_code == 200 and read.json() == response.json()["cancellation"]
    assert (await owner_http.client.post(PATH, json={**BODY, "reason": "changed"})).status_code == 409
    forbidden.assert_not_called()
    forward.assert_not_called()


@pytest.mark.parametrize("case", ["active", "registered", "raced_bootstrap", "claimed", "github", "pause", "resume", "steer"])
async def test_disabled_live_or_unsupported_paths_stay_disabled(owner_http, pending, monkeypatch, case):
    from src.activity.control_service import ControlService

    monkeypatch.setenv("FEATURE_AGENT_CONTROL_ENABLED", "false")
    monkeypatch.setenv("AGENT_AUTHORITY_ENABLED", "false")
    forward = AsyncMock(side_effect=AssertionError("disabled live forwarding"))
    monkeypatch.setattr(ControlService, "command", forward)
    row = owner_http.table.scan()["Items"][0]
    if case == "active":
        row["status"] = "in_progress"
    elif case == "registered":
        row.update(control_address="10.1.1.1", control_port=8770, control_token="synthetic-test-control")
    elif case == "github":
        row["channel"] = "github"
    elif case == "raced_bootstrap":
        pending.store.bind(invocation_id="native-run", digest=envelope_digest(pending.envelope), pod=POD, now=datetime.now(UTC))
    elif case == "claimed":
        execution = pending.capture()["execution"]
        context = {**pending.context, "work_claim_version": 1}
        execution["gitlab_binding"] = {"S": json.dumps(context)}
        pending.store.client.put_item(TableName=pending.store.table, Item=execution)
    owner_http.table.put_item(Item=row)
    action = case if case in {"pause", "resume", "steer"} else "abort"
    body = {"command_id": BODY["command_id"], "instruction": "test instruction"} if action == "steer" else BODY
    response = await owner_http.client.post(PATH.removesuffix("abort") + action, json=body)
    assert response.status_code == 503, response.text
    assert "abort_command_id" not in pending.store._read("TENANT#tenant", "EXEC#native-run")
    forward.assert_not_called()


@pytest.mark.parametrize(
    "field,value",
    [
        ("AGENT_AUTHORITY_TABLE", None),
        ("WEBHOOK_EVENTS_TABLE", None),
        ("AGENT_AUTHORITY_TABLE", ""),
        ("WEBHOOK_EVENTS_TABLE", " "),
        ("AGENT_AUTHORITY_TABLE", "unknown-table"),
    ],
)
async def test_missing_or_unavailable_retained_storage_has_no_fallback(owner_http, pending, monkeypatch, field, value):
    monkeypatch.setenv("FEATURE_AGENT_CONTROL_ENABLED", "false")
    monkeypatch.setenv("AGENT_AUTHORITY_ENABLED", "false")
    if value is None:
        monkeypatch.delenv(field, raising=False)
    else:
        monkeypatch.setenv(field, value)
    assert (await owner_http.client.post(PATH, json=BODY)).status_code == 503
    assert pending.capture()["receipt"] is None


async def test_denied_retained_table_read_has_no_write_or_fallback(owner_http, pending, monkeypatch):
    from botocore.exceptions import ClientError

    from src.agentauth import gitlab_pending_cancellation as cancellation

    monkeypatch.setenv("FEATURE_AGENT_CONTROL_ENABLED", "false")
    monkeypatch.setenv("AGENT_AUTHORITY_ENABLED", "false")
    service = cancellation.pending_cancellation_service()
    service.store.client.get_item = Mock(side_effect=ClientError({"Error": {"Code": "AccessDeniedException", "Message": "denied"}}, "GetItem"))
    service.store.client.transact_write_items = Mock(side_effect=AssertionError("no write after denied read"))
    monkeypatch.setattr(cancellation, "pending_cancellation_service", lambda: service)
    assert (await owner_http.client.post(PATH, json=BODY)).status_code == 503
    service.store.client.transact_write_items.assert_not_called()
    assert pending.capture()["receipt"] is None


async def test_old_aborted_worker_retains_terminal_410(owner_http):
    row = owner_http.table.scan()["Items"][0]
    row["status"] = "aborted"
    owner_http.table.put_item(Item=row)
    assert (await owner_http.client.post(PATH, json=BODY)).status_code == 410


@pytest.mark.parametrize("channel,action", [("github", "abort"), ("gitlab", "pause"), ("gitlab", "resume")])
async def test_other_channels_and_actions_keep_unregistered_refusal(owner_http, channel, action):
    row = owner_http.table.scan()["Items"][0]
    row["channel"] = channel
    owner_http.table.put_item(Item=row)
    assert (await owner_http.client.post(PATH.removesuffix("abort") + action, json=BODY)).status_code == 409
