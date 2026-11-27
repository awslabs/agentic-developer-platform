"""Management placement reuses one cluster with separate, durable memberships."""

import json
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Response
from pydantic import ValidationError
from sqlalchemy import select

from app.config import settings
from app.models.cloud_account import CloudAccount
from app.models.cluster import Cluster
from app.models.cluster_membership import ClusterMembership
from app.models.controller_execution import ControllerCapacity
from app.models.membership_credential import MembershipCredential
from app.models.organization import Organization
from app.models.workspace import Workspace
from app.models.workspace_grant import WorkspaceGrantRecord
from app.schemas.existing_cluster_registration import ExistingClusterRegistrationRequest
from app.services import management_registration as registration
from app.services import management_removal as removal
from tests.conftest import async_session_test

from tests.test_auth import enforcing as enforcing, rsa_keys as rsa_keys


def body(name="first", **changes):
    return ExistingClusterRegistrationRequest.model_validate(
        {
            "operation_id": str(uuid.uuid4()),
            "name": name,
            "product_id": "product",
            "project_id": "base",
            "placement": "management",
            **changes,
        }
    )


@pytest.fixture
async def installation(monkeypatch):
    org, cluster_id, account_id, connection = (
        uuid.uuid4(),
        uuid.uuid4(),
        uuid.uuid4(),
        uuid.uuid4(),
    )
    target = {
        "account_id": "123456789012",
        "region": "us-east-1",
        "cluster_name": "management",
        "cluster_arn": "arn:aws:eks:us-east-1:123456789012:cluster/management",
        "endpoint": "https://management.example.test",
    }
    authority = SimpleNamespace(
        document={"target": target, "management_target": target}
    )
    async with async_session_test() as db:
        db.add(Organization(id=org, name="example", adp_org_id="example"))
        await db.flush()
        db.add(
            CloudAccount(
                id=account_id,
                org_id=org,
                provider="aws",
                account_identifier=target["account_id"],
                friendly_name="management",
                provisioning_mode="customer_onboarded",
                status="registered",
            )
        )
        db.add(
            Cluster(
                id=cluster_id,
                org_id=org,
                name="management",
                status="registered",
                eks_cluster_arn=target["cluster_arn"],
                endpoint=target["endpoint"],
                sharing_enabled=True,
                platform_eligible=True,
                cloud_provider="aws",
                actual_state_json={
                    "external_registration": {
                        "cluster_created_at": "2026-01-01T00:00:00+00:00",
                        "management_namespace": True,
                    }
                },
            )
        )
        await db.commit()

    async def installed(db, requested_org, requested_cluster):
        assert requested_org == org and str(requested_cluster) == str(cluster_id)
        return await db.get(Cluster, cluster_id), authority

    config = {"cluster_id": str(cluster_id)}
    monkeypatch.setattr(registration, "async_session_factory", async_session_test)
    monkeypatch.setattr(removal, "async_session_factory", async_session_test)
    monkeypatch.setattr(registration, "configuration", lambda product: (config, config))
    monkeypatch.setattr(removal, "configuration", lambda product: (config, config))
    monkeypatch.setattr(registration, "installed", installed)
    monkeypatch.setattr(removal, "installed", installed)
    monkeypatch.setattr(settings, "superplane_paid_worker_mode", "native-controller")

    async def product_session(token, inputs):
        assert inputs.credential_reference_id is None
        return (
            "base",
            {
                "id": str(connection),
                "can_manage": True,
                "scopes": {
                    "role_arn": "arn:aws:iam::123456789012:role/product-compute"
                },
            },
            object(),
        )

    monkeypatch.setattr(registration, "product_session", product_session)

    async def inspect(resolved, connection, session, *, verified_namespace_uid):
        return {
            "cluster_arn": target["cluster_arn"],
            "endpoint": target["endpoint"],
            "namespace_uid": verified_namespace_uid,
            "cluster_created_at": "2026-01-01T00:00:00+00:00",
        }

    monkeypatch.setattr(registration, "inspect_existing_target", inspect)
    from app.services import registration_target_policy

    monkeypatch.setattr(
        registration_target_policy,
        "require_registered_target_policy",
        lambda *args: None,
    )
    caller = SimpleNamespace(
        principal=SimpleNamespace(
            subject="owner", org_id=str(org), account_type="human"
        ),
        source_org_id="example",
    )
    request = SimpleNamespace(
        state=SimpleNamespace(caller=caller),
        headers={"authorization": "Bearer test-only"},
    )
    namespaces = {}

    class Namespaces:
        def get(self, name):
            from kubernetes.dynamic.exceptions import NotFoundError

            if name not in namespaces:
                raise NotFoundError(
                    __import__("kubernetes").client.exceptions.ApiException(status=404)
                )
            return SimpleNamespace(to_dict=lambda: namespaces[name])

        def create(self, body):
            value = json.loads(json.dumps(body))
            value["metadata"].update(uid=str(uuid.uuid4()), resourceVersion="1")
            namespaces[value["metadata"]["name"]] = value
            return SimpleNamespace(to_dict=lambda: value)

        def delete(self, name, body):
            assert namespaces[name]["metadata"]["uid"] == body["preconditions"]["uid"]
            del namespaces[name]

    @contextmanager
    def clients(config, auth, workspace_id, verify):
        verify()
        yield (
            SimpleNamespace(
                client=SimpleNamespace(
                    resources=SimpleNamespace(get=lambda **kw: Namespaces())
                )
            ),
            None,
        )

    monkeypatch.setattr(registration, "management_clients", clients)
    monkeypatch.setattr(removal, "management_clients", clients)
    return SimpleNamespace(
        org=org, cluster=cluster_id, request=request, namespaces=namespaces
    )


