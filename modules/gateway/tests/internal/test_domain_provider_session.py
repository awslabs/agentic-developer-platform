"""Paid session authority refuses target drift and revocation across STS I/O."""

import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from harness_jobs.identity import OperationRequest, encode_payload, payload_digest

from src.agentauth.execution import ExecutionRecord, ExecutionStateError, ExecutionStatus, evaluate_execution_state
from src.auth.vault_delivery import DeliveryRefusedError
from src.internal import domain_provider_session as broker
from src.internal.sts_assume_service import AssumeRoleResult

ROLE = "arn:aws:iam::123456789012:role/provider"
ARN = "arn:aws:sts::123456789012:assumed-role/provider/session"
ROLE_ID = "AROA" + "A" * 17 + ":session"


def result(**changes):
    fields = dict(
        access_key_id="key",
        secret_access_key="secret",
        session_token="token",
        expiration=(datetime.now(UTC) + timedelta(seconds=899)).isoformat(),
        region="us-east-1",
        profile_name="ignored",
        assumed_role_arn=ARN,
        assumed_role_id=ROLE_ID,
    )
    fields.update(changes)
    return AssumeRoleResult(**fields)


@pytest.mark.parametrize(
    "change",
    [
        {"assumed_role_arn": "arn:aws:sts::000000000000:assumed-role/provider/session"},
        {"assumed_role_id": "AROA" + "A" * 17 + ":another"},
        {"assumed_role_id": "AIDA" + "A" * 17 + ":session"},
        lambda: {"expiration": (datetime.now(UTC) + timedelta(seconds=1000)).isoformat()},
        lambda: {"expiration": datetime.now(UTC).replace(tzinfo=None).isoformat()},
        {"session_token": ""},
    ],
)
def test_sdk_response_identity_and_expiry_refuse(change):
    # Calculate time-sensitive refusals at execution, not collection: a slow CI
    # shard must not age the oversized session into a valid 900-second grant.
    change = change() if callable(change) else change
    with pytest.raises(HTTPException):
        broker.verify_session(result(**change), ROLE, datetime.now(UTC) + timedelta(hours=1), issued_at=datetime.now(UTC))


def test_sdk_response_identity_and_expiry_valid():
    issued = datetime.now(UTC)
    assert broker.verify_session(result(), ROLE, issued + timedelta(hours=1), issued_at=issued) > issued


