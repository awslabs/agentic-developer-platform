"""Real protected writes behind source-scoped and body-bound ingress proof."""

import json
import os
from datetime import UTC, datetime

import boto3
import httpx
import pytest
from botocore.exceptions import ClientError
from fastapi import FastAPI, HTTPException
from httpx import AsyncClient

from src.agentauth import external_roots
from src.agentauth.bootstrap import envelope_digest
from src.agentauth.chat_authority import tenant_member_user
from src.agentauth.chat_delivery import ChatDelivery, delivery_lookup_key
from src.agentauth.chat_session_mailbox import ChatSessionMailbox
from src.agentauth.external_roots import RootAdmission
from src.agentauth.model_policy import _resolve_principal
from src.orchestration import intake_wiring
from src.shared.database import get_db
from src.shared.identity.workspaces import primary_team_for_workspace
from src.shared.models.onboarding import TenantMembership
from src.shared.models.organization import Organization, Team, TeamMembership, User
from src.shared.models.vault import UserIdentity
from tests.agentauth.test_bootstrap_routes import store as store_fixture
from tests.agentauth.test_work_producer import ROLE, proof
from tests.agentauth.test_work_producer import sts as sts_fixture

store = store_fixture
sts = sts_fixture


@pytest.fixture
async def root_client(store, sts, db_session, monkeypatch):
    table = boto3.resource("dynamodb", region_name="us-east-1").create_table(
        TableName="root-context",
        BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"}, {"AttributeName": "SK", "AttributeType": "S"}],
    )
    monkeypatch.setenv("BG_INTAKE_CONTEXT_TABLE", table.name)
    monkeypatch.setattr(intake_wiring, "_context_table", table)
    db_session.add_all(
        [
            Organization(id="tenant", name="Tenant"),
            Organization(id="elsewhere", name="Elsewhere"),
            User(id="human", cognito_sub="sub-human", org_id="tenant", team_id="team", email="human@example.test"),
            User(id="other", cognito_sub="other-sub", org_id="elsewhere", team_id="team", email="other@example.test"),
            User(id="bot", cognito_sub="bot-sub", user_kind="bot", org_id="tenant", team_id="team", email="bot@example.test"),
        ]
    )
    await db_session.commit()
    db_session.add(
        UserIdentity(
            user_id="human",
            org_id="tenant",
            team_id="team",
            provider="gitlab",
            provider_user_id="https://gitlab.example#42",
            verification_method="admin_attested",
            verified_at=datetime.now(UTC),
        )
    )
    await db_session.commit()
    monkeypatch.setenv(
        "ADP_MODEL_ROOT_BINDINGS",
        json.dumps(
            [
                {"source": "chat", "producer_role": ROLE, "tenant_id": "tenant", "personas": ["developer"]},
                {
                    "source": "gitlab",
                    "producer_role": ROLE,
                    "tenant_id": "tenant",
                    "personas": ["developer"],
                    "instance": "https://gitlab.example",
                    "project_id": 7,
                    "repo": "group/repo",
                },
            ]
        ),
    )
    app = FastAPI()
    app.include_router(external_roots.router)
    app.dependency_overrides[external_roots.root_store] = lambda: store

    async def database():
        yield db_session

    app.dependency_overrides[get_db] = database
    async with AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://gateway.test") as client:
        client.gateway_app = app
        yield client


def body(source="chat", **changes):
    return (
        RootAdmission(
            source=source,
            subject="sub-human" if source == "chat" else "42",
            instance="" if source == "chat" else "https://gitlab.example",
            project_id=0 if source == "chat" else 7,
            envelope={
                "message_id": "root-a",
                "message": "Authenticated user input",
                "session_id": "session-a",
                "tenant_id": "tenant",
                "persona": "developer",
                "arrived_at": datetime.now(UTC).isoformat(),
                "correlation": {"parent_principal": "victim#1", "root_human_id": "attacker"},
            },
        ).model_dump(mode="json")
        | changes
    )


async def post(client, document, token=None):
    return await client.post(
        "/internal/v1/agent/roots/admit", json=document, headers={"X-Adp-Producer-Proof": token or proof(envelope_digest(document))}
    )