async def register(env, data):
    response = Response()
    result = await registration.register_management_workspace(
        data, env.request, response, env.org
    )
    assert response.status_code in {200, 201, 202}
    return result


async def credentials(workspace_id):
    async with async_session_test() as db:
        member = await db.scalar(
            select(ClusterMembership).where(
                ClusterMembership.workspace_id == uuid.UUID(workspace_id)
            )
        )
        for scope in ("reader", "mutator"):
            db.add(
                MembershipCredential(
                    membership_id=member.id,
                    revision=1,
                    scope=scope,
                    namespace_uid=member.namespace_uid,
                    service_account_uid=scope + "-sa",
                    expires_at=datetime.now(UTC) + timedelta(minutes=30),
                    state="active",
                    observed_at=datetime.now(UTC),
                    projection_uid=scope + "-secret",
                    projection_version="1",
                    projection_namespace="superplane",
                    projection_namespace_uid="platform-ns",
                    projection_name=scope,
                    content_digest="a" * 64,
                )
            )
        await db.commit()


@pytest.mark.asyncio
async def test_two_workspaces_share_cluster_with_independent_namespaces_and_retries(
    installation,
):
    first = body()
    a = await register(installation, first)
    repeated = await register(installation, first)
    b = await register(installation, body("second"))
    assert a["workspace_id"] == repeated["workspace_id"] != b["workspace_id"]
    assert a["cluster_id"] == b["cluster_id"] == str(installation.cluster)
    assert a["namespace"] != b["namespace"]
    assert a["namespace"] == "sp-ws-" + uuid.UUID(a["workspace_id"]).hex
    assert a["status"] == b["status"] == "registering"
    assert len(installation.namespaces) == 2
    async with async_session_test() as db:
        assert len((await db.scalars(select(Workspace))).all()) == 2
        assert len((await db.scalars(select(Cluster))).all()) == 1
        assert len((await db.scalars(select(ClusterMembership))).all()) == 2
        grants = (await db.scalars(select(WorkspaceGrantRecord))).all()
        assert len(grants) == 2 and all(
            g.principal == "owner" and g.permissions == "workspace:administer"
            for g in grants
        )
        assert (await db.get(Cluster, installation.cluster)).workspace_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["detail", "list"])