@pytest.fixture
def context(monkeypatch):
    future = datetime.now(UTC) + timedelta(hours=1)
    operation = dict(
        requester="human",
        plan_digest="digest",
        approval_id="approval",
        approval_expires_at=future,
        job_id="job",
        workspace_id="workspace",
        request_payload=encode_payload(OperationRequest("provision", "operation", {"lifecycle_phase": "prepare-infrastructure"})),
    )
    lease = dict(
        operation_id="operation",
        org_id="domain",
        workspace_id="workspace",
        holder="run#1",
        attempt_id="run#1",
        fence_token=1,
        runtime_deadline=future,
    )
    binding = SimpleNamespace(org_id="domain", adp_org_id="tenant")
    record = ExecutionRecord("run", "tenant", 1, ExecutionStatus.ACTIVE, 1, 1, workload_binding="pod")
    state = (binding, "run#1", record, SimpleNamespace(expires_at=future), operation, lease)
    credential = SimpleNamespace(
        id="credential", user_id="canonical-human", org_id="tenant", credential_type="aws_role", secret_arn="secret-arn", scopes={}
    )
    user = SimpleNamespace(id="canonical-human", org_id="tenant", user_kind="human", is_shadow=False)
    changed = SimpleNamespace(after=None, calls=0, sts=0)

    async def current(request, operation_id):
        assert operation_id == "operation"
        return state

    async def deliver(db, sm, **kw):
        assert kw["credential_id"] == "credential" and kw["recipient"] == "run#1"
        await kw["refresh_executor"]()
        if changed.sts and changed.after == "delegation":
            raise DeliveryRefusedError("revoked")
        return credential, SimpleNamespace(reveal=lambda: "{}")

    @asynccontextmanager
    async def operation_session(selected):
        assert selected is binding
        yield "operation-db"

    async def resolve(db, *, subject, adp_org_id):
        assert subject == "human" and adp_org_id == "tenant"
        return {
            "subject": subject,
            "adp_org_id": adp_org_id,
            "principal_type": "human",
            "active": True,
            "enabled": True,
            "membership_id": "membership",
        }

    async def noop(*args, **kwargs):
        pass

    async def membership(*args):
        return None if changed.sts and changed.after == "membership" else user

    def sts(**kwargs):
        assert kwargs["user_id"] == "canonical-human" and kwargs["role_arn"] == ROLE
        assert kwargs["external_id"] == "server-owned" and kwargs["session_duration_seconds"] == 900
        changed.sts += 1
        if changed.after == "requester":
            operation["requester"] = "other"
        elif changed.after == "lease":
            lease["fence_token"] += 1
        elif changed.after == "owner":
            user.id = "other"
        return result()

    monkeypatch.setattr(broker, "current", current)
    monkeypatch.setattr(broker, "sealed_target", lambda operation, region: (("credential", "aws", "label"), "123456789012"))
    monkeypatch.setattr(broker, "deliver_credential", deliver)
    monkeypatch.setattr(broker, "operation_session", operation_session)
    monkeypatch.setattr(broker, "current_human_identity", resolve)
    monkeypatch.setattr(broker, "verified_connection_evidence", lambda credential: ("attempt", "version", "binding", future))
    monkeypatch.setattr(broker, "connection_material", lambda *args: (ROLE, "server-owned", "123456789012"))
    monkeypatch.setattr(broker, "assume_role", sts)
    monkeypatch.setattr("src.internal.credential_routes._write_audit", noop)
    return SimpleNamespace(
        state=state,
        changed=changed,
        db=SimpleNamespace(refresh=noop, commit=noop, scalar=membership),
        sm=SimpleNamespace(current_version_id=lambda arn: "version"),
        body=SimpleNamespace(operation_id="operation", region="us-east-1"),
    )


async def test_current_paid_session_is_short_lived_and_excludes_raw_connection(context):
    value = await broker.provider_session(None, context.body, context.db, context.sm)
    assert value["role_arn"] == ROLE and value["assumed_role_id"] == ROLE_ID
    assert "external_id" not in value and "user_id" not in value


