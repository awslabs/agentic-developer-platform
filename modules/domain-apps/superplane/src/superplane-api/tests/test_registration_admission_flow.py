"""Public registration composes with governed approval and admission, offline."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError
from harness_jobs.identity import decode_payload
from sqlalchemy import select
from superplane_executor.deployment_registry import registration_values

from app import database
from app.config import settings
from app.current_identity import CurrentIdentity
from app.main import app
from app.models.cloud_account import CloudAccount
from app.models.cluster import Cluster
from app.models.workspace import Workspace
from app.services import provisioning
from app.services.registered_profiles import render_registered_profiles
from tests.test_auth import _mint, enforcing as enforcing, rsa_keys as rsa_keys
from tests.test_existing_cluster_registration_writer import request
from tests.test_lifecycle_api_postgres import lifecycle as lifecycle
from tests.test_operation_budget_ledger_postgres import (
    installation_postgres_url as installation_postgres_url,
    ledger as ledger,
)
from tests.test_registration_readiness import ACCOUNT, ROLE, connection, profile, target

pytest_plugins = (
    "tests.test_controller_deployment_postgres",
    "tests.test_registration_runtime",
)


@pytest.mark.asyncio
async def test_public_registration_preview_approval_admission_replay(
    workload, enforcing, client, monkeypatch, runtime
):
    context = workload
    facade = provisioning._facade
    composition, proof, producer, _, transport_calls = runtime
    composition.operation_connect = context.connections.connect
    composition.domain_connect = context.connections.connect
    facade._lifecycle_verify = composition.dispatcher.binding_ready
    monkeypatch.setattr(provisioning, "get_operation_facade", lambda: facade)
    proof.update(org_id=str(context.org_id), adp_org_id="adp-test")
    producer.update(
        org_id=str(context.org_id),
        domain_org_id=str(context.org_id),
        adp_org_id="adp-test",
    )
    composition.dispatcher.policy_for = lambda _: SimpleNamespace(adp_org_id="adp-test")
    monkeypatch.setattr(app.state, "trust_composition", composition, raising=False)

    class Memberships:
        async def read(self, *, subject, principal_type, adp_org_id):
            if (
                subject in {"requester", "approver", "teammate", "stranger"}
                and principal_type == "human"
                and adp_org_id == "adp-test"
            ):
                return CurrentIdentity(
                    subject,
                    principal_type,
                    adp_org_id,
                    "membership-" + subject,
                    True,
                    True,
                )
            return None

    monkeypatch.setattr(
        app.state, "current_identity_reader", Memberships(), raising=False
    )
    monkeypatch.setattr(settings, "current_identity_enforced", True)
    for module in (
        "app.routers.onboarding",
        "app.services.registration_authority",
        "app.routers.operation_approvals",
        "app.middleware.audit",
    ):
        monkeypatch.setattr(module + ".async_session_factory", context.sessions)
    monkeypatch.setattr(
        "app.routers.onboarding.policy_for",
        lambda _: SimpleNamespace(
            permitted_target_accounts={ACCOUNT}, permitted_regions={"us-west-2"}
        ),
    )

    async def session():
        async with context.sessions() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, database.get_session, session)
    engine = context.sessions.kw["bind"]
    async with engine.begin() as db:
        await db.run_sync(database.Base.metadata.create_all)
    async with context.sessions() as db:
        account = await db.scalar(
            select(CloudAccount).where(CloudAccount.org_id == context.org_id)
        )
        account.cross_account_role_arn = ROLE
        await db.commit()

    body = request(
        name="existing",
        product_id="product-a",
        project_id="project-a",
        aws_account_id=ACCOUNT,
        region="us-west-2",
        cluster_name="existing",
        namespace="models",
    )
    selected_target = target()
    selected_connection = {**connection(), "id": str(body.credential_reference_id)}
    selected_profile = profile()
    selected_profile["selector"]["credential_reference_id"] = str(
        body.credential_reference_id
    )
    selected_profile["plan"]["credential_reference"]["credential_id"] = str(
        body.credential_reference_id
    )
    context.policy_path.write_text(
        render_registered_profiles(
            str(context.org_id), "adp-test", {"approved-model": selected_profile}
        )
    )
    calls = []

    async def broker(token, requested):
        assert token.startswith("Bearer ")
        assert requested.product_id == "product-a"
        return (
            "project-a",
            selected_connection,
            {
                "access_key_id": "fixture-access",
                "secret_access_key": "fixture-secret",
                "session_token": "fixture-session",
                "expiration": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
            },
        )

    async def inspect_target(*_):
        return {
            key: selected_target[key]
            for key in (
                "cluster_arn",
                "endpoint",
                "namespace_uid",
                "cluster_created_at",
            )
        }

    class Provider:
        _session = SimpleNamespace(set_default_client_config=lambda _: None)

        def client(self, service, *, region_name):
            assert region_name in {"us-west-2", "us-east-1"}
            calls.append((service, region_name))
            if service == "sts":
                return SimpleNamespace(
                    get_caller_identity=lambda: {
                        "Account": ACCOUNT,
                        "Arn": f"arn:aws:sts::{ACCOUNT}:assumed-role/example/session-a",
                        "UserId": "AROA12345678901234567:session-a",
                    }
                )
            if service == "eks":
                return SimpleNamespace(
                    describe_cluster=lambda **_: {
                        "cluster": {
                            "arn": selected_target["cluster_arn"],
                            "endpoint": selected_target["endpoint"],
                            "status": "ACTIVE",
                            "createdAt": datetime.fromisoformat(
                                selected_target["cluster_created_at"]
                            ),
                        }
                    }
                )
            assert service == "ec2"
            return self

        def describe_instance_types(self, **arguments):
            assert arguments == {"InstanceTypes": ["g5.xlarge"]}
            return {
                "InstanceTypes": [
                    {"InstanceType": "g5.xlarge", "GpuInfo": {"Gpus": [{"Count": 1}]}}
                ]
            }

        def run_instances(self, **arguments):
            assert arguments["DryRun"] is True
            assert arguments["InstanceMarketOptions"]["MarketType"] == "spot"
            raise ClientError({"Error": {"Code": "DryRunOperation"}}, "RunInstances")

    monkeypatch.setattr("app.adapters.product_aws_session.product_session", broker)
    monkeypatch.setattr(
        "app.services.existing_cluster_target.inspect_existing_target", inspect_target
    )
    monkeypatch.setattr(
        "app.services.registration_readiness.boto3.Session", lambda **_: Provider()
    )
    monkeypatch.setattr(
        "superplane_executor.registered_readiness.namespace_exists", lambda *_: True
    )

    def headers(subject="requester"):
        return {
            "Authorization": "Bearer "
            + _mint(enforcing, sub=subject, **{"custom:org_id": "adp-test"})
        }

    registration = await client.post(
        "/workspaces/register-existing-cluster",
        json=body.model_dump(mode="json"),
        headers=headers(),
    )
    assert registration.status_code == 201, registration.text
    registered = registration.json()
    assert registered["ready_for_execution"] is True
    assert registered["cluster_id"] != selected_profile["plan"]["cluster_id"]
    workspace_id = registered["workspace_id"]
    root = f"/workspaces/{workspace_id}"
    async with context.connections.connect() as db:
        assert await db.fetchval("SELECT count(*) FROM harness_operations") == 0
        assert (
            await db.fetchval("SELECT count(*) FROM operation_budget_reservations") == 0
        )
    assert (await client.get(root, headers=headers())).status_code == 200
    assert (await client.get(root, headers=headers("stranger"))).status_code == 403
    for subject in ("approver", "teammate"):
        grant = await client.post(
            root + "/access/v1/grants",
            headers=headers(),
            json={
                "target_subject": subject,
                "principal_type": "human",
                "reason": "approver_setup",
                "expected_revision": 0,
                "request_id": str(uuid.uuid4()),
                "permissions": [
                    "workspace:administer"
                    if subject == "approver"
                    else "workspace:read"
                ],
            },
        )
        assert grant.status_code == 200, grant.text
    assert (await client.get(root, headers=headers("teammate"))).status_code == 200
    regions = [entry["region"] for entry in selected_profile["plan"]["regions"]]
    planning = {
        "status": "planned-not-submitted",
        "task": {
            "name": "gpu-node",
            "num_nodes": 1,
            "resources": {
                "use_spot": True,
                "any_of": [
                    {"cloud": "aws", "region": region, "accelerators": {"A10G": 1}}
                    for region in regions
                ],
            },
        },
        "operation": {
            "workspace": workspace_id,
            "target": "existing",
            "eks_region": "us-west-2",
            "provider": "aws",
            "spot": True,
            "allowed_regions": regions,
            "budget_usd": "0.25",
            "deadline_utc": (datetime.now(UTC) + timedelta(seconds=600)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            "retention": "cleanup",
            "join_path_by_region": {
                region: "native" if region == "us-west-2" else "hybrid"
                for region in regions
            },
        },
    }
    deployment = {
        "operation_id": str(uuid.uuid4()),
        "profile_id": "approved-model",
        "name": "model-server",
        "planning": planning,
        "product_run_id": "fixture-product-run",
        **selected_profile["plan"]["model_options"],
    }
    preview = await client.post(
        root + "/deployments/preview", headers=headers(), json=deployment
    )
    assert preview.status_code == 200, preview.text
    reviewed = preview.json()
    network = json.loads(
        reviewed["approval_request"]["parameters"]["controller_network_cluster"]
    )
    assert network["cluster_id"] == registered["cluster_id"]
    assert reviewed["controller_plan"]["cluster_arn"] == registered["cluster_arn"]
    unapproved = await client.post(
        root + "/deployments", headers=headers(), json=deployment
    )
    assert unapproved.status_code == 409, unapproved.text
    approval = await client.post(
        "/operation-approvals", headers=headers(), json=reviewed["approval_request"]
    )
    assert approval.status_code == 200, approval.text
    approval_id = approval.json()["approval_id"]
    decision = await client.post(
        f"/operation-approvals/{approval_id}/decision",
        headers=headers("approver"),
        json={"result": "allowed-once"},
    )
    assert decision.status_code == 200, decision.text
    deployment.update(approval_id=approval_id, plan_revision=reviewed["revision"])
    admitted = await client.post(
        root + "/deployments", headers=headers(), json=deployment
    )
    assert admitted.status_code == 201, admitted.text
    repeated = await client.post(
        root + "/deployments", headers=headers(), json=deployment
    )
    assert repeated.status_code == 201, repeated.text
    assert repeated.json()["operation_id"] == admitted.json()["operation_id"]
    for changed in (
        {"product_run_id": "different-run"},
        {"planning": {**planning, "status": "changed"}},
    ):
        rejected = await client.post(
            root + "/deployments", headers=headers(), json={**deployment, **changed}
        )
        assert rejected.status_code == 409, rejected.text
    replay = await client.post(
        "/workspaces/register-existing-cluster",
        json=body.model_dump(mode="json"),
        headers=headers(),
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["workspace_id"] == workspace_id
    revoked = await client.post(
        root + f"/access/v1/grants/{grant.json()['grant_id']}/revoke",
        headers=headers(),
        json={
            "target_subject": "teammate",
            "principal_type": "human",
            "reason": "access_revocation",
            "expected_revision": 1,
            "request_id": str(uuid.uuid4()),
        },
    )
    assert revoked.status_code == 200, revoked.text
    assert (await client.get(root, headers=headers("teammate"))).status_code == 403
    async with context.connections.connect() as db:
        for table in (
            "harness_operations",
            "operation_budget_reservations",
            "harness_dispatch_outbox",
            "controller_deployment_operations",
        ):
            assert await db.fetchval(f"SELECT count(*) FROM {table}") == 1
        await registration_values(
            db,
            operation_connection=db,
            operation_id=admitted.json()["operation_id"],
            org_id=str(context.org_id),
            workspace_id=workspace_id,
            deployment_id=admitted.json()["deployment_id"],
        )
        payload = await db.fetchval("SELECT request_payload FROM harness_operations")
        assert decode_payload(payload).parameters["registered_spot"] == "true"
    assert {name for name, _ in transport_calls} == {
        "/producer-readiness",
        "/binding-proof",
    }
    assert calls
    await registered_teardown(context, client, headers, root, admitted.json(), reviewed)
    async with context.sessions() as db:
        workspace = await db.get(Workspace, uuid.UUID(workspace_id))
        assert workspace.status == "registered"
        assert workspace.provisioning_operation_id is None
        cluster = await db.get(Cluster, uuid.UUID(registered["cluster_id"]))
        workspace.status, cluster.status = "active", "Ready"
        await db.commit()
    monkeypatch.setattr(settings, "superplane_paid_worker_mode", "legacy")
    protected = await client.delete(root, headers=headers())
    assert protected.status_code == 409, protected.text
    assert "Externally managed" in protected.text


async def registered_teardown(context, client, headers, root, admitted, original):
    from harness_jobs.leases import acquire, close

    source_id = admitted["operation_id"]
    async with context.connections.connect() as db:
        lease = await acquire(
            db, operation_id=source_id, holder="original-worker", attempt_id="attempt"
        )
        await db.execute(
            "UPDATE harness_operations SET state='succeeded' WHERE operation_id=$1",
            source_id,
        )
        assert await close(
            db,
            operation_id=source_id,
            reason="completed isolated source",
            fence_token=lease.fence_token,
            holder=lease.holder,
        )
    endpoint = root + "/deployments/" + admitted["deployment_id"]
    body = {"operation_id": str(uuid.uuid4())}
    preview = await client.post(
        endpoint + "/teardown-preview", headers=headers(), json=body
    )
    assert preview.status_code == 200, preview.text
    reviewed = preview.json()
    parameters = reviewed["approval_request"]["parameters"]
    original_parameters = original["approval_request"]["parameters"]
    assert parameters["controller_source_operation_id"] == source_id
    for key in (
        "allocation_id",
        "registered_binding_sha256",
        "registered_deadline_utc",
    ):
        assert parameters[key] == original_parameters[key]
    assert parameters["max_resource_units"] == parameters["max_cost_micros"] == "0"
    refused = await client.request("DELETE", endpoint, headers=headers(), json=body)
    assert refused.status_code == 409, refused.text
    approval = await client.post(
        "/operation-approvals", headers=headers(), json=reviewed["approval_request"]
    )
    assert approval.status_code == 200, approval.text
    approval_id = approval.json()["approval_id"]
    decision = await client.post(
        f"/operation-approvals/{approval_id}/decision",
        headers=headers("approver"),
        json={"result": "allowed-once"},
    )
    assert decision.status_code == 200, decision.text
    body.update(approval_id=approval_id, plan_revision=reviewed["revision"])
    stopped = await client.request("DELETE", endpoint, headers=headers(), json=body)
    assert stopped.status_code == 200, stopped.text
    repeated = await client.request("DELETE", endpoint, headers=headers(), json=body)
    assert repeated.status_code == 200, repeated.text
    assert stopped.json()["operation_id"] == repeated.json()["operation_id"]
    unauthorized = await client.request(
        "DELETE", endpoint, headers=headers("stranger"), json=body
    )
    assert unauthorized.status_code == 403, unauthorized.text
    changed = await client.request(
        "DELETE",
        endpoint,
        headers=headers(),
        json={**body, "operation_id": str(uuid.uuid4())},
    )
    assert changed.status_code == 409, changed.text
    workspace_id = uuid.UUID(root.rsplit("/", 1)[-1])
    async with context.connections.connect() as db:
        receipt = await db.fetchval(
            "SELECT operation_request_json FROM workspaces WHERE id=$1", workspace_id
        )
        await db.execute(
            "UPDATE workspaces SET operation_request_json='{}' WHERE id=$1",
            workspace_id,
        )
    for method, path in (
        ("POST", endpoint + "/teardown-preview"),
        ("DELETE", endpoint),
    ):
        rejected = await client.request(method, path, headers=headers(), json=body)
        assert rejected.status_code == 409, rejected.text
    async with context.connections.connect() as db:
        await db.execute(
            "UPDATE workspaces SET operation_request_json=$1 WHERE id=$2",
            receipt,
            workspace_id,
        )
        assert await db.fetchval("SELECT count(*) FROM harness_operations") == 2
        assert (
            await db.fetchval(
                "SELECT source_operation_id FROM controller_deployment_operations WHERE action='teardown'"
            )
            == source_id
        )
        assert (
            await db.fetchval(
                "SELECT count(DISTINCT allocation_id) FROM controller_deployment_operations"
            )
            == 1
        )