async def test_registered_workspace_response_loads_database_updated_timestamp(
    installation, monkeypatch, endpoint
):
    from sqlalchemy import inspect
    from app.routers.workspaces import get_workspace, list_workspaces
    from superplane_executor.workspace import Workspace as KubernetesWorkspace

    result = await register(installation, body())
    await credentials(result["workspace_id"])
    monkeypatch.setattr(KubernetesWorkspace, "__init__", lambda *a, **kw: None)
    monkeypatch.setattr(KubernetesWorkspace, "credentials", lambda *a, **kw: None)
    original = registration.observe_registration
    expired_after_update = []

    async def observe(db, workspace):
        await original(db, workspace)
        # Exercise SQLAlchemy's real onupdate=func.now() expiration. Do not fake
        # the session, force expiration, or supply a preloaded response object.
        expired_after_update.append(
            "updated_at" in inspect(workspace).expired_attributes
        )

    monkeypatch.setattr(registration, "observe_registration", observe)
    workspace_id = uuid.UUID(result["workspace_id"])
    async with async_session_test() as db:
        if endpoint == "detail":
            response = await get_workspace(workspace_id, org_id=installation.org, db=db)
        else:
            listing = await list_workspaces(
                installation.request, org_id=installation.org, db=db
            )
            assert listing.total == 1
            response = listing.workspaces[0]
        assert expired_after_update == [True]
        assert response.id == workspace_id
        assert response.status == "registered"
        assert response.updated_at == await db.scalar(
            select(Workspace.updated_at).where(Workspace.id == workspace_id)
        )
        assert response.model_dump(mode="json")["updated_at"]


@pytest.mark.asyncio
async def test_namespace_uid_survives_failure_after_creation(installation, monkeypatch):
    data = body()

    async def fail(*args, **kwargs):
        raise HTTPException(503, "target temporarily unavailable")

    original = registration.inspect_existing_target
    monkeypatch.setattr(registration, "inspect_existing_target", fail)
    with pytest.raises(HTTPException):
        await register(installation, data)
    async with async_session_test() as db:
        member = (await db.scalars(select(ClusterMembership))).one()
        assert member.state == "reserved"
        assert (
            member.namespace_uid
            == installation.namespaces[member.namespace]["metadata"]["uid"]
        )
    monkeypatch.setattr(registration, "inspect_existing_target", original)
    result = await register(installation, data)
    assert len(installation.namespaces) == 1 and result["status"] == "registering"


@pytest.mark.asyncio
async def test_credentials_and_current_projection_required_before_registered(
    installation, monkeypatch
):
    result = await register(installation, body())
    await credentials(result["workspace_id"])
    async with async_session_test() as db:
        ws = await db.get(Workspace, uuid.UUID(result["workspace_id"]))
        await registration.observe_registration(db, ws)
        assert ws.status == "registering"  # DB evidence alone is insufficient.
        from superplane_executor.workspace import Workspace as KubernetesWorkspace

        monkeypatch.setattr(KubernetesWorkspace, "__init__", lambda *a, **kw: None)
        seen = []
        monkeypatch.setattr(
            KubernetesWorkspace,
            "credentials",
            lambda self, operation, target: seen.append(target),
        )
        await registration.observe_registration(db, ws)
        assert ws.status == "registered"
        assert (
            seen[0]["membership_credential"]["workspace_id"] == result["workspace_id"]
        )
        assert seen[0]["namespace"] == result["namespace"]


