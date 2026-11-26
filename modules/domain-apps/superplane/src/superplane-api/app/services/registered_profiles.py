"""Domain lookup for the shared installed registration profile contract."""

from uuid import UUID

from superplane_contracts.registered_profiles import (
    REGISTRATION_FIELDS as REGISTRATION_FIELDS,
    SELECTOR_FIELDS as SELECTOR_FIELDS,
    RUNTIME_CHECKS as RUNTIME_CHECKS,
    valid_binding as valid_binding,
    valid_selector as valid_selector,
    matches_registered_target as matches_registered_target,
    valid_profile as valid_profile,
    valid_provider_probe as valid_provider_probe,
    binding_for_registered_target as binding_for_registered_target,
    render_registered_profiles as render_registered_profiles,
    probe_registered_profiles as probe_registered_profiles,
    installed_profile as installed_profile,
)
from superplane_executor.registered_profile_probe import (
    probe_installed_adapter as probe_installed_adapter,
)


async def probe_for_registered_operation(db, path, operation, inspect):
    """Select the installed target from the protected operation, not its caller."""
    from harness_jobs.identity import (
        admitted_credential_reference,
        admitted_credential_target,
        decode_payload,
    )
    from sqlalchemy import select

    from app.models.cloud_account import CloudAccount
    from app.models.cluster import Cluster
    from app.models.organization import Organization
    from app.models.workspace import Workspace

    unavailable = {
        "available": False,
        "profiles": [],
        "missing": ["registered_target"],
    }
    try:
        lease = operation.grant.lease
        org_id = UUID(str(lease.org_id))
        workspace_id = UUID(str(lease.workspace_id))
        operation_id = lease.operation_id
        request_payload = operation.request_payload
        plan_digest = operation.plan_digest
        credential, service, _ = admitted_credential_reference(
            request_payload, plan_digest
        )
        provider, account_id = admitted_credential_target(request_payload, plan_digest)
        if provider != "aws" or service != "aws":
            return unavailable
        query = (
            select(Workspace, Cluster, CloudAccount, Organization)
            .join(
                Cluster,
                (Cluster.id == Workspace.cluster_id)
                & (Cluster.org_id == Workspace.org_id),
            )
            .join(
                CloudAccount,
                (CloudAccount.id == Workspace.aws_account_id)
                & (CloudAccount.org_id == Workspace.org_id),
            )
            .join(Organization, Organization.id == Workspace.org_id)
            .where(
                Workspace.id == workspace_id,
                Workspace.org_id == org_id,
            )
            .execution_options(populate_existing=True)
        )
        row = (await db.execute(query)).one_or_none()
        if row is None or row[0].id != workspace_id or row[0].org_id != org_id:
            return unavailable
        from app.services.registered_membership import registration_membership

        binding = binding_for_registered_target(
            *row, *await registration_membership(db, row[0])
        )
        adp_org_id = row[3].adp_org_id
        if (
            binding["aws_account_id"] != account_id
            or binding["credential_reference_id"] != credential
        ):
            return unavailable
        result = await probe_installed_adapter(
            path,
            lease.org_id,
            adp_org_id,
            binding,
            inspect,
            operation_id=operation_id,
            profile_id=decode_payload(request_payload).parameters.get(
                "registered_profile_id"
            ),
        )
        if not result["available"]:
            return result
        latest = (await db.execute(query)).one_or_none()
        if (
            latest is None
            or binding_for_registered_target(
                *latest, *await registration_membership(db, latest[0])
            )
            != binding
            or latest[3].adp_org_id != adp_org_id
            or UUID(str(operation.grant.lease.org_id)) != org_id
            or UUID(str(operation.grant.lease.workspace_id)) != workspace_id
            or operation.grant.lease.operation_id != operation_id
            or operation.request_payload != request_payload
            or operation.plan_digest != plan_digest
        ):
            return unavailable
        return result
    except (AttributeError, TypeError, ValueError):
        return unavailable