@pytest.mark.parametrize(
    "change",
    [
        None,
        "run",
        "owner",
        "revision",
        "consent",
        "account",
        "role",
        "version",
        "membership",
        "personal",
        "secret_account",
        "secret_role",
        "secret_version",
        "secret_corrupt",
        "secret_rotation",
        "secret_unavailable",
        "secret_external_id",
    ],
)
async def test_product_preflight_requires_current_run_membership_and_connection(monkeypatch, change):
    from src.auth import product_aws_authority
    from src.products import work_scope

    request = OperationRequest("provision", "fixture", {"product_run_id": "run-a"})
    operation = {"request_payload": encode_payload(request), "requester": "subject"}
    binding = SimpleNamespace(adp_org_id="tenant")
    user = SimpleNamespace(id="owner", user_kind="human", is_shadow=False)
    run = SimpleNamespace(tenant_id="tenant", owner_user_id="owner", product_id="product-a", project_id="project-a", relationship_revision=1)
    credential = SimpleNamespace(
        id="credential",
        user_id=None,
        expires_at=None,
        aws_external_id="external-id",
        product_id="product-a",
        agent_consent=True,
        scopes={"role_arn": ROLE, "account_id": "123456789012"},
        secret_arn="arn",
    )
    identity = dict(
        subject="subject",
        adp_org_id="tenant",
        principal_type="human",
        active=True,
        enabled=True,
        membership_id="membership",
    )
    if change == "run":
        run = None
    elif change == "owner":
        run.owner_user_id = "other"
    elif change == "revision":
        run.relationship_revision = 2
    elif change == "consent":
        credential.agent_consent = False
    elif change == "account":
        credential.scopes["account_id"] = "000000000000"
    elif change == "role":
        credential.scopes["role_arn"] = "arn:aws:iam::000000000000:role/other"
    elif change == "membership":
        identity["active"] = False
    elif change == "personal":
        credential.user_id = "owner"

    async def member(*args, **kwargs):
        return user

    async def get(model, key, **kwargs):
        assert key == ("tenant", "run-a")
        return run

    async def project(*args, **kwargs):
        assert kwargs == {"org_id": "tenant", "product_id": "product-a", "project_id": "project-a"}

    async def connection(*args, **kwargs):
        assert kwargs == dict(credential_id="credential", product_id="product-a", org_id="tenant", user_id="owner")
        return credential

    async def current_identity(*args, **kwargs):
        return identity

    monkeypatch.setattr(broker, "current_human_identity", current_identity)
    evidence_at = datetime.now(UTC)
    monkeypatch.setattr(broker, "verified_connection_evidence", lambda row: ("attempt", "version", "binding", evidence_at))
    monkeypatch.setattr("src.auth.aws_connection_authority.validate_customer_role", lambda role: None)
    monkeypatch.setattr(product_aws_authority, "connection_for_product", connection)
    monkeypatch.setattr(product_aws_authority, "current_project", project)

    async def scope(*args, **kwargs):
        return SimpleNamespace(relationship_revision=1)

    monkeypatch.setattr(work_scope, "resolve_project", scope)
    database = SimpleNamespace(scalar=member, get=get)
    versions = 0

    def current_version(arn):
        nonlocal versions
        versions += 1
        return "old" if change == "version" or change == "secret_rotation" and versions > 1 else "version"

    def secret_at_version(arn, version):
        if change == "secret_unavailable":
            raise RuntimeError("provider secret error must be redacted")
        if change == "secret_corrupt":
            return "not-json", version
        return json.dumps(
            {
                "role_arn": "arn:aws:iam::000000000000:role/other" if change == "secret_role" else ROLE,
                "account_id": "000000000000" if change == "secret_account" else "123456789012",
                "external_id": "other-id" if change == "secret_external_id" else "external-id",
            }
        ), "old" if change == "secret_version" else version

    secret_store = SimpleNamespace(current_version_id=current_version, get_secret_at_version=secret_at_version)
    if change:
        with pytest.raises(HTTPException) as refusal:
            await broker.product_preflight(database, secret_store, binding, operation, "credential", "123456789012")
        assert refusal.value.status_code == 403
        if change.startswith("secret_"):
            assert refusal.value.detail == broker.REFUSED
    else:
        assert await broker.product_preflight(database, secret_store, binding, operation, "credential", "123456789012") == dict(
            product_id="product-a", project_id="project-a", product_run_id="run-a", role_arn=ROLE
        )


async def test_product_preflight_reports_only_authority_it_can_verify(monkeypatch, context):
    from src.internal import domain_registered_target

    async def product(*args, **kwargs):
        return dict(product_id="product-a", project_id="project-a", product_run_id="run-a", role_arn=ROLE)

    async def target(*args, **kwargs):
        return dict(
            schema_version=1,
            name="fixture",
            cluster_name="fixture",
            aws_account_id="123456789012",
            region="us-east-1",
            cluster_arn="arn:aws:eks:us-east-1:123456789012:cluster/fixture",
            endpoint="https://fixture.example.invalid",
            namespace="models",
            namespace_uid="namespace-uid",
            cluster_created_at="creation-time",
            product_id="product-a",
            project_id="project-a",
            credential_reference_id="credential",
            role_arn=ROLE,
        )

    request = OperationRequest(
        "provision",
        "fixture",
        {
            "product_run_id": "run-a",
            "credential_id": "credential",
            "credential_service": "aws",
            "credential_label": "label",
            "provider": "aws",
            "provider_account_id": "123456789012",
        },
    )
    context.state[4]["request_payload"] = encode_payload(request)
    context.state[4]["plan_digest"] = payload_digest(request)
    monkeypatch.setattr(broker, "product_preflight", product)
    monkeypatch.setattr(domain_registered_target, "registered_target", target)
    value = await broker.provider_session(None, context.body, context.db, context.sm, preflight_only=True)
    assert value["version"] == 2
    assert value["admits_work"] is False
    assert value["checks"] == {"product_worker_delivery": False, "consent": True}
    assert "binding_digest" in value and "profile_digest" not in value
    assert value["registered_target"] == await target()
    assert value["adp_org_id"] == "tenant"
    assert context.changed.sts == 0