@pytest.mark.asyncio
async def test_remove_first_waits_for_credential_revocation_then_preserves_second(
    installation,
):
    a, b = (
        await register(installation, body()),
        await register(installation, body("second")),
    )
    await credentials(a["workspace_id"])
    await credentials(b["workspace_id"])
    async with async_session_test() as db:
        ws = await db.get(Workspace, uuid.UUID(a["workspace_id"]))
        response = await removal.remove_workspace(db, ws)
        assert response.status == "Teardown" and len(installation.namespaces) == 2
        member = await db.scalar(
            select(ClusterMembership).where(ClusterMembership.workspace_id == ws.id)
        )
        assert member.state == "removed"
        for row in (
            await db.scalars(
                select(MembershipCredential).where(
                    MembershipCredential.membership_id == member.id
                )
            )
        ).all():
            row.state = "revoked"  # existing controller's completed revocation receipt
        await db.commit()
        response = await removal.remove_workspace(db, ws)
        assert response.status == "Deleted"
        assert list(installation.namespaces) == [b["namespace"]]
        survivor = await db.get(Workspace, uuid.UUID(b["workspace_id"]))
        assert (
            survivor.status == "registering"
            and survivor.shared_cluster_id == installation.cluster
        )
        active = (
            await db.scalars(
                select(MembershipCredential).where(
                    MembershipCredential.state == "active"
                )
            )
        ).all()
        assert len(active) == 2
        cluster = await db.get(Cluster, installation.cluster)
        assert (
            cluster.status == "registered"
            and cluster.platform_eligible
            and cluster.workspace_id is None
        )


@pytest.mark.asyncio
async def test_active_capacity_blocks_namespace_removal(installation):
    result = await register(installation, body())
    async with async_session_test() as db:
        ws = await db.get(Workspace, uuid.UUID(result["workspace_id"]))
        db.add(
            ControllerCapacity(
                org_id=str(ws.org_id),
                workspace_id=str(ws.id),
                cluster_name="owned-node",
                state="creating",
            )
        )
        await db.commit()
        with pytest.raises(HTTPException) as error:
            await removal.remove_workspace(db, ws)
        assert error.value.status_code == 409
        assert ws.status == "registering"
        assert len(installation.namespaces) == 1


@pytest.mark.asyncio
async def test_nonowner_cannot_create_namespace(installation, monkeypatch):
    async def session(*args):
        return "base", {"can_manage": False}, object()

    monkeypatch.setattr(registration, "product_session", session)
    with pytest.raises(HTTPException) as error:
        await register(installation, body())
    assert error.value.status_code == 403 and not installation.namespaces


@pytest.mark.parametrize(
    "field,value",
    [
        ("namespace", "chosen"),
        ("cluster_name", "other"),
        ("aws_account_id", "123456789012"),
        ("credential_reference_id", "00000000-0000-4000-8000-000000000001"),
    ],
)
def test_management_target_cannot_be_selected_by_user(field, value):
    with pytest.raises(ValidationError):
        body(**{field: value})


def test_nullable_schema_inputs_are_clean_validation_errors():
    body(namespace=None, cluster_name=None)
    with pytest.raises(ValidationError):
        body(placement="dedicated", namespace=None, cluster_name=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [False, True])
async def test_product_member_reuses_workspace_without_separate_grant(
    installation, monkeypatch, owner
):
    import httpx
    from superplane_auth.policy import Permission
    from app.services.management_authorization import permissions

    result = await register(installation, body())
    monkeypatch.setattr(
        settings, "adp_gateway_public_url", "https://gateway.example.test"
    )
    async with async_session_test() as db:
        workspace = await db.get(Workspace, uuid.UUID(result["workspace_id"]))
        binding = json.loads(workspace.operation_request_json)
        calls = []

        def handler(request):
            calls.append(request.url.path)
            if request.url.path == "/v1/products/product/projects/base":
                return httpx.Response(
                    200, json={"product_id": "product", "project_id": "base"}
                )
            assert (
                request.url.path == "/auth/credentials/aws/product/product/connections"
            )
            return httpx.Response(
                200,
                json=[{"id": binding["credential_reference_id"], "can_manage": owner}],
            )

        original = httpx.AsyncClient
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda **kw: original(transport=httpx.MockTransport(handler), **kw),
        )
        caller = SimpleNamespace(
            principal=SimpleNamespace(subject="another-product-member")
        )
        grant = await permissions(installation.request, db, workspace, caller)
        assert grant.principal == "another-product-member"
        assert (
            grant.allows(Permission.READ)
            and grant.allows(Permission.PROVISION)
            and grant.allows(Permission.SPEND)
        )
        assert grant.allows(Permission.ADMINISTER) is owner
        assert len(calls) == 2
        assert (
            await db.scalars(select(WorkspaceGrantRecord))
        ).one().principal == "owner"


