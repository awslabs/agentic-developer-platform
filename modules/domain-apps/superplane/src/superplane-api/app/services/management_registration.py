"""Namespace registration on an explicitly installed management-cluster target.

This reuses registered-target execution and the installed member credential
controller. It never invokes account/cluster provisioning or gives an issuer
credential to the requesting user.
"""

import asyncio
import json
import os
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path
from contextlib import contextmanager
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.adapters.product_aws_session import product_session, refusal
from app.config import settings
from app.database import async_session_factory
from app.models.cloud_account import CloudAccount
from app.models.cluster import Cluster
from app.models.cluster_credential_authority import ClusterCredentialAuthority
from app.models.cluster_membership import ClusterMembership
from app.models.cluster_registration_request import ClusterRegistrationRequest
from app.models.event import Event
from app.models.membership_credential import MembershipCredential
from app.models.workspace import Workspace
from app.models.workspace_grant import WorkspaceGrantRecord
from app.models.workspace_grant_change import WorkspaceGrantChange
from app.schemas.existing_cluster_registration import ExistingClusterRegistrationRequest
from app.services.existing_cluster_registration import _digest
from app.services.existing_cluster_target import inspect_existing_target

PENDING_DIGEST = "0" * 64
WORKSPACE_IDS = uuid.UUID("6e39fbad-30de-4cd0-bf7f-d42d11e4b1b0")


def unavailable(check):
    error = refusal(
        503,
        "management_setup_unavailable",
        "Management workspace setup needs platform preparation",
    )
    error.detail["checks"] = [{"name": check, "passed": False}]
    return error


def configuration(product_id):
    try:
        raw = Path(settings.superplane_management_workspace_config_file).read_bytes()
        if len(raw) > 65536:
            raise ValueError()
        doc = json.loads(raw)
        if doc["version"] != 1 or set(doc) != {
            "version",
            "bootstrap_role_arn",
            "bootstrap_role_id",
            "cluster_id",
        }:
            raise ValueError()
        uuid.UUID(doc["cluster_id"])
        entry = {"cluster_id": doc["cluster_id"]}
        if not all(
            isinstance(doc[key], str) and doc[key]
            for key in ("bootstrap_role_arn", "bootstrap_role_id")
        ):
            raise ValueError()
        return doc, entry
    except (OSError, ValueError, KeyError, TypeError):
        raise unavailable("management_target_configuration") from None


async def installed(db, org_id, cluster_id):
    from workspace_provisioning.credential_controller.registry import Authority
    from superplane_bootstrap.errors import BootstrapRefused

    cluster = await db.get(Cluster, uuid.UUID(str(cluster_id)), populate_existing=True)
    row = await db.scalar(
        select(ClusterCredentialAuthority)
        .where(
            ClusterCredentialAuthority.org_id == org_id,
            ClusterCredentialAuthority.cluster_id == cluster_id,
            ClusterCredentialAuthority.enabled.is_(True),
        )
        .execution_options(populate_existing=True)
    )
    if (
        cluster is None
        or cluster.org_id != org_id
        or not cluster.sharing_enabled
        or not cluster.platform_eligible
        or cluster.status != "registered"
        or cluster.workspace_id is not None
        or (cluster.actual_state_json or {}).get("external_registration", {}).get("management_namespace") is not True
        or row is None
    ):
        raise unavailable("eligible_management_cluster_and_credential_controller")
    try:
        authority = Authority.read(str(row.authority_id), row.document_json)
        doc = authority.document
        if (
            doc["target"] != doc["management_target"]
            or doc["target"]["cluster_arn"] != cluster.eks_cluster_arn
            or doc["target"]["endpoint"] != cluster.endpoint
            or doc["org_id"] != str(org_id)
            or doc["cluster_id"] != str(cluster.id)
        ):
            raise ValueError()
    except (ValueError, KeyError, BootstrapRefused):
        raise unavailable("installed_management_credential_authority") from None
    return cluster, authority