async def test_gitlab_missing_model_stops_before_activity_and_root_creation(root_client, store, monkeypatch):
    from unittest.mock import AsyncMock, Mock

    monkeypatch.setattr("src.agentauth.gitlab_execution.admit_product", AsyncMock(return_value=("human", {"issue": 1})))
    provision = Mock()
    monkeypatch.setattr(external_roots, "provision_root", provision)
    admission = AsyncMock()
    monkeypatch.setattr("src.orchestration.work_admission.admit_pending", admission)
    response = await post(root_client, body("gitlab"))
    assert response.status_code == 409
    assert response.json()["detail"]["reason"] == "class_default_unavailable"
    assert response.json()["detail"]["setup_path"] == "/settings/agent-models"
    provision.assert_not_called()
    admission.assert_not_awaited()
    assert store._read("INVOCATION#root-a", "DISPATCH") is None


@pytest.mark.parametrize("source", ["chat"])
async def test_root_is_canonical_protected_and_immutable_before_publication(root_client, store, db_session, source):
    document = body(source)
    response = await post(root_client, document)
    assert response.status_code == 200, response.text
    final = response.json()["envelope"]
    assert final["correlation"] == {"correlation_id": "root-a", "root_human_id": "human", "is_human_rooted": True}
    execution = store._read("TENANT#tenant", "EXEC#root-a")
    assert execution["envelope_digest"] == {"S": envelope_digest(final)}
    assert "parent_principal" not in execution
    grant = store.live_grant(invocation_id="root-a", tenant_id="tenant", attempt=1, now=datetime.now(UTC))
    assert {action.value for action in grant.allowed_actions} == {"monitor"}
    authority = store._read("TENANT#tenant", f"AUTHORITY#{grant.authority.reference_id}")
    assert await _resolve_principal(db_session, tenant_id="tenant", grant=grant, authority=authority) == ("human", "human")
    assert (await post(root_client, document)).json()["envelope"] == final
    changed = {**document, "envelope": {**document["envelope"], "message": "different work"}}
    assert (await post(root_client, changed)).status_code == 403


@pytest.mark.parametrize("enabled", [None, "false", "true"])
@pytest.mark.parametrize("context_access", ["unconfigured", "read-only", "writable"])
async def test_chat_input_staging_requires_explicit_enablement(root_client, store, monkeypatch, enabled, context_access):
    if enabled is None:
        monkeypatch.delenv("ADP_CHAT_DATA_ENABLED", raising=False)
    else:
        monkeypatch.setenv("ADP_CHAT_DATA_ENABLED", enabled)
    table = intake_wiring._context_table
    if context_access == "unconfigured":
        monkeypatch.delenv("BG_INTAKE_CONTEXT_TABLE")
    context_writes = []
    transact_write = store.client.transact_write_items

    def guarded_transaction(**kwargs):
        writes = [operation for operation in kwargs["TransactItems"] if any(item["TableName"] == table.name for item in operation.values())]
        context_writes.extend(writes)
        if writes and context_access == "read-only":
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "Context writes denied"}}, "TransactWriteItems")
        return transact_write(**kwargs)

    monkeypatch.setattr(store.client, "transact_write_items", guarded_transaction)
    document = body()
    response = await post(root_client, document)
    staging_enabled = enabled == "true"
    admitted = not staging_enabled or context_access == "writable"
    assert response.status_code == (200 if admitted else 403), response.text
    assert len(context_writes) == int(staging_enabled and context_access != "unconfigured")
    execution = store._read("TENANT#tenant", "EXEC#root-a")
    if admitted:
        assert store._read("INVOCATION#root-a", "DISPATCH") is not None
        assert ("chat_user_turn" in execution) == staging_enabled
        assert response.json()["envelope"].get("session_mode") == ("ephemeral" if staging_enabled else None)
        assert (await post(root_client, document)).json()["envelope"] == response.json()["envelope"]
    else:
        assert execution is None
        assert store._read("INVOCATION#root-a", "DISPATCH") is None
    retained = table.scan()["Items"]
    if staging_enabled and admitted:
        assert len(retained) == 1
        assert retained[0]["PK"] == "chat-input#root-a"
        assert retained[0]["ownerUserId"] == "human"
        assert retained[0]["tenantId"] == "tenant"
        assert retained[0]["payload"]["input"]["message"] == document["envelope"]["message"]
    else:
        assert retained == []
        assert "chat_user_turn" not in (execution or {})
        if not staging_enabled:
            assert context_writes == []