async def test_registered_target_discovery_requires_current_product_authority(monkeypatch, context):
    from src.internal import domain_registered_target

    request = OperationRequest(
        "provision",
        "fixture",
        {
            "product_run_id": "run-a",
            "credential_id": "credential",
            "credential_service": "aws",
            "credential_label": "label",
            "provider": "aws",
            "provider_account_id": "123456789012",
        },
    )
    context.state[4]["request_payload"] = encode_payload(request)
    context.state[4]["plan_digest"] = payload_digest(request)
    context.body.region = None

    async def product(*args, **kwargs):
        return dict(product_id="product-a", project_id="project-a", product_run_id="run-a", role_arn=ROLE)

    async def target(*args, **kwargs):
        assert kwargs["region"] is None
        return dict.fromkeys(domain_registered_target.FIELDS, "fixture") | {"product_id": "product-a", "project_id": "project-a", "role_arn": ROLE}

    monkeypatch.setattr(broker, "product_preflight", product)
    monkeypatch.setattr(domain_registered_target, "registered_target", target)
    response = await broker.provider_session(None, context.body, context.db, context.sm, preflight_only=True)
    assert response["admits_work"] is False
    assert response["registered_target"]["role_arn"] == ROLE
    assert context.changed.sts == 0
    with pytest.raises(HTTPException):
        await broker.provider_session(None, context.body, context.db, context.sm)
    assert context.changed.sts == 0


@pytest.mark.parametrize("change", [None, "requester", "consent", "secret_account", "secret_version", "entry", "product_role"])
async def test_registered_product_session_is_bound_to_current_run_and_target(monkeypatch, context, change):
    from src.auth import aws_connection_authority
    from src.internal import domain_registered_target
    from src.products.models import ProjectRun
    from src.shared.models.vault import UserCredential

    request = OperationRequest(
        "provision",
        "fixture",
        {
            "product_run_id": "run-a",
            "credential_id": "credential",
            "credential_service": "aws",
            "credential_label": "product",
            "provider": "aws",
            "provider_account_id": "123456789012",
        },
    )
    context.state[4]["request_payload"] = encode_payload(request)
    context.state[4]["plan_digest"] = payload_digest(request)
    context.changed.after = change if change == "requester" else None
    target = {
        "schema_version": 1,
        "name": "fixture",
        "cluster_name": "fixture",
        "aws_account_id": "123456789012",
        "region": "us-east-1",
        "cluster_arn": "arn:aws:eks:us-east-1:123456789012:cluster/fixture",
        "endpoint": "https://fixture.example.invalid",
        "namespace": "models",
        "namespace_uid": "namespace-uid",
        "cluster_created_at": "creation-time",
        "product_id": "product-a",
        "project_id": "project-a",
        "credential_reference_id": "credential",
        "role_arn": ROLE,
    }
    product = {"product_id": "product-a", "project_id": "project-a", "product_run_id": "run-a", "role_arn": ROLE}
    if change == "product_role":
        product["role_arn"] = "arn:aws:iam::123456789012:role/replaced-product-connection"
    connection = SimpleNamespace(
        id="credential",
        user_id=None,
        org_id="tenant",
        product_id="product-a",
        agent_consent=True,
        scopes={"role_arn": ROLE, "account_id": "123456789012"},
        secret_arn="secret-arn",
        aws_external_id="server-owned",
    )

    async def current_product(*args):
        if connection.agent_consent is not True:
            raise HTTPException(403, broker.REFUSED)
        return product

    async def registered(*args, **kwargs):
        assert kwargs == {"account": "123456789012", "credential_id": "credential", "region": "us-east-1"}
        return target

    async def get(model, key, **kwargs):
        if model is ProjectRun:
            assert key == ("tenant", "run-a")
            return SimpleNamespace(owner_user_id="canonical-human")
        assert model is UserCredential and key == "credential"
        return connection

    def material(arn, version):
        assert (arn, version) == ("secret-arn", "version")
        return json.dumps(
            {
                "role_arn": ROLE,
                "account_id": "000000000000" if change == "secret_account" else "123456789012",
                "external_id": "server-owned",
            }
        ), "old" if change == "secret_version" else version

    monkeypatch.setattr(broker, "product_preflight", current_product)
    monkeypatch.setattr(domain_registered_target, "registered_target", registered)
    monkeypatch.setattr(aws_connection_authority, "validate_customer_role", lambda role: None)
    monkeypatch.setattr(broker, "connection_material", aws_connection_authority.connection_material)
    if change == "consent":
        original_assume = broker.assume_role

        def revoke_during_assume(**kwargs):
            answer = original_assume(**kwargs)
            connection.agent_consent = False
            return answer

        monkeypatch.setattr(broker, "assume_role", revoke_during_assume)
    context.db.get = get
    context.sm.get_secret_at_version = material
    if change == "entry":
        context.body.access_entry_arn = "arn:aws:eks:us-east-1:123456789012:access-entry/fixture/other"
    if change is not None:
        with pytest.raises(HTTPException) as refusal:
            await broker.provider_session(None, context.body, context.db, context.sm)
        assert refusal.value.status_code == 403
        assert context.changed.sts == (1 if change in {"requester", "consent"} else 0)
        return
    answer = await broker.provider_session(None, context.body, context.db, context.sm)
    assert (answer["role_arn"], answer["account_id"], answer["assumed_role_id"]) == (ROLE, "123456789012", ROLE_ID)
    assert answer["operation_id"] == "operation" and answer["access_entry_arn"] is None
    assert "external_id" not in answer and "user_id" not in answer
    assert context.changed.sts == 1


