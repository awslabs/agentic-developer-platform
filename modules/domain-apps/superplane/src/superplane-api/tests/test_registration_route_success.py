import importlib.util
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError
from sqlalchemy import select

from app.config import settings
from app.main import app
from app.models.cloud_account import CloudAccount
from app.models.cluster import Cluster
from app.models.cluster_registration_request import ClusterRegistrationRequest
from app.models.workspace import Workspace
from app.models.workspace_grant import WorkspaceGrantRecord
from app.services.registered_profiles import render_registered_profiles
from tests.conftest import async_session_test
from tests.test_auth import _mint
from tests.test_existing_cluster_registration_writer import authority, request
from tests.test_registration_readiness import (
    ACCOUNT,
    ROLE,
    connection,
    incomplete_profile,
    profile,
    target,
)
from tests.test_registration_runtime import runtime as runtime
from tests.test_workspace_access import Memberships

from tests.test_auth import enforcing as enforcing, rsa_keys as rsa_keys


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "blocked",
    [
        None,
        "installed_worker",
        "producer",
        "operation_store",
        "consent",
        "execution_plan",
    ],
)
async def test_public_registration_replay_shared_access_and_external_protection(
    client, enforcing, monkeypatch, tmp_path, runtime, blocked
):
    org_id, _ = await authority("adp-fixture", "owner")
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
    selected_target = {
        key: selected_target[key]
        for key in ("cluster_arn", "endpoint", "namespace_uid", "cluster_created_at")
    }
    selected_connection = {**connection(), "id": str(body.credential_reference_id)}
    selected_profile = (
        incomplete_profile() if blocked == "execution_plan" else profile()
    )
    selected_profile["selector"]["credential_reference_id"] = str(
        body.credential_reference_id
    )
    if blocked != "execution_plan":
        selected_profile["plan"]["credential_reference"]["credential_id"] = str(
            body.credential_reference_id
        )
    policy = tmp_path / "profiles.json"
    policy.write_text(
        render_registered_profiles(org_id, "adp-fixture", {"gpu": selected_profile})
    )
    composition, proof, producer, dependencies, runtime_calls = runtime
    proof.update(org_id=str(org_id), adp_org_id="adp-fixture")
    producer.update(
        org_id=str(org_id), domain_org_id=str(org_id), adp_org_id="adp-fixture"
    )
    composition.dispatcher.policy_for = lambda _org: SimpleNamespace(
        adp_org_id="adp-fixture"
    )
    monkeypatch.setattr(app.state, "trust_composition", composition, raising=False)
    monkeypatch.setattr(
        app.state,
        "current_identity_reader",
        Memberships({"owner", "teammate", "stranger"}),
        raising=False,
    )
    monkeypatch.setattr(settings, "current_identity_enforced", True)
    monkeypatch.setattr(settings, "superplane_controller_profiles_file", str(policy))
    monkeypatch.setattr(
        "app.routers.onboarding.async_session_factory", async_session_test
    )
    monkeypatch.setattr(
        "app.services.registration_authority.async_session_factory", async_session_test
    )
    monkeypatch.setattr(
        "app.routers.onboarding.policy_for",
        lambda _org: SimpleNamespace(
            permitted_target_accounts={ACCOUNT}, permitted_regions={"us-west-2"}
        ),
    )
    provider_calls = []

    async def broker(token, requested):
        assert token.startswith("Bearer ")
        assert requested.product_id == "product-a"
        return (
            "project-a",
            {**selected_connection, "last_used_at": datetime.now(UTC).isoformat()},
            {
                "access_key_id": "fixture-access",
                "secret_access_key": "fixture-secret",
                "session_token": "fixture-session",
                "expiration": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
            },
        )

    async def inspect_target(*_args):
        return selected_target.copy()

    class Provider:
        _session = SimpleNamespace(set_default_client_config=lambda _config: None)

        def client(self, service, *, region_name):
            assert region_name in {"us-west-2", "us-east-1"}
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
            provider_calls.append(arguments)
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
    # Target authorization validates the installed execution plan before runtime
    # readiness. Observe the real validator rather than replacing that gate.
    from app.services import registered_dispatch

    validate_plan = registered_dispatch.validate_registration_profile
    plan_failures = []

    def observe_validation(*args):
        try:
            return validate_plan(*args)
        except KeyError as error:
            plan_failures.append(error.args[0])
            raise

    monkeypatch.setattr(
        registered_dispatch, "validate_registration_profile", observe_validation
    )

    def token(subject="owner"):
        return {
            "Authorization": "Bearer "
            + _mint(enforcing, sub=subject, **{"custom:org_id": "adp-fixture"})
        }

    url = "/workspaces/register-existing-cluster"
    if blocked == "installed_worker":
        proof["installed"] = False
    elif blocked == "producer":
        producer["ready"] = False
    elif blocked == "operation_store":
        dependencies["operation_store"] = False
    elif blocked == "consent":
        selected_connection["agent_consent"] = False
    created = await client.post(url, json=body.model_dump(mode="json"), headers=token())
    if blocked is not None:
        if blocked == "execution_plan":
            assert plan_failures == ["cluster_id"]
            assert created.status_code == 403, created.text
            assert created.json()["detail"]["code"] == "target_policy_denied"
            assert not runtime_calls  # Refused before any runtime admission probe.
        else:
            assert created.status_code == 503, created.text
            assert created.json()["detail"]["code"] == "execution_profile_unavailable"
            expected = "operation_runtime" if blocked == "operation_store" else blocked
            assert expected in {
                check["name"]
                for check in created.json()["detail"]["checks"]
                if check["passed"] is False
            }
        assert not provider_calls
        async with async_session_test() as db:
            for model in (
                CloudAccount,
                Cluster,
                Workspace,
                ClusterRegistrationRequest,
                WorkspaceGrantRecord,
            ):
                assert not (await db.scalars(select(model))).all()
        return
    assert created.status_code == 201, created.text
    result = created.json()
    assert result["registration_status"] == "registered"
    assert result["operation_id"] == str(body.operation_id)
    assert result["name"] == body.name
    assert result["namespace"] == body.namespace
    assert result["product_id"] == body.product_id
    assert result["project_id"] == body.project_id
    assert result["credential_reference_id"] == str(body.credential_reference_id)
    assert result["ready_for_execution"] is True
    assert result["binding"]["role_arn"] == ROLE
    assert result["execution_profile_id"] == "gpu"
    assert {check["name"] for check in result["checks"]} >= {
        "installed_worker",
        "producer",
        "operation_runtime",
        "credential_route",
    }
    assert all(check["passed"] for check in result["checks"])
    assert "product_worker_delivery" not in created.text
    assert "fixture-secret" not in created.text
    assert {path for path, _ in runtime_calls} == {
        "/producer-readiness",
        "/binding-proof",
    }
    assert provider_calls and all(
        arguments["DryRun"] is True for arguments in provider_calls
    )
    workspace_id = result["workspace_id"]
    cli_path = (
        Path(__file__).resolve().parents[6] / "modules/gateway/cli/adp-superplane.py"
    )
    spec = importlib.util.spec_from_file_location("registration_response_cli", cli_path)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    monkeypatch.setattr(
        cli.common, "access_token", lambda: token()["Authorization"].split(" ", 1)[1]
    )
    monkeypatch.setattr(cli.common, "state_dir", lambda: tmp_path / "cli")
    monkeypatch.setattr(
        cli.common, "deployment_stamp", lambda: {"deployment_id": "fixture-deployment"}
    )
    monkeypatch.setattr(cli.common, "ensure_can_mutate", lambda *_args, **_kwargs: None)
    cli_calls = []

    def cli_request(method, path, document, *, timeout, token):
        cli_calls.append((method, path))
        assert document == body.model_dump(mode="json")
        assert timeout == 35
        assert cli.common._jwt_claims(token)["sub"] == "owner"
        return result

    args = cli.parser().parse_args(
        [
            "cluster",
            "register",
            "--name",
            body.name,
            "--product",
            body.product_id,
            "--project",
            body.project_id,
            "--credential-reference",
            str(body.credential_reference_id),
            "--account",
            body.aws_account_id,
            "--region",
            body.region,
            "--cluster",
            body.cluster_name,
            "--namespace",
            body.namespace,
            "--operation-id",
            str(body.operation_id),
            "--yes",
            "--json",
        ]
    )
    cli_result = cli.run(
        args,
        SimpleNamespace(
            base="https://gateway.example.invalid/api", request=cli_request
        ),
    )
    assert cli_result["status"] == "ok"
    assert cli_calls == [
        ("POST", "/superplane/v1/workspaces/register-existing-cluster")
    ]
    assert cli.create_recoveries()[str(body.operation_id)]["phase"] == "completed"
    access = f"/workspaces/{workspace_id}/access/v1"
    assert (await client.get(access + "/me", headers=token())).status_code == 200
    for subject in ("teammate", "stranger"):
        assert (
            await client.get(f"/workspaces/{workspace_id}", headers=token(subject))
        ).status_code == 403
    grant = await client.post(
        access + "/grants",
        headers=token(),
        json={
            "target_subject": "teammate",
            "principal_type": "human",
            "permissions": ["workspace:read"],
            "reason": "approver_setup",
            "expected_revision": 0,
            "request_id": str(uuid.uuid4()),
        },
    )
    assert grant.status_code == 200, grant.text
    visible = await client.get(f"/workspaces/{workspace_id}", headers=token("teammate"))
    assert visible.status_code == 200 and visible.json()["id"] == workspace_id
    revoked = await client.post(
        access + f"/grants/{grant.json()['grant_id']}/revoke",
        headers=token(),
        json={
            "target_subject": "teammate",
            "principal_type": "human",
            "reason": "access_revocation",
            "expected_revision": 1,
            "request_id": str(uuid.uuid4()),
        },
    )
    assert revoked.status_code == 200, revoked.text
    replay = await client.post(url, json=body.model_dump(mode="json"), headers=token())
    assert replay.status_code == 200, replay.text
    conflict = await client.post(
        url,
        json=body.model_copy(update={"name": "different"}).model_dump(mode="json"),
        headers=token(),
    )
    assert conflict.status_code == 409, conflict.text
    assert all(
        replay.json()[key] == result[key]
        for key in ("workspace_id", "cluster_id", "cloud_account_id", "binding")
    )
    assert (
        await client.get(access + "/me", headers=token("teammate"))
    ).status_code == 403
    async with async_session_test() as db:
        assert len((await db.scalars(select(WorkspaceGrantRecord))).all()) == 2
        assert len((await db.scalars(select(ClusterRegistrationRequest))).all()) == 1
        workspace = await db.get(Workspace, uuid.UUID(workspace_id))
        assert str(workspace.aws_account_id) == result["cloud_account_id"]
        cluster = await db.get(Cluster, uuid.UUID(result["cluster_id"]))
        workspace.status = "active"
        cluster.status = "Ready"
        await db.commit()
    monkeypatch.setattr(settings, "superplane_paid_worker_mode", "legacy")
    deleted = await client.delete(f"/workspaces/{workspace_id}", headers=token())
    assert deleted.status_code == 409, deleted.text
    assert "Externally managed" in deleted.text
    preserved = await client.get(f"/workspaces/{workspace_id}", headers=token())
    assert preserved.status_code == 200 and preserved.json()["status"] == "registered"
    monkeypatch.setattr(settings, "superplane_paid_worker_mode", "native-controller")
    async with async_session_test() as db:
        workspace = await db.get(Workspace, uuid.UUID(workspace_id))
        cluster = await db.get(Cluster, uuid.UUID(result["cluster_id"]))
        workspace.status = cluster.status = "registered"
        creator_grant = await db.scalar(
            select(WorkspaceGrantRecord).where(
                WorkspaceGrantRecord.principal == "owner"
            )
        )
        creator_grant.revoked_at = datetime.now(UTC)
        await db.commit()
    denied_replay = await client.post(
        url, json=body.model_dump(mode="json"), headers=token()
    )
    assert denied_replay.status_code == 403, denied_replay.text
    assert denied_replay.json()["detail"]["code"] == "workspace_access_denied"
    async with async_session_test() as db:
        assert len((await db.scalars(select(WorkspaceGrantRecord))).all()) == 2
        assert len((await db.scalars(select(ClusterRegistrationRequest))).all()) == 1
        assert (
            await db.get(WorkspaceGrantRecord, creator_grant.id)
        ).revoked_at is not None