async def reserve(db, org_id, caller, body, resolved, cluster, member, project_id):
    """Persist ownership before namespace I/O; retries retain the original ID."""
    request = body.model_dump(mode="json", exclude={"operation_id"})
    request["placement"] = "management"
    request["project_id"] = project_id
    request_digest = _digest(request)
    account_id = resolved.aws_account_id
    async with db.begin():
        current = await db.scalar(
            select(Cluster)
            .where(
                Cluster.id == cluster.id,
                Cluster.org_id == org_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            current is None
            or not current.sharing_enabled
            or not current.platform_eligible
            or current.status != "registered"
        ):
            raise unavailable("eligible_management_cluster")
        previous = await db.get(ClusterRegistrationRequest, (org_id, body.operation_id))
        if previous is not None:
            if (
                previous.request_digest != request_digest
                or previous.workspace_id != uuid.UUID(member.workspace_id)
            ):
                raise refusal(
                    409,
                    "registration_conflict",
                    "Operation ID already belongs to another request",
                )
            workspace = await db.get(Workspace, previous.workspace_id)
            if (
                workspace is None
                or workspace.status not in {"registering", "registered"}
                or workspace.shared_cluster_id != cluster.id
                or workspace.cluster_id != cluster.id
                or workspace.namespace_name != member.namespace
                or previous.actor != caller.principal.subject
            ):
                raise refusal(
                    409,
                    "registration_conflict",
                    "Workspace registration is no longer active",
                )
            return workspace.id, False
        if await db.scalar(
            select(Workspace.id).where(
                Workspace.org_id == org_id, Workspace.name == body.name
            )
        ):
            raise refusal(
                409,
                "registration_conflict",
                "Workspace name already exists; use its reference",
            )
        account = await db.scalar(
            select(CloudAccount)
            .where(
                CloudAccount.org_id == org_id,
                CloudAccount.account_identifier == account_id,
            )
            .with_for_update()
        )
        if account is None:
            raise unavailable("registered_management_cloud_account")
        references = json.loads(account.adp_credential_ids_json or "[]")
        if not isinstance(references, list) or len(references) >= 128:
            raise unavailable("registered_product_connection")
        if str(resolved.credential_reference_id) not in references:
            account.adp_credential_ids_json = json.dumps(
                [*references, str(resolved.credential_reference_id)]
            )
        workspace = Workspace(
            id=uuid.UUID(member.workspace_id),
            org_id=org_id,
            name=body.name,
            operation_id=body.operation_id,
            isolation_mode="namespace",
            cluster_id=cluster.id,
            shared_cluster_id=cluster.id,
            aws_account_id=account.id,
            namespace_name=member.namespace,
            operation_request_json=json.dumps(
                {
                    "product_id": body.product_id,
                    "project_id": project_id,
                    "credential_reference_id": str(resolved.credential_reference_id),
                }
            ),
            status="registering",
        )
        db.add(workspace)
        await db.flush()
        db.add(
            ClusterMembership(
                org_id=org_id,
                workspace_id=workspace.id,
                cluster_id=cluster.id,
                generation=member.generation,
                namespace=member.namespace,
                operation_id=body.operation_id,
                state="reserved",
                credential_reference_id="membership:" + member.generation,
            )
        )
        db.add(
            ClusterRegistrationRequest(
                org_id=org_id,
                operation_id=body.operation_id,
                workspace_id=workspace.id,
                request_digest=request_digest,
                binding_digest=PENDING_DIGEST,
                project_id=project_id,
                actor=caller.principal.subject,
            )
        )
        grant = WorkspaceGrantRecord(
            workspace_id=workspace.id,
            org_id=org_id,
            principal=caller.principal.subject,
            principal_type="human",
            permissions="workspace:administer",
            revision=1,
        )
        db.add(grant)
        await db.flush()
        grant_event = Event(
            org_id=org_id,
            principal=caller.principal.subject,
            outcome="allowed",
            action="assigned",
            resource_type="workspace_grant",
            resource_id=grant.id,
            event_type="workspace_access",
            details_json=json.dumps(
                {
                    "workspace_id": str(workspace.id),
                    "request_id": str(body.operation_id),
                    "target": caller.principal.subject,
                    "after": ["workspace:administer"],
                    "revision": 1,
                }
            ),
        )
        db.add(grant_event)
        await db.flush()
        db.add(
            WorkspaceGrantChange(
                workspace_id=workspace.id,
                request_id=body.operation_id,
                grant_id=grant.id,
                event_id=grant_event.id,
                revision=1,
                fingerprint=_digest(
                    {
                        "actor": caller.principal.subject,
                        "workspace_id": str(workspace.id),
                    }
                ),
            )
        )
        db.add(
            Event(
                org_id=org_id,
                principal=caller.principal.subject,
                outcome="allowed",
                action="assigned",
                resource_type="workspace",
                resource_id=workspace.id,
                event_type="management_workspace_registration",
                details_json=json.dumps(
                    {
                        "operation_id": str(body.operation_id),
                        "product_id": body.product_id,
                    }
                ),
            )
        )
        await db.flush()
        return workspace.id, True


async def create_namespace(configuration, authority, member):
    """Existing installed issuer, privately assumed by the API's pinned IRSA."""
    from superplane_bootstrap.components import BOOTSTRAP_OWNER_LABEL
    from superplane_bootstrap.namespace_admission import GATE_LABEL

    async def current():
        async with async_session_factory() as db:
            cluster, observed = await installed(
                db, uuid.UUID(member.org_id), uuid.UUID(member.cluster_id)
            )
            row = await db.scalar(
                select(ClusterMembership).where(
                    ClusterMembership.org_id == uuid.UUID(member.org_id),
                    ClusterMembership.workspace_id == uuid.UUID(member.workspace_id),
                    ClusterMembership.generation == member.generation,
                    ClusterMembership.state.in_(["reserved", "active"]),
                )
            )
            if observed != authority or row is None:
                raise unavailable("original_namespace_reservation")

    loop = asyncio.get_running_loop()

    def perform():
        from kubernetes.dynamic.exceptions import NotFoundError, ConflictError

        def verify():
            future = asyncio.run_coroutine_threadsafe(current(), loop)
            try:
                future.result(timeout=20)
            except BaseException:
                future.cancel()
                raise

        with management_clients(
            configuration, authority, member.workspace_id, verify
        ) as (issuer, _):
            namespace = issuer.client.resources.get(api_version="v1", kind="Namespace")
            annotation = {"superplane.aws-e/membership": member.encode()}
            manifest = {
                "apiVersion": "v1",
                "kind": "Namespace",
                "metadata": {
                    "name": member.namespace,
                    "annotations": annotation,
                    "labels": {
                        BOOTSTRAP_OWNER_LABEL: member.workspace_id,
                        GATE_LABEL: "open",
                        "pod-security.kubernetes.io/enforce": "baseline",
                        "pod-security.kubernetes.io/enforce-version": "latest",
                    },
                },
            }
            verify()
            try:
                actual = namespace.get(name=member.namespace).to_dict()
            except NotFoundError:
                try:
                    actual = namespace.create(body=manifest).to_dict()
                except ConflictError:
                    actual = namespace.get(name=member.namespace).to_dict()
            metadata = actual.get("metadata", {})
            if (
                metadata.get("name") != member.namespace
                or not metadata.get("uid")
                or metadata.get("annotations", {}).get("superplane.aws-e/membership")
                != member.encode()
            ):
                raise refusal(
                    409,
                    "namespace_ownership_conflict",
                    "Existing namespace belongs to another workspace",
                )
            if any(
                metadata.get("labels", {}).get(key) != value
                for key, value in manifest["metadata"]["labels"].items()
            ):
                raise refusal(
                    409,
                    "namespace_configuration_changed",
                    "Workspace namespace isolation configuration changed",
                )
            verify()
            return metadata["uid"]

    return await asyncio.to_thread(perform)


@contextmanager
def management_clients(configuration, authority, workspace_id, verify):
    """Private installed API identity; never exported to a user or agent worker."""
    import boto3
    from workspace_provisioning.credential_controller.transports import (
        compose_transports,
    )

    verify()
    source = boto3.Session(region_name=authority.document["target"]["region"])
    credentials = source.get_credentials()
    if (
        credentials is None
        or credentials.method != "assume-role-with-web-identity"
        or os.environ.get("AWS_ROLE_ARN") != configuration["bootstrap_role_arn"]
    ):
        raise unavailable("management_bootstrap_irsa")
    identity = source.client("sts").get_caller_identity()
    if (
        identity.get("UserId", "").split(":", 1)[0]
        != configuration["bootstrap_role_id"]
    ):
        raise unavailable("management_bootstrap_role_identity")
    with tempfile.TemporaryDirectory(prefix="sp-management-") as directory:
        issuer, projector = compose_transports(
            authority, source, verify, directory, workspace_id
        )
        try:
            yield issuer, projector
        finally:
            issuer.client.client.close()
            projector.client.client.close()


async def observe_registration(db, workspace):
    """Persist completion from the existing controller's verified credential rows."""
    if workspace.status != "registering" or workspace.shared_cluster_id is None:
        return
    await installed(db, workspace.org_id, workspace.shared_cluster_id)
    member = await db.scalar(
        select(ClusterMembership).where(
            ClusterMembership.workspace_id == workspace.id,
            ClusterMembership.org_id == workspace.org_id,
            ClusterMembership.state == "active",
        )
    )
    if member is None:
        return
    now = datetime.now(UTC)
    credentials = (
        await db.scalars(
            select(MembershipCredential).where(
                MembershipCredential.membership_id == member.id,
                MembershipCredential.namespace_uid == member.namespace_uid,
                MembershipCredential.state == "active",
                MembershipCredential.expires_at > now,
                MembershipCredential.observed_at.is_not(None),
            )
        )
    ).all()
    receipt = await db.get(
        ClusterRegistrationRequest, (workspace.org_id, workspace.operation_id)
    )
    if (
        {row.scope for row in credentials} != {"reader", "mutator"}
        or receipt is None
        or receipt.binding_digest == PENDING_DIGEST
    ):
        return
    # The controller DB observation precedes Kubernetes volume projection. Only
    # advertise readiness once this API can use the exact current mutator file.
    cluster = await db.get(Cluster, workspace.cluster_id)
    credential = next(row for row in credentials if row.scope == "mutator")
    expiry = credential.expires_at
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=UTC)
    metadata = {
        "org_id": str(workspace.org_id),
        "workspace_id": str(workspace.id),
        "cluster_id": str(cluster.id),
        "cluster_arn": cluster.eks_cluster_arn,
        "generation": member.generation,
        "namespace": member.namespace,
        "namespace_uid": member.namespace_uid,
        "service_account_uid": credential.service_account_uid,
        "revision": credential.revision,
        "expires_at": expiry.isoformat(),
        "scope": "mutator",
    }
    from harness_jobs.identity import OperationRefused
    from superplane_executor.workspace import Workspace as KubernetesWorkspace

    operation = SimpleNamespace(
        grant=SimpleNamespace(
            lease=SimpleNamespace(
                workspace_id=str(workspace.id),
                org_id=str(workspace.org_id),
            )
        )
    )
    try:
        client = KubernetesWorkspace(
            getattr(settings, "superplane_workspace_credentials_dir", ""),
            cluster.endpoint,
        )
        client.credentials(
            operation,
            {
                "cluster_id": str(cluster.id),
                "cluster_arn": cluster.eks_cluster_arn,
                "namespace": member.namespace,
                "endpoint": cluster.endpoint,
                "membership_credential": metadata,
                "platform_eligible": True,
            },
        )
    except (ValueError, OperationRefused):
        return
    workspace.status = "registered"
    await db.flush()