async def test_legacy_provider_session_requires_explicit_region(context):
    context.body.region = None
    with pytest.raises(HTTPException) as refusal:
        await broker.provider_session(None, context.body, context.db, context.sm, preflight_only=True)
    assert refusal.value.status_code == 403
    assert context.changed.sts == 0


@pytest.mark.parametrize("mutation", ["requester", "lease", "owner", "delegation", "membership"])
async def test_revocation_during_sts_does_not_release_session(context, mutation):
    context.changed.after = mutation
    with pytest.raises((HTTPException, DeliveryRefusedError)):
        await broker.provider_session(None, context.body, context.db, context.sm)
    assert context.changed.sts == 1


async def test_sts_minimum_never_extends_authority(context):
    context.state[4]["approval_expires_at"] = datetime.now(UTC) + timedelta(seconds=899)
    with pytest.raises(HTTPException):
        await broker.provider_session(None, context.body, context.db, context.sm)
    assert context.changed.sts == 0


def test_target_comes_from_sealed_request(monkeypatch):
    lifecycle = dict(mode="existing-account-managed", target_account_id="123456789012", region="us-east-1")
    parameters = {"lifecycle_request": json.dumps(lifecycle)}
    identity = SimpleNamespace(
        admitted_credential_reference=lambda *args: ("credential", "aws", "label"),
        admitted_credential_target=lambda *args: ("aws", "123456789012"),
        decode_payload=lambda *args: SimpleNamespace(parameters=parameters),
    )
    monkeypatch.setattr(broker, "harness", lambda name: identity)
    operation = {"request_payload": "sealed", "plan_digest": "digest"}
    assert broker.sealed_target(operation, "us-east-1")[1] == "123456789012"
    with pytest.raises(HTTPException):
        broker.sealed_target(operation, "eu-west-1")
    for mutation in ("new-account-managed", "shared"):
        if mutation == "shared":
            parameters["shared_membership"] = "membership"
        else:
            lifecycle["mode"] = mutation
            parameters["lifecycle_request"] = json.dumps(lifecycle)
        with pytest.raises(HTTPException):
            broker.sealed_target(operation, "us-east-1")


async def test_preflight_checks_current_connection_without_sts(context):
    answer = await broker.provider_session(None, context.body, context.db, context.sm, preflight_only=True)
    assert answer["admits_work"] is True and answer["operation_id"] == "operation" and context.changed.sts == 0


