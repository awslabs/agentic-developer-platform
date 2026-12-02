"""Controlled connector cell scenarios use the gateway routes without a deployment."""

import hashlib
import json
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import Request
from sqlalchemy import delete, select

from modules.gateway.tests import conftest as gateway_test_environment
from src.auth.dependencies import get_current_user
from src.internal import connector_context_routes
from src.internal.auth_deps import verify_internal_or_irsa
from src.products.models import ConnectorCell, ConnectorCollectionGrant, ConnectorEvidenceDependency, ConnectorModuleAdmission, ConnectorOperationContext, ConnectorPolicyRealm, ProductOperation, ProductSourceBinding
from src.shared.models.organization import Organization, Team, TeamMembership, User
from src.shared.models.vault import CredentialServiceDelegation, UserCredential
from tests.migrations.conftest_postgres import pg_server as pg_server
from tests.migrations.conftest_postgres import pg_url as pg_url

pytest_plugins = (gateway_test_environment.__name__,)

CONTEXTS = "/internal/v1/connector-contexts"
PRODUCT = {"name": "Example Connector Profile", "purpose": "Collect registered evidence", "intended_users": ["Maintainers"], "starting_point": "idea", "project": {"mode": "create"}}
PRIVATE_DESCRIPTOR = {
    "version": 1,
    "audience_expression": "current:owner",
    "policies": [
        {"ref": "source-private", "revision": 1, "visibility": "private", "audience_expression": "current:owner"},
        {"ref": "evidence-private", "revision": 1, "visibility": "private", "audience_expression": "current:owner"},
        {"ref": "ci-private", "revision": 1, "visibility": "private", "audience_expression": "current:ci-owner"},
        {"ref": "cost-private", "revision": 1, "visibility": "private", "audience_expression": "current:billing-owner"},
    ],
}
SHARED_DESCRIPTOR = {
    "version": 1,
    "audience_expression": "current:team-readers",
    "policies": [
        {"ref": "team-source", "revision": 1, "visibility": "shared", "audience_expression": "current:team-readers"},
        {"ref": "team-evidence", "revision": 1, "visibility": "shared", "audience_expression": "current:team-readers"},
        {"ref": "ci-personal", "revision": 1, "visibility": "private", "audience_expression": "current:ci-owner"},
    ],
}