@pytest.mark.asyncio
async def test_lost_product_access_refuses_even_creator(installation, monkeypatch):
    import httpx
    from app.services.management_authorization import permissions

    result = await register(installation, body())
    monkeypatch.setattr(
        settings, "adp_gateway_public_url", "https://gateway.example.test"
    )
    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: original(
            transport=httpx.MockTransport(lambda req: httpx.Response(403)), **kw
        ),
    )
    async with async_session_test() as db:
        workspace = await db.get(Workspace, uuid.UUID(result["workspace_id"]))
        with pytest.raises(HTTPException) as error:
            await permissions(
                installation.request, db, workspace, installation.request.state.caller
            )
        assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_product_filtered_list_includes_canonical_member_without_separate_grant(
    installation,
):
    from app.routers.workspaces import list_workspaces

    result = await register(installation, body())
    installation.request.state.product_context = {
        "product_id": "product",
        "project_id": "base",
    }
    installation.request.state.caller.principal.subject = "another-member"
    async with async_session_test() as db:
        response = await list_workspaces(
            installation.request,
            product_id="product",
            project_id="base",
            org_id=installation.org,
            db=db,
        )
        assert (
            response.total == 1
            and str(response.workspaces[0].id) == result["workspace_id"]
        )
        assert response.model_dump()["product_id"] == "product"
        installation.request.state.product_context = {
            "product_id": "other-product",
            "project_id": "base",
        }
        response = await list_workspaces(
            installation.request,
            product_id="other-product",
            project_id="base",
            org_id=installation.org,
            db=db,
        )
        assert response.total == 0


def test_unfiltered_workspace_list_retains_old_response_shape():
    from app.schemas.workspace import WorkspaceListResponse

    assert WorkspaceListResponse(workspaces=[], total=0).model_dump() == {
        "workspaces": [],
        "total": 0,
    }


@pytest.mark.asyncio
async def test_namespace_kubeconfig_route_requires_explicit_direct_mode(monkeypatch):
    from starlette.requests import Request
    from app.management import enforce_management_surface

    monkeypatch.setenv("SUPERPLANE_MANAGEMENT_ONLY", "true")
    monkeypatch.setattr(settings, "superplane_direct_execution_enabled", False)
    request = Request({
        "type": "http", "method": "POST", "headers": [],
        "route": SimpleNamespace(path="/workspaces/{workspace_id}/kubeconfig"),
    })
    with pytest.raises(HTTPException) as error:
        await enforce_management_surface(request)
    assert error.value.status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize("management_mode", [False, True])
async def test_direct_mode_does_not_enable_dedicated_kubeconfig(
    installation, monkeypatch, management_mode
):
    from app.routers.workspaces import generate_kubeconfig
    from app.services import eks_auth, kubeconfig, proxy

    result = await register(installation, body())
    monkeypatch.setenv("SUPERPLANE_MANAGEMENT_ONLY", str(management_mode).lower())
    monkeypatch.setattr(settings, "superplane_direct_execution_enabled", True)
    cloud_calls = []

    def assume(*args, **kwargs):
        cloud_calls.append("assume")
        return {}

    monkeypatch.setattr(proxy, "assume_role_for_cluster", assume)
    monkeypatch.setattr(eks_auth, "describe_cluster_ca", lambda **kw: "offline-ca")
    monkeypatch.setattr(
        kubeconfig, "generate_kubeconfig",
        lambda **kw: ("offline-dedicated-config", datetime.now(UTC)),
    )
    async with async_session_test() as db:
        workspace = await db.get(Workspace, uuid.UUID(result["workspace_id"]))
        workspace.shared_cluster_id = None
        workspace.status = "active"
        await db.commit()
        if management_mode:
            with pytest.raises(HTTPException) as error:
                await generate_kubeconfig(
                    workspace.id, Response(), org_id=installation.org, db=db
                )
            assert error.value.status_code == 503
            assert not cloud_calls
        else:
            response = await generate_kubeconfig(
                workspace.id, Response(), org_id=installation.org, db=db
            )
            assert response.kubeconfig == "offline-dedicated-config"
            assert cloud_calls == ["assume"]