@pytest.mark.parametrize("preflight_only", [True, False])
@pytest.mark.parametrize("change", ["rotation", "expired-overlap", "superseded-attempt", "cancelled", "rebound-pod"])
async def test_inflight_provider_check_honors_authenticated_credential_overlap(context, monkeypatch, preflight_only, change):
    original = context.state[2]
    calls = 0

    async def current(request, operation_id):
        nonlocal calls
        calls += 1
        record = original
        if calls > 1:
            record = replace(original, current_credential_epoch=2, epoch_overlap_expires_at=datetime.now(UTC) + timedelta(seconds=30))
            if change == "expired-overlap":
                record = replace(record, epoch_overlap_expires_at=datetime.now(UTC) - timedelta(seconds=1))
            elif change == "superseded-attempt":
                record = replace(record, current_attempt=2)
            elif change == "cancelled":
                record = replace(record, status=ExecutionStatus.CANCELLED)
            elif change == "rebound-pod":
                record = replace(record, workload_binding="another-pod")
        # Every refresh reauthenticates the same in-flight request credential.
        # Rotation overlap is allowed by the shared authority; expiry, revocation,
        # attempt supersession and workload drift still fail before comparison.
        try:
            evaluate_execution_state(
                record=record,
                invocation_id="run",
                attempt=1,
                tenant_id="tenant",
                credential_epoch=1,
                now=datetime.now(UTC),
                presented_workload_binding="pod",
            )
        except ExecutionStateError as error:
            raise HTTPException(403, "credential refused") from error
        return (*context.state[:2], record, *context.state[3:])

    monkeypatch.setattr(broker, "current", current)
    if change != "rotation":
        with pytest.raises(HTTPException):
            await broker.provider_session(None, context.body, context.db, context.sm, preflight_only=preflight_only)
    else:
        answer = await broker.provider_session(None, context.body, context.db, context.sm, preflight_only=preflight_only)
        assert answer["operation_id"] == "operation"
        assert context.changed.sts == (0 if preflight_only else 1)
    assert calls > 1


def test_maintained_sts_preserves_sdk_identity_and_applies_narrow_policy(monkeypatch):
    import boto3
    from botocore.stub import Stubber

    from src.internal import sts_assume_service

    client = boto3.client("sts", region_name="us-east-1", aws_access_key_id="key", aws_secret_access_key="secret")
    policy = '{"Version":"2012-10-17","Statement":[]}'
    params = dict(
        RoleArn=ROLE,
        RoleSessionName="adp-superplane-operation-operatio",
        DurationSeconds=900,
        ExternalId="external",
        Policy=policy,
        Tags=[
            {"Key": "adp:user_id", "Value": "human"},
            {"Key": "adp:agent_id", "Value": "superplane-operation"},
            {"Key": "adp:task_id", "Value": "operation"},
            {"Key": "adp:persona", "Value": "superplane-operation"},
        ],
    )
    with Stubber(client) as stubber:
        stubber.add_response(
            "assume_role",
            {
                "Credentials": {
                    "AccessKeyId": "ASIA" + "A" * 16,
                    "SecretAccessKey": "s" * 40,
                    "SessionToken": "token",
                    "Expiration": datetime.now(UTC) + timedelta(seconds=900),
                },
                "AssumedRoleUser": {"Arn": ARN, "AssumedRoleId": ROLE_ID},
            },
            params,
        )
        monkeypatch.setattr(sts_assume_service.boto3, "client", lambda *args, **kw: client)
        answer = sts_assume_service.assume_role(
            role_arn=ROLE,
            external_id="external",
            session_duration_seconds=900,
            default_region="us-east-1",
            user_id="human",
            agent_id="superplane-operation",
            task_id="operation",
            label="label",
            session_policy=policy,
        )
    assert answer.assumed_role_arn == ARN and answer.assumed_role_id == ROLE_ID


async def test_preflight_does_not_mint_or_require_full_sts_minimum(context):
    context.state[4]["approval_expires_at"] = datetime.now(UTC) + timedelta(seconds=600)
    answer = await broker.provider_session(None, context.body, context.db, context.sm, preflight_only=True)
    assert answer["admits_work"] is True
    assert datetime.fromisoformat(answer["authority_expires_at"]) == context.state[4]["approval_expires_at"]
    assert context.changed.sts == 0
    with pytest.raises(HTTPException):
        await broker.provider_session(None, context.body, context.db, context.sm)
    assert context.changed.sts == 0