@pytest.fixture
async def connector_authority(test_client, db_session, app, valid_token_context, monkeypatch):
    monkeypatch.setenv("BG_PRODUCT_PROFILE_ENABLED", "true")
    monkeypatch.setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DEVLAKE_COLLECTION_ENABLED", "true")
    primary = valid_token_context
    second_tenant = primary.model_copy(update={"org_id": "tenant-scenario-other", "user_id": "owner-scenario-other", "team_id": "team-scenario-other"})
    for owner in (primary, second_tenant):
        db_session.add(Organization(id=owner.org_id, name=f"Synthetic {owner.org_id}"))
        db_session.add(User(id=owner.user_id, org_id=owner.org_id, team_id=owner.team_id, email=f"{owner.user_id}@example.test", user_kind="human"))
        db_session.add(Team(id=owner.team_id, org_id=owner.org_id, department_id="fixture-department", name=owner.team_id))
        db_session.add(TeamMembership(user_id=owner.user_id, org_id=owner.org_id, team_id=owner.team_id, is_primary=True))
    await db_session.commit()

    async def register(owner, suffix, *, shared=False):
        app.dependency_overrides[get_current_user] = lambda: owner
        created = await test_client.post("/v1/products", json={**PRODUCT, "name": f"Example Connector {suffix}"}, headers={"Idempotency-Key": f"connector-scenario-product-{suffix}"})
        assert created.status_code == 201, created.text
        product_id, project_id = created.json()["product_id"], created.json()["project_id"]
        credential = UserCredential(org_id=owner.org_id, user_id=None if shared else owner.user_id, team_id=owner.team_id if shared else None, service="document", credential_type="api_key", label=f"synthetic-scenario-{suffix}", secret_arn="synthetic-test-ref")
        db_session.add(credential)
        await db_session.flush()
        clock = datetime.now(UTC)
        binding = ProductSourceBinding(
            tenant_id=owner.org_id, project_id=project_id, credential_id=credential.id, kind="document", provider="document",
            namespace="team" if shared else "private", native_id=f"document-{suffix}", desired={}, status="healthy",
            observed={"observed_at": clock.isoformat(), "stale_after": (clock + timedelta(minutes=20)).isoformat(), "source_revision": "revision-one"},
        )
        db_session.add(binding)
        descriptor = SHARED_DESCRIPTOR if shared else PRIVATE_DESCRIPTOR
        realm = ConnectorPolicyRealm(
            tenant_id=owner.org_id, project_id=project_id, id=f"realm-{suffix}", revision=1,
            descriptor_digest=hashlib.sha256(json.dumps(descriptor, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            descriptor=descriptor, source_policy_ref="team-source" if shared else "source-private", evidence_policy_ref="team-evidence" if shared else "evidence-private",
        )
        db_session.add(realm)
        await db_session.flush()
        cell = ConnectorCell(
            tenant_id=owner.org_id, project_id=project_id, id=f"cell-{suffix}", realm_id=realm.id, realm_revision=1,
            database_ref=f"db-{suffix}", role_ref=f"role-{suffix}", object_prefix=f"{'shared' if shared else 'private'}-{suffix}/",
            workload_id=f"registered-worker-{suffix}", audience="shared" if shared else "private",
        )
        db_session.add(cell)
        await db_session.commit()
        selected = await test_client.post(
            f"/v1/products/{product_id}/projects/{project_id}/collection-grants",
            json={"binding_id": binding.id, "binding_revision": 1, "binding_generation": 1, "cell_id": cell.id, "consumer": cell.workload_id, "purpose": "collection"},
            headers={"Idempotency-Key": f"connector-scenario-grant-{suffix}", "If-Profile-Revision": "1"},
        )
        assert selected.status_code == 201, selected.text
        source = {"tenant_id": owner.org_id, "project_id": project_id, "source_connection_id": credential.id, "record_type": "document", "record_id": f"document-{suffix}", "record_revision": "revision-one"}
        grant = await db_session.get(ConnectorCollectionGrant, (owner.org_id, selected.json()["id"]))
        assert grant.source_selections == [source]
        delegation = CredentialServiceDelegation(
            tenant_id=owner.org_id, credential_id=credential.id, service_id=cell.workload_id, product_id=product_id,
            project_id=project_id, created_by=owner.user_id, operations=["product:read", "source:read"], sources=[source],
            capabilities=[], visibility="restricted", operation_id=f"run-{suffix}", attempt_id=f"attempt-{suffix}",
            lease_fence=2, binding_generation=1, expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
        db_session.add(delegation)
        await db_session.commit()
        worker = owner.model_copy(update={
            "user_id": f"iam-agent:{cell.workload_id}", "agent_registry_id": cell.workload_id,
            "org_id": "platform-service", "account_type": "service", "auth_source": "iam", "scope": "internal",
        })
        body = {"product_id": product_id, "project_id": project_id, "grant_id": grant.id, "delegation_id": delegation.id,
                "delegation_revision": 1, "operation_id": delegation.operation_id, "attempt_id": delegation.attempt_id}
        db_session.add(ProductOperation(
            tenant_id=owner.org_id, id=delegation.operation_id, product_id=product_id, project_id=project_id,
            binding_id=binding.id, binding_generation=binding.generation, actor_id=owner.user_id,
            operation="collectConnectorSource", key_hash=hashlib.sha256(suffix.encode()).hexdigest(),
            request_hash="b" * 64, state="running", lease_owner=delegation.attempt_id,
            lease_until=clock + timedelta(hours=1), attempt_count=2, expires_at=clock + timedelta(hours=1),
            request={"consumer": cell.workload_id, "delegation_id": delegation.id, "delegation_revision": 1,
                     "source_ref": source, "cell_id": cell.id, "grant_id": grant.id},
        ))
        await db_session.commit()
        return {"owner": owner, "worker": worker, "cell": cell, "grant": grant, "delegation": delegation, "body": body, "source": source,
                "destination": {"database_ref": f"db-{suffix}", "role_ref": f"role-{suffix}", "object_prefix": f"{'shared' if shared else 'private'}-{suffix}/"}}

    scopes = [await register(primary, "one", shared=True), await register(primary, "same"), await register(second_tenant, "other")]
    selected_actor = {"identity": scopes[0]["worker"]}

    async def verified(request: Request):
        request.state.token_context = selected_actor["identity"]

    app.dependency_overrides[verify_internal_or_irsa] = verified
    return scopes, selected_actor


@pytest.mark.asyncio
async def test_context_authority(test_client, db_session_factory, app, connector_authority, monkeypatch):
    scopes, selected_actor = connector_authority
    from src.shared.config import get_settings

    # Exercise the real provenance guard, IAM ARN parsing and registry-to-token
    # conversion. Only the external registry storage boundary is controlled.
    app.dependency_overrides.pop(verify_internal_or_irsa)
    proof = "controlled-context-edge-proof"
    settings = get_settings().model_copy(update={"trust_apigw_headers": True, "apigw_provenance_secret": proof})
    for module in ("src.internal.auth_deps", "src.auth.middleware"):
        monkeypatch.setattr(f"{module}.get_settings", lambda: settings)
    entries = {
        f"arn:aws:iam::123456789012:role/{scope['worker'].agent_registry_id}": {
            "agent_id": scope["worker"].agent_registry_id, "agent_name": scope["worker"].agent_registry_id,
            "role_arn": f"arn:aws:iam::123456789012:role/{scope['worker'].agent_registry_id}",
            "org_id": "platform-service", "team_id": "registered-workers", "scope": "internal", "status": "active",
        }
        for scope in scopes
    }
    lookups = []

    def lookup(role):
        lookups.append(role)
        return entries.get(role)

    monkeypatch.setattr("src.auth.agent_registry.get_agent_registry_service", lambda: SimpleNamespace(get_agent_by_role_arn=lookup))

    def headers(scope):
        return {"X-Caller-Identity": f"arn:aws:sts::123456789012:assumed-role/{scope['worker'].agent_registry_id}/fixture",
                "X-Adp-Edge-Provenance": proof}

    responses = {}

    async def resolve(name, body, caller_headers, status):
        result = await test_client.post(CONTEXTS + "/resolve", json=body, headers=caller_headers)
        assert result.status_code == status, (name, result.text)
        responses[name] = {"status": result.status_code, "body": result.json()}
        return result

    assert len({scope["owner"].org_id for scope in scopes}) == 2
    assert len({scope["body"]["project_id"] for scope in scopes[:2]}) == 2
    async with db_session_factory() as independent:
        rows = (await independent.scalars(select(ConnectorCell))).all()
        assert {(row.tenant_id, row.project_id): (row.id, row.workload_id, row.database_ref, row.role_ref, row.object_prefix) for row in rows} == {
            (scope["owner"].org_id, scope["body"]["project_id"]): (
                scope["cell"].id, scope["worker"].agent_registry_id, *scope["destination"].values()
            ) for scope in scopes
        }
        registry = {
            "cells": [{key: getattr(row, key) for key in (
                "id", "tenant_id", "project_id", "workload_id", "audience", "database_ref", "role_ref", "object_prefix"
            )} for row in rows],
            "grants": [{key: getattr(row, key) for key in (
                "id", "tenant_id", "project_id", "cell_id", "consumer", "source_selections", "state"
            )} for row in (await independent.scalars(select(ConnectorCollectionGrant))).all()],
            "delegations": [{key: getattr(row, key) for key in (
                "id", "tenant_id", "product_id", "project_id", "service_id", "sources", "revision", "operation_id", "attempt_id", "lease_fence"
            )} for row in (await independent.scalars(select(CredentialServiceDelegation))).all()],
            "work": [{key: getattr(row, key) for key in (
                "id", "tenant_id", "product_id", "project_id", "operation", "state", "lease_owner", "attempt_count", "request"
            )} for row in (await independent.scalars(select(ProductOperation).where(ProductOperation.operation == "collectConnectorSource"))).all()],
            "workloads": list(entries.values()),
        }
        assert len(registry["grants"]) == 3
    handles = []
    for name, scope in zip(("one", "same", "other"), scopes, strict=True):
        created = await resolve(name + "_resolve", scope["body"], headers(scope), 201)
        assert set(created.json()) == {"context_version", "handle", "expires_at"}
        handle = created.json()["handle"]
        handles.append(handle)
        readback = await test_client.get(f"{CONTEXTS}/{handle}", headers=headers(scope))
        responses[name + "_read"] = {"status": readback.status_code, "body": readback.json()}
        assert readback.status_code == 200, readback.text
        assert readback.json()["destination"] == scope["destination"]
        assert readback.json()["source_selections"] == [scope["source"]]
        assert (readback.json()["tenant_id"], readback.json()["project_id"], readback.json()["cell_id"]) == (
            scope["owner"].org_id, scope["body"]["project_id"], scope["cell"].id
        )
    assert len(set(handles)) == 3
    for name, foreign in zip(("foreign_project", "foreign_tenant"), scopes[1:], strict=True):
        await resolve(name, foreign["body"], headers(scopes[0]), 404)
    for name, forged, status in (
        ("forged_project", {"project_id": scopes[1]["body"]["project_id"]}, 404),
        ("foreign_grant", {"grant_id": scopes[2]["grant"].id}, 404),
        ("forged_tenant", {"tenant_id": scopes[2]["owner"].org_id}, 422),
        ("forged_cell", {"cell_id": scopes[2]["cell"].id}, 422),
        ("forged_database", {"database_ref": "unregistered-db"}, 422),
        ("forged_role", {"role_ref": "unregistered-role"}, 422),
        ("forged_prefix", {"object_prefix": "shared/"}, 422),
        ("forged_audience", {"audience": "shared"}, 422),
        ("stale_delegation", {"delegation_revision": 2}, 409),
        ("stale_attempt", {"attempt_id": "stale-attempt"}, 409),
    ):
        await resolve(name, {**scopes[0]["body"], **forged}, headers(scopes[0]), status)
    await resolve("wrong_workload", scopes[0]["body"], headers(scopes[1]), 404)
    invalid_headers = (
        ("missing_identity", {}),
        ("forged_provenance", {**headers(scopes[0]), "X-Adp-Edge-Provenance": "forged"}),
        ("unregistered_workload", {**headers(scopes[0]), "X-Caller-Identity": "arn:aws:sts::123456789012:assumed-role/unregistered/fixture"}),
    )
    for name, caller_headers in invalid_headers:
        await resolve(name, scopes[0]["body"], caller_headers, 403)
    entry = entries[f"arn:aws:iam::123456789012:role/{scopes[0]['worker'].agent_registry_id}"]
    entry["scope"] = "shared"
    await resolve("wrong_registry_scope", scopes[0]["body"], headers(scopes[0]), 403)
    entry["scope"] = "internal"
    foreign_read = await test_client.get(f"{CONTEXTS}/{handles[1]}", headers=headers(scopes[0]))
    responses["foreign_handle"] = {"status": foreign_read.status_code, "body": foreign_read.json()}
    assert foreign_read.status_code == 404
    async with db_session_factory() as independent:
        await independent.execute(delete(ProductOperation).where(
            ProductOperation.tenant_id == scopes[0]["owner"].org_id,
            ProductOperation.id == scopes[0]["body"]["operation_id"]))
        await independent.commit()
    await resolve("missing_work", scopes[0]["body"], headers(scopes[0]), 409)
    async with db_session_factory() as independent:
        rows = (await independent.scalars(select(ConnectorOperationContext))).all()
        assert {(row.tenant_id, row.cell_id, row.id) for row in rows} == {
            (scope["owner"].org_id, scope["cell"].id, handle) for scope, handle in zip(scopes, handles, strict=True)
        }
        registry["contexts"] = [{key: getattr(row, key) for key in (
            "id", "tenant_id", "product_id", "project_id", "cell_id", "grant_id", "delegation_id", "delegation_revision",
            "consumer", "operation_id", "attempt_id", "lease_fence", "source_generation", "routing_revision", "module_generation"
        )} for row in rows]
        registry["remaining_work"] = [row.id for row in (await independent.scalars(select(ProductOperation).where(
            ProductOperation.operation == "collectConnectorSource"))).all()]
    output = os.environ.get("ADP_DEVLAKE_POLICY_OBSERVATIONS")
    if output:
        observed = {
            "schema_version": "controlled-context-authority/1",
            "scopes": {name: {"identity": scope["source"], "request": scope["body"]}
                       for name, scope in zip(("one", "same", "other"), scopes, strict=True)},
            "responses": responses, "registry": registry, "registry_lookups": lookups,
        }
        descriptor = os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            json.dump(observed, stream, sort_keys=True, allow_nan=False)


def policy_dependency(scope, identity, policies=(), children=(), revision=1):
    return ConnectorEvidenceDependency(
        tenant_id=scope["owner"].org_id, project_id=scope["body"]["project_id"], cell_id=scope["cell"].id,
        identity_hash=hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
        identity=identity, policy_refs=list(policies), depends_on=list(children), revision=revision,
    )


@pytest.mark.asyncio
async def test_policy_realms(test_client, db_session, db_session_factory, connector_authority):
    scopes, selected_actor = connector_authority
    shared, private = scopes[:2]
    ci = {**private["source"], "record_type": "ci_report", "record_id": "ci-one"}
    cost = {**private["source"], "record_type": "execution_cost", "record_id": "cost-one"}
    private_graph = [
        policy_dependency(private, private["source"], children=(ci,)),
        policy_dependency(private, ci, policies=("ci-private",), children=(cost,)),
        policy_dependency(private, cost, policies=("cost-private",)),
    ]
    db_session.add_all(private_graph + [policy_dependency(shared, shared["source"])])
    await db_session.commit()
    selected_actor["identity"] = private["worker"]
    private_created = await test_client.post(CONTEXTS + "/resolve", json=private["body"])
    assert private_created.status_code == 201, private_created.text
    private_path = f"{CONTEXTS}/{private_created.json()['handle']}"
    private_read = await test_client.get(private_path)
    assert private_read.status_code == 200, private_read.text
    envelope = private_read.json()["policy_envelope"]
    assert envelope["identity"] == private["source"]
    assert envelope["dependency_identities"] == [ci, private["source"], cost]
    assert [policy["ref"] for policy in envelope["required_policies"]] == ["ci-private", "cost-private", "evidence-private", "source-private"]
    assert [(policy["ref"], policy["audience_expression"]) for policy in envelope["required_policies"]][:2] == [
        ("ci-private", "current:ci-owner"), ("cost-private", "current:billing-owner")
    ]
    assert envelope["audience"] == private_read.json()["audience"] == "private"
    expected_versions = [
        {
            "identity": node.identity, "revision": 1,
            "metadata_digest": hashlib.sha256(json.dumps({"identity": node.identity, "policy_refs": node.policy_refs, "depends_on": node.depends_on, "revision": 1}, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
        }
        for node in (private_graph[1], private_graph[0], private_graph[2])
    ]
    assert envelope["dependency_versions"] == expected_versions
    assert private_read.json()["destination"] == private["destination"]
    assert private_read.json()["destinations"] == {
        "raw": "private-same/raw/", "quarantine": "private-same/quarantine/", "results": "private-same/results/"
    }
    derived = await test_client.post(private_path + "/derive", json={"root": private["source"], "asserted_audience": "private"})
    assert derived.status_code == 200 and derived.json()["policy_envelope"] == envelope
    denied_responses = []
    for forged in ({"root": private["source"], "asserted_audience": "shared"},
                   {"root": {**private["source"], "record_id": "unknown"}}):
        denied = await test_client.post(private_path + "/derive", json=forged)
        assert denied.status_code == 409 and "destinations" not in denied.json()
        denied_responses.append(denied)

    selected_actor["identity"] = shared["worker"]
    shared_created = await test_client.post(CONTEXTS + "/resolve", json=shared["body"])
    assert shared_created.status_code == 201, shared_created.text
    shared_path = f"{CONTEXTS}/{shared_created.json()['handle']}"
    shared_read = await test_client.get(shared_path)
    assert shared_read.status_code == 200, shared_read.text
    assert shared_read.json()["policy_envelope"]["identity"] == shared["source"]
    assert [policy["ref"] for policy in shared_read.json()["policy_envelope"]["required_policies"]] == ["team-evidence", "team-source"]
    assert shared_read.json()["audience"] == "shared"
    assert shared_read.json()["destination"] == shared["destination"]
    assert shared_read.json()["destinations"] == {"raw": "shared-one/raw/", "results": "shared-one/results/"}
    shared_derived = await test_client.post(shared_path + "/derive", json={"root": shared["source"], "asserted_audience": "shared"})
    assert shared_derived.status_code == 200 and shared_derived.json()["policy_envelope"] == shared_read.json()["policy_envelope"]
    assert shared_derived.json()["destinations"] == shared_read.json()["destinations"]

    private_ci = {**shared["source"], "record_type": "ci_report", "record_id": "personal-ci"}
    db_session.add_all([
        policy_dependency(shared, shared["source"], children=(private_ci,), revision=2),
        policy_dependency(shared, private_ci, policies=("ci-personal",)),
    ])
    await db_session.commit()
    denied_read = await test_client.get(shared_path)
    assert denied_read.status_code == 409 and "destination" not in denied_read.json()
    denied_derive = await test_client.post(shared_path + "/derive", json={"root": shared["source"], "asserted_audience": "shared"})
    assert denied_derive.status_code == 409 and "destinations" not in denied_derive.json()
    async with db_session_factory() as independent:
        stored = (await independent.scalars(select(ConnectorEvidenceDependency))).all()
        assert len(stored) == 6
        cells = (await independent.scalars(select(ConnectorCell))).all()
        assert {(cell.id, cell.audience, cell.object_prefix) for cell in cells} == {
            ("cell-one", "shared", "shared-one/"), ("cell-same", "private", "private-same/"),
            ("cell-other", "private", "private-other/")
        }

        # The POC source records route and independent-session observations, not
        # pytest's verdict. Its separate oracle evaluates these actual values.
        output = os.environ.get("ADP_DEVLAKE_POLICY_OBSERVATIONS")
        if output:
            responses = dict(zip(
                ("private", "private_derived", "false_shared", "unknown_root", "shared", "shared_derived",
                 "private_dependency_read", "private_dependency_derive"),
                (private_read, derived, *denied_responses, shared_read, shared_derived, denied_read, denied_derive),
                strict=True,
            ))
            observed = {
                "schema_version": "controlled-policy-realms/1",
                "identities": {"shared": shared["source"], "private": private["source"], "ci": ci, "cost": cost},
                "responses": {name: {"status": response.status_code, "body": response.json()}
                              for name, response in responses.items()},
                "registry": {
                    "cells": [{"id": cell.id, "audience": cell.audience, "object_prefix": cell.object_prefix,
                               "tenant_id": cell.tenant_id, "project_id": cell.project_id,
                               "database_ref": cell.database_ref, "role_ref": cell.role_ref} for cell in cells],
                    "dependencies": [{"identity": row.identity, "revision": row.revision,
                                      "policy_refs": row.policy_refs, "depends_on": row.depends_on} for row in stored],
                },
            }
            descriptor = os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            with os.fdopen(descriptor, "w") as stream:
                json.dump(observed, stream, sort_keys=True, allow_nan=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("transition,denied_status", [("membership", 404), ("source", 404), ("cell", 409), ("module", 409)])
async def test_revocation_replay(test_client, db_session, db_session_factory, connector_authority, app, monkeypatch, request, transition, denied_status):
    scopes, selected_actor = connector_authority
    owned, foreign = scopes[1:]
    clock = {"now": datetime.now(UTC)}
    monkeypatch.setattr(connector_context_routes, "utcnow", lambda: clock["now"])
    started_at = clock["now"].isoformat()
    # Reuse the exact operation/attempt key across cells in different tenants.
    foreign_work = await db_session.get(ProductOperation, (foreign["owner"].org_id, foreign["body"]["operation_id"]))
    foreign_work.id = owned["body"]["operation_id"]
    foreign_work.lease_owner = owned["body"]["attempt_id"]
    foreign["delegation"].operation_id = foreign_work.id
    foreign["delegation"].attempt_id = foreign_work.lease_owner
    foreign["body"] = {**foreign["body"], "operation_id": foreign_work.id, "attempt_id": foreign_work.lease_owner}
    await db_session.commit()
    responses = {}

    def record(name, response):
        responses[name] = {"status": response.status_code, "body": response.json()}
        return response

    def fields(row, names):
        return {name: value.replace(tzinfo=UTC).isoformat() if isinstance(value, datetime) else value
                for name in names for value in (getattr(row, name),)}

    async def snapshot():
        async with db_session_factory() as independent:
            result = {"context_count": len((await independent.scalars(select(ConnectorOperationContext))).all()),
                      "binding_ids": sorted((await independent.scalars(select(ProductSourceBinding.id))).all())}
            for name, scope in (("owned", owned), ("foreign", foreign)):
                tenant, body = scope["owner"].org_id, scope["body"]
                context = await independent.get(ConnectorOperationContext, (tenant, created[scope["cell"].id]["handle"]))
                binding = await independent.get(ProductSourceBinding, (tenant, scope["grant"].binding_id))
                cell = await independent.get(ConnectorCell, (tenant, scope["cell"].id))
                grant = await independent.get(ConnectorCollectionGrant, (tenant, scope["grant"].id))
                work = await independent.get(ProductOperation, (tenant, body["operation_id"]))
                admission = await independent.get(ConnectorModuleAdmission, tenant)
                result[name] = {
                    "context": fields(context, ("id", "tenant_id", "project_id", "cell_id", "consumer", "operation_id", "attempt_id",
                                                "lease_fence", "source_generation", "routing_revision", "module_generation", "created_at", "expires_at", "revoked_at")),
                    "binding": fields(binding, ("id", "generation", "status", "unlinked_at")),
                    "cell": fields(cell, ("id", "state", "routing_revision")),
                    "grant": fields(grant, ("id", "state", "revoked_at")),
                    "work": fields(work, ("id", "state", "lease_owner", "attempt_count")),
                    "admission": fields(admission, ("tenant_id", "enabled", "generation", "changed_at")) if admission else None,
                    "membership": bool(await independent.scalar(select(TeamMembership.id).where(
                        TeamMembership.org_id == tenant, TeamMembership.user_id == scope["owner"].user_id))),
                }
            return result

    created = {}
    for name, scope in (("owned", owned), ("foreign", foreign)):
        selected_actor["identity"] = scope["worker"]
        response = record(name + "_create", await test_client.post(CONTEXTS + "/resolve", json=scope["body"]))
        assert response.status_code == 201, response.text
        created[scope["cell"].id] = response.json()
        replay = record(name + "_replay", await test_client.post(CONTEXTS + "/resolve", json=scope["body"]))
        assert replay.status_code == 200 and replay.json() == response.json()
        read = record(name + "_read", await test_client.get(f"{CONTEXTS}/{response.json()['handle']}"))
        assert read.status_code == 200 and read.json()["source_selections"] == [scope["source"]]
    before = await snapshot()
    owned_handle = created[owned["cell"].id]["handle"]
    foreign_handle = created[foreign["cell"].id]["handle"]
    selected_actor["identity"] = owned["worker"]
    cross_read = record("cross_cell_handle", await test_client.get(f"{CONTEXTS}/{foreign_handle}"))
    assert cross_read.status_code == 404
    selected_actor["identity"] = scopes[0]["worker"]
    reused_key = record("same_tenant_reused_key", await test_client.post(CONTEXTS + "/resolve", json={
        **scopes[0]["body"], "operation_id": owned["body"]["operation_id"], "attempt_id": owned["body"]["attempt_id"],
    }))
    assert reused_key.status_code == 409
    selected_actor["identity"] = owned["worker"]
    if transition == "membership":
        await db_session.execute(delete(TeamMembership).where(TeamMembership.user_id == owned["owner"].user_id))
        await db_session.commit()
    elif transition == "source":
        app.dependency_overrides[get_current_user] = lambda: owned["owner"]
        unlinked = record("unlink_source", await test_client.delete(
            f"/v1/products/{owned['body']['product_id']}/projects/{owned['body']['project_id']}/bindings/{owned['grant'].binding_id}",
            headers={"If-Profile-Revision": "1", "Idempotency-Key": "controlled-revoke-source"},
        ))
        assert unlinked.status_code == 200, unlinked.text
    elif transition == "cell":
        owned["cell"].state = "retired"
        await db_session.commit()
    else:
        path = f"{CONTEXTS}/module/{owned['owner'].org_id}"
        assert record("worker_disable", await test_client.put(path, json={"enabled": False})).status_code == 403
        operator = owned["worker"].model_copy(update={
            "org_id": owned["owner"].org_id, "credential_scopes": ["connector:module:transition"]
        })
        selected_actor["identity"] = operator
        assert record("foreign_disable", await test_client.put(f"{CONTEXTS}/module/{foreign['owner'].org_id}", json={"enabled": False})).status_code == 403
        disabled = record("disable", await test_client.put(path, json={"enabled": False}))
        assert disabled.status_code == 200 and disabled.json() == {"enabled": False, "generation": 2}
        async with db_session_factory() as independent:
            admission = await independent.get(ConnectorModuleAdmission, owned["owner"].org_id)
            assert admission.enabled is False and admission.generation == 2
            assert admission.changed_at.replace(tzinfo=UTC) == clock["now"]
        selected_actor["identity"] = owned["worker"]
        assert record("disabled_resolve", await test_client.post(CONTEXTS + "/resolve", json=owned["body"])).status_code == 503
        assert record("disabled_read", await test_client.get(f"{CONTEXTS}/{owned_handle}")).status_code == 404
        disabled_state = await snapshot()
        selected_actor["identity"] = operator
        clock["now"] += timedelta(seconds=1)
        enabled = record("enable", await test_client.put(path, json={"enabled": True}))
        assert enabled.status_code == 200 and enabled.json() == {"enabled": True, "generation": 3}
        selected_actor["identity"] = owned["worker"]

    denied_read = record("revoked_read", await test_client.get(f"{CONTEXTS}/{owned_handle}"))
    denied_replay = record("revoked_replay", await test_client.post(CONTEXTS + "/resolve", json=owned["body"]))
    assert denied_read.status_code == (404 if transition == "module" else denied_status)
    assert denied_replay.status_code == denied_status
    assert "destination" not in denied_read.json() and "handle" not in denied_replay.json()
    selected_actor["identity"] = foreign["worker"]
    independent_replay = record("foreign_after_replay", await test_client.post(CONTEXTS + "/resolve", json=foreign["body"]))
    assert independent_replay.status_code == 200 and independent_replay.json() == created[foreign["cell"].id]
    assert record("foreign_after_read", await test_client.get(f"{CONTEXTS}/{foreign_handle}")).status_code == 200
    async with db_session_factory() as independent:
        owned_row = await independent.get(ConnectorOperationContext, (owned["owner"].org_id, owned_handle))
        foreign_row = await independent.get(ConnectorOperationContext, (foreign["owner"].org_id, foreign_handle))
        assert owned_row.id != foreign_row.id and owned_row.module_generation == foreign_row.module_generation == 1
        assert foreign_row.revoked_at is None
        if transition == "module":
            assert owned_row.revoked_at.replace(tzinfo=UTC) == clock["now"] - timedelta(seconds=1)
            assert (await independent.get(ConnectorCollectionGrant, (owned["owner"].org_id, owned["grant"].id))).state == "revoked"
            assert (await independent.get(ConnectorCell, (owned["owner"].org_id, owned["cell"].id))).routing_revision == 2
            admission = await independent.get(ConnectorModuleAdmission, owned["owner"].org_id)
            assert admission.enabled is True and admission.generation == 3
        else:
            assert owned_row.revoked_at is None
        assert await independent.get(ConnectorModuleAdmission, foreign["owner"].org_id) is None
        assert len((await independent.scalars(select(ConnectorOperationContext))).all()) == 2
    after = await snapshot()
    clock["now"] = datetime.fromisoformat(created[foreign["cell"].id]["expires_at"])
    assert record("expired_read", await test_client.get(f"{CONTEXTS}/{foreign_handle}")).status_code == 404
    assert record("expired_replay", await test_client.post(CONTEXTS + "/resolve", json=foreign["body"])).status_code == 409
    migration = None
    if transition == "module":
        from sqlalchemy import create_engine, inspect, text
        from tests.migrations.conftest_postgres import upgrade

        url = request.getfixturevalue("pg_url")
        upgrade(url, "158_connector_policy_deps")
        engine = create_engine(url)
        try:
            def schema():
                with engine.connect() as connection:
                    inspector = inspect(connection)
                    admission = inspector.has_table("connector_module_admissions")
                    return {
                        "revision": connection.scalar(text("SELECT version_num FROM alembic_version")),
                        "admission_columns": sorted(column["name"] for column in inspector.get_columns("connector_module_admissions")) if admission else None,
                        "context_columns": sorted(column["name"] for column in inspector.get_columns("connector_operation_contexts")),
                        "unique_keys": [constraint["column_names"] for constraint in inspector.get_unique_constraints("connector_operation_contexts")],
                    }
            migration = {"before": schema()}
            upgrade(url, "160_connector_cell_replay")
            migration["after"] = schema()
        finally:
            engine.dispose()
    output = os.environ.get("ADP_DEVLAKE_POLICY_OBSERVATIONS")
    if output:
        observed = {
            "transition": transition, "started_at": started_at, "expired_at": clock["now"].isoformat(),
            "identities": {"owned": owned["source"], "foreign": foreign["source"]}, "responses": responses,
            "before": before, "after": after, "disabled": disabled_state if transition == "module" else None, "migration": migration,
        }
        descriptor = os.open(output + "." + transition, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            json.dump(observed, stream, sort_keys=True, allow_nan=False)