async def register_management_workspace(body, request, response, org_id):
    from superplane_bootstrap.membership import SharedMembership
    from app.services.registration_target_policy import require_registered_target_policy

    caller = getattr(request.state, "caller", None)
    if (
        caller is None
        or caller.principal.account_type != "human"
        or caller.principal.org_id != str(org_id)
    ):
        raise refusal(
            403,
            "registration_authority_denied",
            "Verified human Product owner required",
        )
    if settings.superplane_paid_worker_mode != "native-controller":
        raise unavailable("registered_native_executor")
    config, entry = configuration(body.product_id)
    async with async_session_factory() as db:
        cluster, authority = await installed(db, org_id, uuid.UUID(entry["cluster_id"]))
    target = authority.document["target"]
    workspace_id = uuid.uuid5(WORKSPACE_IDS, str(org_id) + "/" + str(body.operation_id))
    member = SharedMembership.create(
        org_id=str(org_id),
        workspace_id=str(workspace_id),
        cluster_id=str(cluster.id),
        cluster_arn=cluster.eks_cluster_arn,
        endpoint=cluster.endpoint,
        request_id=str(body.operation_id),
    )
    inputs = {
        "operation_id": body.operation_id,
        "name": body.name,
        "product_id": body.product_id,
        "project_id": body.project_id,
        "credential_reference_id": None,
        "aws_account_id": target["account_id"],
        "region": target["region"],
        "cluster_name": target["cluster_name"],
        "namespace": member.namespace,
    }
    project_id, connection, session = await product_session(
        request.headers.get("authorization"), SimpleNamespace(**inputs)
    )
    if connection.get("can_manage") is not True:
        raise refusal(
            403,
            "product_owner_required",
            "The Product owner creates management workspaces",
        )
    resolved = ExistingClusterRegistrationRequest.model_validate(
        {
            **inputs,
            "project_id": project_id,
            "credential_reference_id": connection["id"],
        }
    )
    async with async_session_factory() as db:
        try:
            _, created = await reserve(
                db, org_id, caller, body, resolved, cluster, member, project_id
            )
        except IntegrityError:
            raise refusal(
                409,
                "registration_conflict",
                "Workspace registration changed; retry the original operation",
            ) from None
    namespace_uid = await create_namespace(config, authority, member)
    async with async_session_factory() as db:
        async with db.begin():
            membership = await db.scalar(
                select(ClusterMembership)
                .where(
                    ClusterMembership.workspace_id == workspace_id,
                    ClusterMembership.org_id == org_id,
                    ClusterMembership.generation == member.generation,
                    ClusterMembership.state.in_(["reserved", "active"]),
                )
                .with_for_update()
            )
            if membership is None or membership.namespace_uid not in {
                None,
                namespace_uid,
            }:
                raise refusal(
                    409, "namespace_identity_changed", "Namespace reservation changed"
                )
            membership.namespace_uid = namespace_uid
    observed = await inspect_existing_target(
        resolved, connection, session, verified_namespace_uid=namespace_uid
    )
    if observed["namespace_uid"] != namespace_uid:
        raise refusal(
            409, "namespace_identity_changed", "Workspace namespace was replaced"
        )
    binding = {
        **resolved.model_dump(mode="json", exclude={"operation_id"}),
        **observed,
        "role_arn": connection["scopes"]["role_arn"],
        "schema_version": 1,
    }
    require_registered_target_policy(
        str(org_id), caller.source_org_id, str(body.operation_id), binding
    )
    async with async_session_factory() as db:
        async with db.begin():
            await installed(db, org_id, cluster.id)
            ws = await db.get(Workspace, workspace_id, with_for_update=True)
            membership = await db.scalar(
                select(ClusterMembership)
                .where(
                    ClusterMembership.workspace_id == workspace_id,
                    ClusterMembership.org_id == org_id,
                    ClusterMembership.generation == member.generation,
                )
                .with_for_update()
            )
            receipt = await db.get(
                ClusterRegistrationRequest,
                (org_id, body.operation_id),
                with_for_update=True,
            )
            if (
                ws is None
                or membership is None
                or receipt is None
                or ws.status not in {"registering", "registered"}
                or membership.state not in {"reserved", "active"}
            ):
                raise refusal(
                    409,
                    "registration_conflict",
                    "Original workspace reservation changed",
                )
            digest = _digest(binding)
            if receipt.binding_digest not in {
                PENDING_DIGEST,
                digest,
            } or membership.namespace_uid not in {None, namespace_uid}:
                raise refusal(
                    409,
                    "registration_conflict",
                    "Registered namespace identity changed",
                )
            membership.namespace_uid, membership.state = namespace_uid, "active"
            receipt.binding_digest = digest
            ws.operation_request_json = json.dumps(binding, sort_keys=True)
            await db.flush()
            await observe_registration(db, ws)
            current_status, account_id = ws.status, ws.aws_account_id
    response.status_code = (
        (201 if created else 200) if current_status == "registered" else 202
    )
    response.headers["Cache-Control"] = "no-store"
    return {
        "operation_id": str(body.operation_id),
        "workspace_id": str(workspace_id),
        "cluster_id": str(cluster.id),
        "cloud_account_id": str(account_id),
        "name": body.name,
        "namespace": member.namespace,
        "product_id": body.product_id,
        "project_id": project_id,
        "placement": "management",
        "status": current_status,
        "checks": [
            {"name": "namespace_credentials", "passed": current_status == "registered"}
        ],
    }