@pytest.mark.asyncio
@pytest.mark.parametrize("management_mode", [False, True])
async def test_namespace_token_exports_current_mutator_and_rejects_wrong_namespace(
    installation, monkeypatch, tmp_path, management_mode
):
    import base64
    import ssl
    import yaml
    from starlette.requests import Request
    from app.management import enforce_management_surface
    from app.routers.workspaces import generate_kubeconfig

    monkeypatch.setenv("SUPERPLANE_MANAGEMENT_ONLY", str(management_mode).lower())
    monkeypatch.setattr(settings, "superplane_direct_execution_enabled", management_mode)
    await enforce_management_surface(Request({
        "type": "http", "method": "POST", "headers": [],
        "route": SimpleNamespace(path="/workspaces/{workspace_id}/kubeconfig"),
    }))
    result = await register(installation, body())
    await credentials(result["workspace_id"])
    monkeypatch.setattr(settings, "superplane_workspace_credentials_dir", str(tmp_path))
    async with async_session_test() as db:
        ws = await db.get(Workspace, uuid.UUID(result["workspace_id"]))
        member = await db.scalar(
            select(ClusterMembership).where(ClusterMembership.workspace_id == ws.id)
        )
        row = await db.scalar(
            select(MembershipCredential).where(
                MembershipCredential.membership_id == member.id,
                MembershipCredential.scope == "mutator",
            )
        )
        cluster, authority = await registration.installed(db, ws.org_id, ws.cluster_id)
        ca = base64.b64encode(
            ssl.DER_cert_to_PEM_cert(
                ssl.create_default_context().get_ca_certs(binary_form=True)[0]
            ).encode()
        ).decode()
        authority.document["target"]["certificate_authority_data"] = ca
        metadata = {
            "org_id": str(ws.org_id),
            "workspace_id": str(ws.id),
            "cluster_id": str(cluster.id),
            "cluster_arn": cluster.eks_cluster_arn,
            "generation": member.generation,
            "namespace": member.namespace,
            "namespace_uid": member.namespace_uid,
            "service_account_uid": row.service_account_uid,
            "revision": row.revision,
            "expires_at": row.expires_at.replace(tzinfo=UTC).isoformat(),
            "scope": "mutator",
        }
        value = {
            "apiVersion": "v1",
            "kind": "Config",
            "current-context": cluster.eks_cluster_arn,
            "clusters": [
                {
                    "name": "target",
                    "cluster": {
                        "server": cluster.endpoint,
                        "certificate-authority-data": ca,
                    },
                }
            ],
            "contexts": [
                {
                    "name": cluster.eks_cluster_arn,
                    "context": {
                        "cluster": "target",
                        "user": "member",
                        "namespace": member.namespace,
                    },
                }
            ],
            "users": [{"name": "member", "user": {"token": "offline-namespace-token"}}],
            "extensions": [
                {"name": "superplane.aws-e/membership", "extension": metadata}
            ],
        }
        file = tmp_path / (str(ws.id) + ".kubeconfig")
        file.write_text(yaml.safe_dump(value))
        await registration.observe_registration(db, ws)
        assert ws.status == "registered"
        http_response = Response()
        response = await generate_kubeconfig(
            ws.id, http_response, org_id=installation.org, db=db
        )
        assert http_response.headers["Cache-Control"] == "no-store"
        exported = yaml.safe_load(response.kubeconfig)
        assert exported["users"][0]["user"] == {"token": "offline-namespace-token"}
        assert exported["contexts"][0]["context"]["namespace"] == member.namespace
        assert exported["extensions"][0]["extension"] == metadata
        value["contexts"][0]["context"]["namespace"] = "superplane"
        file.write_text(yaml.safe_dump(value))
        with pytest.raises(HTTPException) as error:
            await generate_kubeconfig(ws.id, Response(), org_id=installation.org, db=db)
        assert error.value.status_code == 503
        value["contexts"][0]["context"]["namespace"] = member.namespace
        file.write_text(yaml.safe_dump(value))
        row.state = "projected"
        await db.flush()
        with pytest.raises(HTTPException) as error:
            await generate_kubeconfig(ws.id, Response(), org_id=installation.org, db=db)
        assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_guard_allows_owner_to_remove_partial_registration(
    installation, monkeypatch, client, enforcing
):
    import httpx
    from app.main import app
    from tests.test_auth import _mint
    from app.current_identity import CurrentIdentity

    class Memberships:
        def __init__(self, allowed):
            self.allowed = allowed

        async def read(self, *, subject, principal_type, adp_org_id):
            return CurrentIdentity(
                subject,
                principal_type,
                adp_org_id,
                "membership-" + subject,
                subject in self.allowed,
                True,
            )

    monkeypatch.setattr(settings, "current_identity_enforced", True)
    monkeypatch.setattr(
        app.state, "current_identity_reader", Memberships({"owner"}), raising=False
    )
    monkeypatch.setattr(
        settings, "adp_gateway_public_url", "https://gateway.example.test"
    )

    async def fail(*args, **kwargs):
        raise HTTPException(503, "target temporarily unavailable")

    monkeypatch.setattr(registration, "inspect_existing_target", fail)
    with pytest.raises(HTTPException):
        await register(installation, body())
    async with async_session_test() as db:
        ws = (await db.scalars(select(Workspace))).one()
        binding = json.loads(ws.operation_request_json)
        workspace_id = str(ws.id)
    assert binding["credential_reference_id"]

    def handler(request):
        if request.url.path.endswith("/projects/base"):
            return httpx.Response(
                200, json={"product_id": "product", "project_id": "base"}
            )
        return httpx.Response(
            200, json=[{"id": binding["credential_reference_id"], "can_manage": True}]
        )

    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(handler), **kw),
    )
    token = {
        "Authorization": "Bearer "
        + _mint(enforcing, sub="owner", **{"custom:org_id": "example"})
    }
    result = await client.get("/workspaces/" + workspace_id, headers=token)
    assert result.status_code == 200, result.text
    result = await client.delete("/workspaces/" + workspace_id, headers=token)
    assert result.status_code == 200 and result.json()["status"] == "Deleted", (
        result.text
    )
    assert not installation.namespaces