async def test_persistent_ingest_root_accepts_ordered_mailbox_turns_before_publication(root_client, monkeypatch):
    monkeypatch.setenv("ADP_CHAT_DATA_ENABLED", "true")
    mailbox = ChatSessionMailbox(intake_wiring._context_table)
    now = int(datetime.now(UTC).timestamp())
    mailbox.select_mode(session_id="session-a", owner=("tenant", "", "human"), mode="persistent", now=now)
    first = body()
    first["envelope"]["session_mode"] = "ephemeral"
    accepted = await post(root_client, first)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["envelope"]["session_mode"] == "persistent"
    second = body(envelope={**first["envelope"], "message_id": "root-b", "message": "second turn"})
    accepted_second = await post(root_client, second)
    assert accepted_second.status_code == 200, accepted_second.text
    assert (await post(root_client, first)).status_code == 200
    assert mailbox.state(session_id="session-a", owner=("tenant", "", "human"), now=now)["sequence"] == 2
    assert mailbox.table.get_item(Key={"PK": "session#session-a", "SK": "mailbox#00000001"})["Item"]["message"] == "Authenticated user input"
    assert mailbox.table.get_item(Key={"PK": "session#session-a", "SK": "mailbox#00000002"})["Item"]["message"] == "second turn"


async def test_persistent_root_carries_the_session_executor_and_drops_client_supplied_values(root_client, monkeypatch):
    """#8115: the executor rides on persistent envelopes from the session header only."""
    monkeypatch.setenv("ADP_CHAT_DATA_ENABLED", "true")
    mailbox = ChatSessionMailbox(intake_wiring._context_table)
    now = int(datetime.now(UTC).timestamp())
    mailbox.select_mode(session_id="session-a", owner=("tenant", "", "human"), mode="persistent", now=now)
    mailbox.select_executor(session_id="session-a", owner=("tenant", "", "human"), executor="claude-code", now=now)
    forged = body()
    forged["envelope"]["executor"] = "kirocrew"
    accepted = await post(root_client, forged)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["envelope"]["session_mode"] == "persistent"
    assert accepted.json()["envelope"]["executor"] == "claude-code"
    assert (await post(root_client, forged)).json()["envelope"] == accepted.json()["envelope"]
    ephemeral = body(envelope={**body()["envelope"], "message_id": "root-b", "session_id": "session-b", "executor": "claude-code"})
    plain = await post(root_client, ephemeral)
    assert plain.status_code == 200, plain.text
    assert plain.json()["envelope"]["session_mode"] == "ephemeral"
    assert "executor" not in plain.json()["envelope"]


async def test_persistent_ingest_root_cannot_append_to_another_owner_or_reuse_turn_id(root_client, store, monkeypatch):
    monkeypatch.setenv("ADP_CHAT_DATA_ENABLED", "true")
    mailbox = ChatSessionMailbox(intake_wiring._context_table)
    now = int(datetime.now(UTC).timestamp())
    mailbox.select_mode(session_id="session-a", owner=("tenant", "", "someone-else"), mode="persistent", now=now)
    assert (await post(root_client, body())).status_code == 403
    assert store._read("INVOCATION#root-a", "DISPATCH") is None
    assert mailbox.state(session_id="session-a", owner=("tenant", "", "someone-else"), now=now)["sequence"] == 0
    mailbox.select_mode(session_id="session-b", owner=("tenant", "", "human"), mode="persistent", now=now)
    accepted = body(envelope={**body()["envelope"], "session_id": "session-b", "message_id": "root-b"})
    assert (await post(root_client, accepted)).status_code == 200
    changed = body(envelope={**accepted["envelope"], "message": "different"})
    assert (await post(root_client, changed)).status_code == 403
    assert mailbox.state(session_id="session-b", owner=("tenant", "", "human"), now=now)["sequence"] == 1


async def test_persistent_ingest_recovers_mailbox_failure_after_root_registration(root_client, store, monkeypatch):
    monkeypatch.setenv("ADP_CHAT_DATA_ENABLED", "true")
    mailbox = ChatSessionMailbox(intake_wiring._context_table)
    now = int(datetime.now(UTC).timestamp())
    owner = ("tenant", "", "human")
    mailbox.select_mode(session_id="session-a", owner=owner, mode="persistent", now=now)
    write = mailbox.table.meta.client.transact_write_items
    failed = False

    def once(**kwargs):
        nonlocal failed
        if not failed:
            failed = True
            raise ClientError({"Error": {"Code": "InternalServerError", "Message": "temporary write failure"}}, "TransactWriteItems")
        return write(**kwargs)

    monkeypatch.setattr(mailbox.table.meta.client, "transact_write_items", once)
    document = body()
    first = await post(root_client, document)
    assert first.status_code == 503
    assert store._read("INVOCATION#root-a", "DISPATCH") is not None
    assert mailbox.state(session_id="session-a", owner=owner, now=now)["sequence"] == 0
    retry = await post(root_client, document)
    assert retry.status_code == 200, retry.text
    assert mailbox.state(session_id="session-a", owner=owner, now=now)["sequence"] == 1
    assert (await post(root_client, document)).status_code == 200
    assert mailbox.state(session_id="session-a", owner=owner, now=now)["sequence"] == 1


