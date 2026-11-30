"""Inert preparation shared by authenticated administration and installation."""

from sqlalchemy import select

from src.admin.bedrock_routing import revisions as routing_revisions
from src.shared.models.audit import AuditLog
from src.shared.models.base import utcnow
from src.shared.models.bedrock_routing import BedrockDestinationRegistry

from .posture_service import PLATFORM_AUDIT_ORG
from .probe_destination import destination_identity


class ProbeDestinationConflictError(ValueError):
    pass


async def prepare_destination(db, *, account, region, environment, actor_id, installer=None):
    """Create only the deterministic, initially unqualified platform identity.

    Installation has its own audit provenance. It never represents an installer
    invocation as an authenticated human or adopts an existing connection.
    """
    if (actor_id is None) != (installer is not None):
        raise ValueError("Probe preparation requires one explicit attribution")
    identifier, role = destination_identity(account, region, environment)
    if region not in {"us-east-1", "us-east-2", "us-west-2"}:
        raise ValueError("native_probe_region_unsupported")
    await routing_revisions.serialize_writes(db)
    row = await db.get(BedrockDestinationRegistry, identifier)
    if row is not None:
        if (
            row.account_id != account
            or row.region != region
            or row.role_arn != role
            or row.label != environment
            or not row.is_platform_registered
            or row.owner_org_id is not None
            or row.credential_id is not None
        ):
            raise ProbeDestinationConflictError("probe_destination_binding_conflict")
    else:
        if await db.scalar(select(BedrockDestinationRegistry.id).where(BedrockDestinationRegistry.role_arn == role)):
            raise ProbeDestinationConflictError("probe_destination_binding_conflict")
        now = utcnow()
        row = BedrockDestinationRegistry(
            id=identifier,
            account_id=account,
            region=region,
            role_arn=role,
            label=environment,
            is_platform_registered=True,
            owner_org_id=None,
            credential_id=None,
            routing_capable=False,
            verified_at=None,
            registered_by_user_id=actor_id,
            created_at=now,
            updated_at=now,
        )
        db.add(row)
        db.add(
            AuditLog(
                event_type="platform_model_probe_destination_prepared",
                actor_id=actor_id,
                org_id=PLATFORM_AUDIT_ORG,
                details={
                    "destination_id": identifier,
                    "account_id": account,
                    "region": region,
                    "environment": environment,
                    **({"installer": installer} if installer is not None else {}),
                },
            )
        )
        await db.commit()
    return {
        "destination_id": row.id,
        "account_id": row.account_id,
        "region": row.region,
        "role_arn": row.role_arn,
        "external_id": f"adp-platform:{row.id}",
        "routing_ready": row.is_usable_for_routing,
        "qualification_required": True,
    }