@pytest.mark.asyncio
async def test_operation_authority_distinguishes_product_revocation_from_outage():
    from app.adapters.operation_authority_source import (
        ActingPrincipal,
        GrantBackedAuthority,
        set_acting_principal,
        reset_acting_principal,
        _AuthorityUnreadable,
    )

    org, workspace = str(uuid.uuid4()), str(uuid.uuid4())

    async def revoked():
        raise HTTPException(403, "current Product access revoked")

    actor = ActingPrincipal("member", org, workspace, product_permission_reader=revoked)
    token = set_acting_principal(actor)
    try:
        source = GrantBackedAuthority(async_session_test)
        assert (
            await source._workspace_permissions(
                org_id=org,
                workspace_id=workspace,
                principal="member",
                account_type="human",
            )
            is None
        )

        async def unavailable():
            raise HTTPException(503, "current Product unavailable")

        object.__setattr__(actor, "product_permission_reader", unavailable)
        with pytest.raises(_AuthorityUnreadable):
            await source._workspace_permissions(
                org_id=org,
                workspace_id=workspace,
                principal="member",
                account_type="human",
            )
    finally:
        reset_acting_principal(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [None, "other_run", "extra_body", "dedicated"])
async def test_issue_namespace_access_requires_original_run_and_management_target(
    installation, fault
):
    from starlette.requests import Request
    from app.services.issue_admission import candidate

    result = await register(installation, body())
    async with async_session_test() as db:
        ws = await db.get(Workspace, uuid.UUID(result["workspace_id"]))
        ws.status = "registered"
        if fault == "dedicated":
            ws.shared_cluster_id = None
        await db.commit()

        class Transport:
            async def post(self, route, payload, **kwargs):
                assert route == "/issue-admission"
                return {
                    "version": 1,
                    "subject": "owner",
                    "user_id": "owner-id",
                    "adp_org_id": "example",
                    "org_id": str(installation.org),
                    "workspace_id": result["workspace_id"],
                    "product_run_id": "original-run",
                    "request_sha256": payload["request_sha256"],
                }

        payload = {
            "product_run_id": "other-run" if fault == "other_run" else "original-run"
        }
        if fault == "extra_body":
            payload["namespace"] = "superplane"

        async def receive():
            return {"type": "http.request", "body": json.dumps(payload).encode()}

        request = Request(
            {
                "type": "http",
                "method": "POST",
                "scheme": "https",
                "server": ("test", 443),
                "path": "/workspaces/" + result["workspace_id"] + "/kubeconfig",
                "query_string": b"",
                "headers": [
                    (b"x-adp-run-credential", b"test-run-proof"),
                    (b"x-adp-workload-token", b"test-pod-proof"),
                ],
                "app": SimpleNamespace(
                    state=SimpleNamespace(
                        current_identity_reader=SimpleNamespace(transport=Transport())
                    )
                ),
            },
            receive,
        )
        if fault:
            with pytest.raises(HTTPException) as error:
                await candidate(request, db)
            assert error.value.status_code == 403
        else:
            actor, _ = await candidate(request, db)
            assert actor.subject == "owner"
            assert request.state.issue_admission["product_run_id"] == "original-run"