async def _add_member(db_session, user_id, tenant_id, *, revoked=False, **fields):
    db_session.add(
        TenantMembership(
            user_id=user_id,
            tenant_id=tenant_id,
            role=fields.pop("role", "org_admin"),
            is_active=fields.pop("is_active", False),
            joined_via=fields.pop("joined_via", "app_install"),
            revoked_at=datetime.now(UTC) if revoked else None,
            **fields,
        )
    )
    await db_session.commit()


async def test_chat_root_resolves_a_tenant_member_whose_own_org_differs(root_client, store, db_session):
    """Dev defect: a GitHub-login human's users.org_id is their personal org; the
    chat tenant claim is a tenant they belong to only through tenant_memberships
    (is_active False, revoked_at null). Admission must follow that membership."""
    db_session.add_all(
        [
            Organization(id="pranav", name="Personal"),
            User(id="member", cognito_sub="member-sub", org_id="pranav", team_id="team", email="member@example.test"),
        ]
    )
    await db_session.commit()
    await _add_member(db_session, "member", "pranav", is_active=True, joined_via="org_membership")
    await _add_member(db_session, "member", "tenant")
    response = await post(root_client, body(subject="member-sub"))
    assert response.status_code == 200, response.text
    assert response.json()["envelope"]["correlation"] == {"correlation_id": "root-a", "root_human_id": "member", "is_human_rooted": True}
    assert response.json()["envelope"]["tenant_id"] == "tenant"
    assert store._read("TENANT#tenant", "EXEC#root-a") is not None


@pytest.mark.parametrize("membership", ["none", "revoked", "other_tenant_only"])
async def test_chat_root_refuses_a_human_without_live_membership_in_the_bound_tenant(root_client, store, db_session, membership):
    db_session.add(User(id="member", cognito_sub="member-sub", org_id="elsewhere", team_id="team", email="member@example.test"))
    await db_session.commit()
    if membership == "revoked":
        await _add_member(db_session, "member", "tenant", revoked=True)
    elif membership == "other_tenant_only":
        await _add_member(db_session, "member", "elsewhere", is_active=True)
    response = await post(root_client, body(subject="member-sub"))
    assert response.status_code == 403
    assert store._read("INVOCATION#root-a", "DISPATCH") is None


async def test_chat_root_refuses_a_revoked_legacy_org_local_human(root_client, store, db_session):
    await _add_member(db_session, "human", "tenant", revoked=True)
    assert (await post(root_client, body())).status_code == 403
    assert store._read("INVOCATION#root-a", "DISPATCH") is None


async def test_chat_root_refuses_an_ambiguous_subject_even_when_both_are_members(root_client, store, db_session):
    # A user id equal to another member's cognito_sub must not resolve to either.
    db_session.add(User(id="sub-human", cognito_sub="shadow-sub", org_id="elsewhere", team_id="team", email="shadow@example.test"))
    await db_session.commit()
    await _add_member(db_session, "sub-human", "tenant")
    assert (await post(root_client, body())).status_code == 403
    assert store._read("INVOCATION#root-a", "DISPATCH") is None


async def test_gitlab_identity_alone_cannot_authorize_a_product_developer(root_client, store, db_session):
    # Tenant membership alone never admits a GitLab subject; the verified
    # identity link must belong to a human of the bound tenant.
    db_session.add_all(
        [
            Organization(id="pranav", name="Personal"),
            User(id="member", cognito_sub="member-sub", org_id="pranav", team_id="team", email="member@example.test"),
            UserIdentity(
                user_id="member",
                org_id="pranav",
                team_id="team",
                provider="gitlab",
                provider_user_id="https://gitlab.example#77",
                verification_method="admin_attested",
                verified_at=datetime.now(UTC),
            ),
        ]
    )
    await db_session.commit()
    await _add_member(db_session, "member", "tenant")
    assert (await post(root_client, body("gitlab", subject="77"))).status_code == 403
    assert store._read("INVOCATION#root-a", "DISPATCH") is None
    accepted = await post(root_client, body("gitlab"))
    assert accepted.status_code == 403
    assert store._read("INVOCATION#root-a", "DISPATCH") is None


@pytest.mark.parametrize("subject", ["other-sub", "bot-sub", "unknown"])
async def test_cross_tenant_bot_or_unknown_subject_never_gets_authority(root_client, store, subject):
    response = await post(root_client, body(subject=subject))
    assert response.status_code == 403
    assert store._read("INVOCATION#root-a", "DISPATCH") is None


@pytest.mark.parametrize("change", [{"subject": "alice"}, {"instance": "https://other.example"}, {"project_id": 8}])
async def test_gitlab_never_resolves_a_username_other_instance_or_other_project(root_client, store, change):
    response = await post(root_client, body("gitlab", **change))
    assert response.status_code == 403
    assert store._read("INVOCATION#root-a", "DISPATCH") is None


async def test_worker_role_cannot_use_this_ingress_surface(root_client, store, sts):
    sts["role"] = "worker"
    assert (await post(root_client, body())).status_code == 403
    assert store._read("INVOCATION#root-a", "DISPATCH") is None


@pytest.mark.parametrize(
    "changes", [{"message": None}, {"message": ""}, {"attachments": ["https://object.test/private"]}, {"attachments": ["art_a", "art_a"]}]
)
async def test_chat_root_requires_bounded_user_input_and_artifact_references(root_client, store, changes):
    document = body()
    document["envelope"].update(changes)
    assert (await post(root_client, document)).status_code == 403
    assert store._read("INVOCATION#root-a", "DISPATCH") is None


async def test_producer_proof_is_not_replayable_with_a_changed_request(root_client, store, sts):
    document = body()
    token = proof(envelope_digest(document))
    document["subject"] = "bot-sub"
    assert (await post(root_client, document, token)).status_code == 403
    assert sts["requests"] == []
    assert store._read("INVOCATION#root-a", "DISPATCH") is None


@pytest.mark.parametrize("source", ["chat"])
async def test_external_root_freezes_persona_mapping_before_publication(root_client, store, db_session, source):
    from src.agentauth.model_policy import parse_snapshot, resolve_decision
    from src.shared.models.persona_models import PersonaModelPolicySetting, PersonaModelPreference
    from tests.agentauth.test_model_policy import SONNET

    db_session.add(
        PersonaModelPolicySetting(
            compatibility_class="claude-agent-sdk",
            harness_contract_revision="0.3.283",
            enforcement_posture="report_only",
            revision=1,
            posture_revision=1,
        )
    )
    db_session.add(
        PersonaModelPreference(
            org_id="tenant",
            principal_kind="human",
            principal_source="self",
            principal_id="human",
            persona_key="developer",
            canonical_model_id=SONNET,
            requested_alias="sonnet",
            revision=1,
            updated_by="human",
            updated_by_source="self",
        )
    )
    await db_session.commit()
    response = await post(root_client, body(source))
    assert response.status_code == 200, response.text
    assert response.json()["model_policy_snapshot"]["status"] == "available"
    execution = store._read("TENANT#tenant", "EXEC#root-a")
    snapshot = parse_snapshot(execution["model_policy_snapshot"]["S"], execution["model_policy_snapshot_digest"]["S"])
    assert snapshot.principal_id == "human"
    assert resolve_decision(snapshot, invocation_id="root-a", persona="developer").resolved_model_id == SONNET


async def test_chat_cannot_bind_a_native_codex_persona_to_the_claude_harness(root_client, store, monkeypatch):
    monkeypatch.setenv(
        "ADP_MODEL_ROOT_BINDINGS",
        json.dumps([{"source": "chat", "producer_role": ROLE, "tenant_id": "tenant", "personas": ["agent-codex-reviewer"]}]),
    )
    document = body()
    document["envelope"]["persona"] = "agent-codex-reviewer"
    assert (await post(root_client, document)).status_code == 403
    assert store._read("INVOCATION#root-a", "DISPATCH") is None


async def test_chat_supervisor_admission_role_cannot_provision_root(root_client, store, sts, monkeypatch):
    bindings = json.loads(os.environ["ADP_MODEL_ROOT_BINDINGS"])
    bindings[0]["chat_supervisor_role"] = "arn:aws:iam::123456789012:role/chat-supervisor"
    monkeypatch.setenv("ADP_MODEL_ROOT_BINDINGS", json.dumps(bindings))
    sts["role"] = "chat-supervisor"
    assert (await post(root_client, body())).status_code == 403
    assert store._read("INVOCATION#root-a", "DISPATCH") is None