@pytest.mark.asyncio
async def test_shared_account_keeps_legacy_role_and_uses_original_product_connection(
    installation, monkeypatch
):
    from app.models.cluster_registration_request import ClusterRegistrationRequest
    from app.services.registered_profiles import binding_for_registered_target
    from superplane_executor.workspace import Workspace as KubernetesWorkspace

    legacy_role = "arn:aws:iam::123456789012:role/existing-account-role"
    async with async_session_test() as db:
        account = (await db.scalars(select(CloudAccount))).one()
        account.status = "Active"
        account.cross_account_role_arn = legacy_role
        account.adp_credential_ids_json = json.dumps(["legacy-connection"])
        account_id = account.id
        await db.commit()
    request_body = body()
    result = await register(installation, request_body)
    await credentials(result["workspace_id"])
    monkeypatch.setattr(KubernetesWorkspace, "__init__", lambda *a, **kw: None)
    monkeypatch.setattr(KubernetesWorkspace, "credentials", lambda *a, **kw: None)
    async with async_session_test() as db:
        workspace = await db.get(Workspace, uuid.UUID(result["workspace_id"]))
        await registration.observe_registration(db, workspace)
        assert workspace.status == "registered"
        cluster = await db.get(Cluster, installation.cluster)
        organization = await db.get(Organization, installation.org)
        account = await db.get(CloudAccount, account_id)
        member = await db.scalar(
            select(ClusterMembership).where(
                ClusterMembership.workspace_id == workspace.id
            )
        )
        receipt = await db.get(
            ClusterRegistrationRequest, (installation.org, request_body.operation_id)
        )
        arguments = (workspace, cluster, account, organization, member, receipt)
        binding = binding_for_registered_target(*arguments)
        assert binding["role_arn"] == "arn:aws:iam::123456789012:role/product-compute"
        assert binding["credential_reference_id"] != "legacy-connection"
        assert account.cross_account_role_arn == legacy_role
        assert "legacy-connection" in json.loads(account.adp_credential_ids_json)
        assert workspace.aws_account_id == account_id
        assert len((await db.scalars(select(CloudAccount))).all()) == 1
        # The immutable original receipt, not the legacy account field, pins
        # the Product role and credential used by the namespace workspace.
        changed = {**binding, "role_arn": legacy_role}
        workspace.operation_request_json = json.dumps(changed)
        with pytest.raises(ValueError, match="binding unavailable"):
            binding_for_registered_target(*arguments)
        workspace.operation_request_json = json.dumps(binding)
        account.adp_credential_ids_json = json.dumps(["legacy-connection"])
        with pytest.raises(ValueError, match="binding unavailable"):
            binding_for_registered_target(*arguments)