def test_supervisor_role_cannot_be_registered_for_non_chat_producer(monkeypatch):
    monkeypatch.setenv(
        "ADP_MODEL_ROOT_BINDINGS",
        json.dumps(
            [
                {
                    "source": "gitlab",
                    "producer_role": ROLE,
                    "tenant_id": "tenant",
                    "personas": ["developer"],
                    "chat_supervisor_role": "arn:aws:iam::123456789012:role/chat-supervisor",
                }
            ]
        ),
    )
    with pytest.raises(HTTPException) as refusal:
        external_roots.root_bindings()
    assert refusal.value.status_code == 503


def test_supervisor_role_cannot_reuse_ingress_producer_identity(monkeypatch):
    monkeypatch.setenv(
        "ADP_MODEL_ROOT_BINDINGS",
        json.dumps(
            [
                {
                    "source": "chat",
                    "producer_role": ROLE,
                    "tenant_id": "tenant",
                    "personas": ["developer"],
                    "chat_supervisor_role": ROLE,
                }
            ]
        ),
    )
    with pytest.raises(HTTPException) as refusal:
        external_roots.root_bindings()
    assert refusal.value.status_code == 503


# The intake session principal (a duplicate user row, #8011) carries its own team
# in the ingest envelope; the canonical member resolved by the root has another.
INTAKE_ROUTING = {
    "channel": "webchat",
    "org_id": "tenant",
    "team_id": "intake-team",
    "user_id": "shadow-row",
    "task_id": "task-a",
    "thread_id": "thread-a",
    "owner_principal": '["tenant","tenant","intake-team","shadow-row","webchat"]',
    "session_generation": 1_700_000_000,
}


@pytest.mark.parametrize("canonical_team", ["", "tenant-team"])
async def test_chat_root_registers_the_delivery_with_the_canonical_tenant_team(root_client, store, db_session, monkeypatch, canonical_team):
    """Dev defect (#8041): the registered delivery took ``team_id`` from the intake
    principal while admission binds the canonical human's primary team in the
    tenant (``""`` when they have none), so every invoke and finalize was refused.
    The delivery must carry the admission team; the intake routing key stays."""
    monkeypatch.setenv("ADP_CHAT_DATA_ENABLED", "true")
    if canonical_team:
        db_session.add_all(
            [
                Team(id=canonical_team, org_id="tenant", department_id="department", name="Tenant team"),
                TeamMembership(id="human-primary", org_id="tenant", user_id="human", team_id=canonical_team, is_primary=True),
            ]
        )
        await db_session.commit()
    document = body()
    document["envelope"].update(INTAKE_ROUTING)
    response = await post(root_client, document)
    assert response.status_code == 200, response.text
    delivery = ChatDelivery.model_validate_json(store._read("TENANT#tenant", "EXEC#root-a")["chat_delivery"]["S"])
    member = await tenant_member_user(db_session, "tenant", "human")
    admitted = await primary_team_for_workspace(db_session, member, "tenant")
    assert delivery.team_id == (admitted.id if admitted else "") == canonical_team
    assert delivery.team_id != INTAKE_ROUTING["team_id"]
    assert (delivery.user_id, delivery.tenant_id, delivery.session_id, delivery.run_id) == ("human", "tenant", "session-a", "root-a")
    assert delivery.owner_principal == INTAKE_ROUTING["owner_principal"]
    assert response.json()["envelope"]["owner_principal"] == INTAKE_ROUTING["owner_principal"]
    lookup = delivery_lookup_key("tenant", "session-a", "task-a")
    assert store._read(lookup["pk"]["S"], lookup["sk"]["S"])["run_id"] == {"S": "root-a"}
    assert (await post(root_client, document)).json()["envelope"] == response.json()["envelope"]


async def test_chat_root_still_refuses_a_forged_intake_routing_key(root_client, store, monkeypatch):
    monkeypatch.setenv("ADP_CHAT_DATA_ENABLED", "true")
    document = body()
    document["envelope"].update(INTAKE_ROUTING, owner_principal='["tenant","tenant","","human","webchat"]')
    assert (await post(root_client, document)).status_code == 403
    assert store._read("TENANT#tenant", "EXEC#root-a") is None


# ---------------------------------------------------------------------------
# #8011: one person, several users rows -- the launch binds the tenant member row.
# Mirrors dev: the Cognito-index canonical row (home org "pranav", member of the
# tenant only through tenant_memberships, no team there) and the tenant's own
# member row (users.org_id == tenant, primary team "tenant-team"), linked either by
# the platform's org-placement link or by a proven GitHub identity on both rows.
# ---------------------------------------------------------------------------


def _identity(user_id, org_id, provider, provider_user_id, method, team_id="team"):
    return UserIdentity(
        user_id=user_id,
        org_id=org_id,
        team_id=team_id,
        provider=provider,
        provider_user_id=provider_user_id,
        verification_method=method,
        verified_at=datetime.now(UTC),
    )


async def _seed_person_with_home_and_tenant_rows(db_session, link):
    db_session.add_all(
        [
            Organization(id="pranav", name="Personal"),
            Team(id="tenant-team", org_id="tenant", department_id="department", name="Tenant team"),
            User(id="home-row", cognito_sub="owner-sub", org_id="pranav", team_id="team-home", email="owner@example.test"),
            User(id="tenant-row", cognito_sub=None, org_id="tenant", team_id="tenant-team", email="owner@example.test"),
            TeamMembership(id="tenant-row-primary", org_id="tenant", user_id="tenant-row", team_id="tenant-team", is_primary=True),
        ]
    )
    await db_session.commit()
    await _add_member(db_session, "home-row", "pranav", is_active=True, joined_via="org_membership")
    await _add_member(db_session, "home-row", "tenant")
    await _add_member(db_session, "tenant-row", "tenant")
    if link == "org_placement":
        db_session.add(_identity("tenant-row", "tenant", "cognito", "owner-sub", "org_placement", team_id="tenant-team"))
    elif link == "github":
        db_session.add_all(
            [
                _identity("home-row", "pranav", "github", "20402445", "oauth", team_id="team-home"),
                _identity("tenant-row", "tenant", "github", "20402445", "admin_attested", team_id="tenant-team"),
            ]
        )
    await db_session.commit()


@pytest.mark.parametrize("link", ["org_placement", "github"])
async def test_chat_root_binds_the_tenant_member_row_for_a_person_with_several_rows(root_client, store, db_session, monkeypatch, caplog, link):
    """Dev defect (#8011): admission bound the Cognito-index row (home org, team "")
    so every turn was refused ``task_identity_hierarchy_unavailable``. The launch,
    the delivery, the snapshot and the owner ledger must all name the tenant member
    row, whose team the hierarchy lookup can resolve."""
    from src.agentauth.model_policy import parse_snapshot
    from src.shared.models.persona_models import PersonaModelPolicySetting

    monkeypatch.setenv("ADP_CHAT_DATA_ENABLED", "true")
    await _seed_person_with_home_and_tenant_rows(db_session, link)
    db_session.add(
        PersonaModelPolicySetting(
            compatibility_class="claude-agent-sdk",
            harness_contract_revision="0.3.283",
            enforcement_posture="report_only",
            revision=1,
            posture_revision=1,
        )
    )
    await db_session.commit()
    document = body(subject="owner-sub")
    document["envelope"].update(INTAKE_ROUTING, user_id="owner-sub", owner_principal='["tenant","tenant","intake-team","owner-sub","webchat"]')
    with caplog.at_level("INFO", logger="bedrockgateway.agentauth.external_roots"):
        response = await post(root_client, document)
    assert response.status_code == 200, response.text
    envelope = response.json()["envelope"]
    assert envelope["correlation"] == {"correlation_id": "root-a", "root_human_id": "tenant-row", "is_human_rooted": True}
    execution = store._read("TENANT#tenant", "EXEC#root-a")
    delivery = ChatDelivery.model_validate_json(execution["chat_delivery"]["S"])
    assert (delivery.user_id, delivery.team_id) == ("tenant-row", "tenant-team")
    assert delivery.owner_principal == envelope["owner_principal"] == '["tenant","tenant","intake-team","owner-sub","webchat"]'
    # The model-policy snapshot and the principal resolver see the same tenant principal.
    snapshot = parse_snapshot(execution["model_policy_snapshot"]["S"], execution["model_policy_snapshot_digest"]["S"])
    assert (snapshot.principal_kind, snapshot.principal_id) == ("human", "tenant-row")
    grant = store.live_grant(invocation_id="root-a", tenant_id="tenant", attempt=1, now=datetime.now(UTC))
    authority = store._read("TENANT#tenant", f"AUTHORITY#{grant.authority.reference_id}")
    assert await _resolve_principal(db_session, tenant_id="tenant", grant=grant, authority=authority) == ("human", "tenant-row")
    # ``admit_chat`` derives the launch from the same id and lands on the same team.
    member = await tenant_member_user(db_session, "tenant", "tenant-row")
    assert (await primary_team_for_workspace(db_session, member, "tenant")).id == "tenant-team"
    bound = [record for record in caplog.records if record.getMessage() == "Chat root bound to the tenant member row"]
    assert [(record.tenant_id, record.subject, record.member_id) for record in bound] == [("tenant", "owner-sub", "tenant-row")]


async def test_chat_root_keeps_the_login_row_when_no_identity_links_the_tenant_row(root_client, store, db_session, monkeypatch):
    """Without proof that the tenant-local row is the same person, nothing is fused:
    the login row that holds live membership is bound, exactly as before #8011, and
    the hierarchy refusal downstream names the missing team instead of guessing."""
    monkeypatch.setenv("ADP_CHAT_DATA_ENABLED", "true")
    await _seed_person_with_home_and_tenant_rows(db_session, link=None)
    document = body(subject="owner-sub")
    document["envelope"].update(INTAKE_ROUTING, user_id="owner-sub", owner_principal='["tenant","tenant","intake-team","owner-sub","webchat"]')
    response = await post(root_client, document)
    assert response.status_code == 200, response.text
    assert response.json()["envelope"]["correlation"]["root_human_id"] == "home-row"
    delivery = ChatDelivery.model_validate_json(store._read("TENANT#tenant", "EXEC#root-a")["chat_delivery"]["S"])
    assert (delivery.user_id, delivery.team_id) == ("home-row", "")


async def test_chat_root_refuses_an_unproven_link_to_the_tenant_row(root_client, store, db_session):
    """A self-asserted GitHub claim on the tenant row is not evidence the rows are one
    person; binding the tenant row on its strength would let a claim pick a principal."""
    await _seed_person_with_home_and_tenant_rows(db_session, link=None)
    db_session.add_all(
        [
            _identity("home-row", "pranav", "github", "20402445", "oauth", team_id="team-home"),
            _identity("tenant-row", "tenant", "github", "20402445", "self_asserted", team_id="tenant-team"),
        ]
    )
    await db_session.commit()
    response = await post(root_client, body(subject="owner-sub"))
    assert response.status_code == 200, response.text
    assert response.json()["envelope"]["correlation"]["root_human_id"] == "home-row"


@pytest.mark.parametrize(
    ("subject", "reason"),
    [("visitor-sub", "chat_principal_not_tenant_member"), ("nobody-sub", "chat_principal_unknown")],
)
async def test_chat_root_names_why_a_person_cannot_be_bound_in_the_tenant(root_client, store, db_session, caplog, subject, reason):
    db_session.add(User(id="visitor", cognito_sub="visitor-sub", org_id="elsewhere", team_id="team", email="visitor@example.test"))
    await db_session.commit()
    await _add_member(db_session, "visitor", "elsewhere", is_active=True)
    with caplog.at_level("WARNING", logger="bedrockgateway.agentauth.external_roots"):
        response = await post(root_client, body(subject=subject))
    assert response.status_code == 403
    assert response.json()["detail"] == reason
    assert store._read("INVOCATION#root-a", "DISPATCH") is None
    refused = [record for record in caplog.records if record.getMessage() == "Chat root principal refused"]
    assert [(record.tenant_id, record.subject, record.reason) for record in refused] == [("tenant", subject, reason)]


async def test_chat_root_refuses_two_linked_member_rows_in_the_same_tenant(root_client, store, db_session):
    """Two org-local rows for one person in one tenant are a duplicate to merge, not a
    choice admission makes silently (#8011 merge is the operator's step). A GitHub
    id links once per org, so the second row is reached through the placement link."""
    await _seed_person_with_home_and_tenant_rows(db_session, link="github")
    db_session.add_all(
        [
            User(id="tenant-row-2", cognito_sub=None, org_id="tenant", team_id="team", email="owner@example.test"),
            _identity("tenant-row-2", "tenant", "cognito", "owner-sub", "org_placement"),
        ]
    )
    await db_session.commit()
    await _add_member(db_session, "tenant-row-2", "tenant")
    response = await post(root_client, body(subject="owner-sub"))
    assert response.status_code == 403
    assert response.json()["detail"] == "chat_principal_ambiguous"


async def test_chat_root_still_resolves_a_single_row_human_by_their_own_users_id(root_client, store, db_session):
    """A subject that is already a users.id (legacy intake) of a tenant-local human
    keeps resolving to that row; single-row humans are unchanged by #8011."""
    response = await post(root_client, body(subject="human"))
    assert response.status_code == 200, response.text
    assert response.json()["envelope"]["correlation"]["root_human_id"] == "human"
